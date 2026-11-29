"""Runtime facts that codex-multi-auth's `status --json` reports, read from its own files.

A read-only port of three fields of runStatusCommand (codex-manager/commands/status.js):
`runtimeInUseIndex` (resolveRuntimeCurrentAccount), each account's cached `quota`
(findQuotaCacheEntryForAccount and forecastQuotaWindow) and `lastInferenceRequestAt`
(the runtime snapshot merged with inference-activity/). Nothing is created, locked or
modified. A missing, unreadable or malformed file reads as absent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from typing import Any

from .pool import paths
from .pool._js import is_finite_number, is_number, is_safe_integer, js_trim
from .pool.record_id import resolve_record_id

Account = dict[str, Any]
Window = dict[str, Any]

RUNTIME_SIGNAL_MAX_AGE_MS = 24 * 60 * 60 * 1000
HELPER_STALE_MS = 10 * 60 * 1000
HELPER_CLOCK_TOLERANCE_MS = 60 * 1000
HELPER_MAX_BYTES = 1024 * 1024
HELPER_KIND = "codex-app-runtime-rotation-helper"
RESET_READING_MAX_AGE_MS = 60_000
MAX_RATE_LIMIT_DELAY_MS = 7 * 24 * 60 * 60 * 1000
MAX_ACTIVITY_KEYS = 1000

_JWT_CLAIM_PATH = "https://api.openai.com/auth"
_ACTIVITY_KEY = re.compile(r"sha256:[a-f0-9]{64}")
_HELPER_FILE = re.compile(r"runtime-rotation-app-helper\.[0-9]+\.json", re.IGNORECASE | re.ASCII)
_ORG_ID = re.compile(r"org-", re.IGNORECASE | re.ASCII)
_RESET_POLICIES = ("manual", "last-resort")


@dataclass(frozen=True)
class RuntimeState:
    in_use_index: int | None
    last_inference_at: list[int | None]   # one per pool account, same order
    cached_quota: list[dict | None]       # one per pool account: {"updatedAt", "primary", "secondary"} or None


def read_runtime_state(pool: dict, directory: str | None = None, now_ms: int | None = None) -> RuntimeState:
    """What `status --json` reports for `pool` as runtimeInUseIndex, quota and lastInferenceRequestAt."""
    accounts = pool.get("accounts") if isinstance(pool, dict) else None
    if not isinstance(accounts, list) or not accounts:
        return RuntimeState(None, [], [])
    directory = paths.multi_auth_dir() if directory is None else directory
    now = int(time.time() * 1000) if now_ms is None else now_ms
    snapshot = _runtime_snapshot(directory)
    return RuntimeState(
        in_use_index=_in_use_index(accounts, directory, snapshot, now),
        last_inference_at=_inference_times(accounts, directory, snapshot),
        cached_quota=_cached_quotas(accounts, directory, now),
    )


# Reading files

def _loads(text: str) -> Any:
    """JSON.parse: NaN and Infinity literals are invalid."""
    def reject(literal: str) -> Any:
        raise ValueError(f"invalid JSON literal {literal}")
    return json.loads(text, parse_constant=reject)


def _read_json(path: str) -> Any:
    """A parsed UTF-8 JSON file, or None when it is missing, unreadable or invalid."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return _loads(handle.read())
    except (OSError, ValueError, RecursionError):
        return None


def _trimmed(value: object) -> str | None:
    """value?.trim() || null, for strings only."""
    return (js_trim(value) or None) if isinstance(value, str) else None


def _email(value: object) -> str | None:
    trimmed = _trimmed(value)
    return trimmed.lower() if trimmed else None


def _number(record: dict, key: str) -> int | float | None:
    value = record.get(key)
    return value if is_finite_number(value) else None


def _sha256(text: str) -> str:
    # Node hashes a string as UTF-8, replacing lone surrogates with U+FFFD.
    data = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _scope_id(*parts: str) -> str:
    """modelScopeId and quotaWorkspaceKey: sha256 of the compact JSON array."""
    return _sha256(json.dumps(list(parts), ensure_ascii=False, separators=(",", ":")))


# Account identity

def _jwt_account_id(token: object) -> str | None:
    """extractAccountId (auth/token-utils.js): the access token's chatgpt_account_id claim."""
    if not isinstance(token, str) or not token:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1].replace("-", "+").replace("_", "/")
    try:
        claims = _loads(base64.b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None
    auth = claims.get(_JWT_CLAIM_PATH) if isinstance(claims, dict) else None
    value = auth.get("chatgpt_account_id") if isinstance(auth, dict) else None
    return value if isinstance(value, str) and js_trim(value) else None


def _is_org(value: object) -> bool:
    return isinstance(value, str) and bool(_ORG_ID.match(js_trim(value)))


def _native_workspace_id(account: Account, stored: object) -> str | None:
    """nativeWorkspaceIdentity: the stored id, or for an "org-" alias the workspace Codex accepts."""
    stored = _trimmed(stored)
    if not stored or not _is_org(stored):
        return stored
    # codexCliAccountIdFor: the mirror's id for this alias, then the token claim for an org id.
    mirror = account.get("codexCliMirror")
    selected = mirror.get("accountId") if isinstance(mirror, dict) and mirror.get("forAccountId") == stored else stored
    trimmed = _trimmed(selected)
    native = (_jwt_account_id(account.get("accessToken")) if _is_org(trimmed) else trimmed) if trimmed else None
    native = selected if native is None else native
    return native if isinstance(native, str) and native and not _is_org(native) else None


def _has_workspaces(account: Account) -> bool:
    workspaces = account.get("workspaces")
    return isinstance(workspaces, list) and bool(workspaces)


def _selected_workspace(account: Account) -> dict | None:
    """account.workspaces[account.currentWorkspaceIndex ?? 0]."""
    workspaces = account.get("workspaces")
    index = account.get("currentWorkspaceIndex")
    index = 0 if index is None else index
    if not isinstance(workspaces, list) or not is_finite_number(index) or not float(index).is_integer():
        return None
    if not 0 <= index < len(workspaces) or not isinstance(workspaces[int(index)], dict):
        return None
    return workspaces[int(index)]


def inference_key(account: Account) -> str:
    """inferenceAccountKey: sha256 of getAccountIdentityKey (storage/identity.js)."""
    account_id, email = _trimmed(account.get("accountId")), _email(account.get("email"))
    refresh = _trimmed(account.get("refreshToken"))
    if account_id and email:
        identity = f"account:{account_id}::email:{email}"
    elif account_id:
        identity = f"account:{account_id}"
    elif email:
        identity = f"email:{email}"
    elif refresh:
        identity = f"refresh:{_sha256(refresh)}"
    else:
        identity = "unknown"
    return "sha256:" + _sha256(identity)


# runtimeInUseIndex: resolveRuntimeCurrentAccount (runtime/runtime-current-account.js)

@dataclass(frozen=True)
class _Signal:
    rank: int  # runtime-observability, app-bind, app-helper
    at: int | float | None
    index: object
    account_id: object
    email: object


def _signal_time(*values: object) -> int | float | None:
    times = [value for value in values if is_finite_number(value) and value > 0]
    return max(times) if times else None


def _runtime_snapshot(directory: str) -> dict | None:
    """loadPersistedRuntimeObservabilitySnapshot; another version reads as no snapshot."""
    parsed = _read_json(os.path.join(directory, "runtime-observability.json"))
    # A JSON array reads upstream as the default snapshot, which carries no signal and no times.
    if not isinstance(parsed, dict) or (is_number(parsed.get("version")) and parsed["version"] != 1):
        return None
    return parsed


def _snapshot_signal(snapshot: dict | None) -> _Signal | None:
    if snapshot is None:
        return None
    return _Signal(0, _signal_time(snapshot.get("lastAccountUpdatedAt"), snapshot.get("updatedAt")),
                   snapshot.get("lastAccountIndex"), snapshot.get("lastAccountId"), snapshot.get("lastAccountEmail"))


def _alive(pid: object) -> bool:
    """isProcessAlive: a positive integer pid that exists; EPERM counts as alive."""
    if not is_finite_number(pid) or not float(pid).is_integer() or pid < 1:  # type: ignore[arg-type, operator]
        return False
    number = int(pid)  # type: ignore[call-overload]
    if sys.platform == "win32":
        import psutil  # os.kill(pid, 0) would terminate the process on Windows.

        try:
            return psutil.pid_exists(number)
        except (OverflowError, ValueError):
            return False
    try:
        os.kill(number, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def _router_signal(directory: str) -> _Signal | None:
    """The app-bind router's status, only while it is running (codex-manager.js:299-307)."""
    record = _read_json(os.path.join(directory, "app-bind", "runtime-rotation-app-bind-status.json"))
    if not isinstance(record, dict) or _trimmed(record.get("state")) != "running" or not _alive(_number(record, "pid")):
        return None
    return _Signal(1, _signal_time(_number(record, "updatedAt")), _number(record, "lastAccountIndex"),
                   _trimmed(record.get("lastAccountId")), _trimmed(record.get("lastAccountEmail")))


def _live_helper(record: dict, now: int) -> bool:
    """isLiveRuntimeHelper (runtime/app-helper-selection.js)."""
    if _trimmed(record.get("state")) != "running" or not _alive(record.get("pid")):
        return False
    started, updated = _number(record, "startedAt"), _number(record, "updatedAt")
    if started is not None and started > now + HELPER_CLOCK_TOLERANCE_MS:
        return False
    return updated is None or now - updated <= HELPER_STALE_MS


def _helper_signal(directory: str, now: int) -> _Signal | None:
    """The most recently updated live app helper (readAppRuntimeHelperAccountSignal)."""
    try:
        names = [name for name in os.listdir(directory) if _HELPER_FILE.fullmatch(name)]
    except OSError:
        names = []
    live = []
    for name in [*names, "runtime-rotation-app-helper.json"]:
        path = os.path.join(directory, name)
        try:
            if os.stat(path).st_size > HELPER_MAX_BYTES:
                continue
        except OSError:
            continue
        record = _read_json(path)
        if isinstance(record, dict) and _trimmed(record.get("kind")) == HELPER_KIND and _live_helper(record, now):
            live.append(record)
    if not live:
        return None
    record = max(live, key=lambda r: _number(r, "updatedAt") or 0)
    return _Signal(2, _signal_time(_number(record, "lastAccountUpdatedAt"), _number(record, "updatedAt")),
                   _number(record, "lastAccountIndex"), _trimmed(record.get("lastAccountId")),
                   _trimmed(record.get("lastAccountEmail")))


def _unique_index(accounts: list[Account], field: str, value: str) -> int | None:
    normalize = _email if field == "email" else _trimmed
    matches = [index for index, account in enumerate(accounts) if normalize(account.get(field)) == value]
    return matches[0] if len(matches) == 1 else None


def _match(accounts: list[Account], signal: _Signal) -> int | None:
    """matchSignalToAccount: a unique accountId, then a unique email, then a consistent index."""
    account_id, email = _trimmed(signal.account_id), _email(signal.email)
    for field, value in (("accountId", account_id), ("email", email)):
        found = _unique_index(accounts, field, value) if value else None
        if found is not None:
            return found
    index = int(signal.index) if is_finite_number(signal.index) else -1  # type: ignore[call-overload]  # Math.trunc
    if not 0 <= index < len(accounts):
        return None
    stored_id, stored_email = _trimmed(accounts[index].get("accountId")), _email(accounts[index].get("email"))
    if (account_id and stored_id and stored_id != account_id) or (email and stored_email and stored_email != email):
        return None
    return index


def _in_use_index(accounts: list[Account], directory: str, snapshot: dict | None, now: int) -> int | None:
    signals = [signal for signal in (_snapshot_signal(snapshot), _router_signal(directory), _helper_signal(directory, now))
               if signal is not None and signal.at is not None and now - signal.at <= RUNTIME_SIGNAL_MAX_AGE_MS]
    signals.sort(key=lambda signal: (-signal.at, signal.rank))  # type: ignore[operator]
    for signal in signals:
        index = _match(accounts, signal)
        if index is not None:
            return index
    return None


# lastInferenceRequestAt (status.js:400-404)

def _snapshot_times(snapshot: dict | None) -> dict[str, int | float]:
    """normalizeInferenceTimes: valid keys with positive times, newest 1000."""
    times = snapshot.get("lastInferenceRequestAtByAccount") if snapshot else None
    if not isinstance(times, dict):
        return {}
    valid = [(key, at) for key, at in times.items()
             if _ACTIVITY_KEY.fullmatch(key) and is_finite_number(at) and at > 0]
    return dict(sorted(valid, key=lambda item: -item[1])[:MAX_ACTIVITY_KEYS])


def persisted_inference_time(directory: str, key: str) -> int | float | None:
    """readTimestamp (runtime/inference-activity.js): a file of 64 bytes or more is not a timestamp."""
    try:
        with open(os.path.join(directory, "inference-activity", key[len("sha256:"):] + ".json"), "rb") as handle:
            data = handle.read(64)
        if len(data) == 64:
            return None
        value = _loads(data.decode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    return value if is_finite_number(value) and value > 0 else None


def _inference_times(accounts: list[Account], directory: str, snapshot: dict | None) -> list[int | None]:
    keys = [inference_key(account) for account in accounts]
    times = _snapshot_times(snapshot)
    for key in list(dict.fromkeys(keys))[:MAX_ACTIVITY_KEYS]:
        at = persisted_inference_time(directory, key)
        if at is not None:
            times[key] = max(times.get(key, 0), at)
    return [times.get(key) for key in keys]  # type: ignore[misc]


# quota: the cache entry (quota-cache.js, quota-readiness.js), or a fresher reset-credit reading

def _cache_window(value: object) -> Window:
    """normalizeWindow, without the keys JSON.stringify would drop."""
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ("usedPercent", "windowMinutes", "resetAtMs") if is_finite_number(value.get(key))}


def _cache_entries(value: object) -> dict[str, dict]:
    """normalizeEntryMap: entries need a finite updatedAt and status and a non-blank model."""
    if not isinstance(value, dict):
        return {}
    entries = {}
    for key, raw in value.items():
        if not js_trim(key) or not isinstance(raw, dict):
            continue
        model = raw.get("model")
        if is_finite_number(raw.get("updatedAt")) and is_finite_number(raw.get("status")) and isinstance(model, str) and js_trim(model):
            entries[key] = {"updatedAt": raw["updatedAt"], "primary": _cache_window(raw.get("primary")),
                            "secondary": _cache_window(raw.get("secondary"))}
    return entries


def _quota_cache(directory: str) -> dict[str, dict[str, dict]]:
    """loadQuotaCache: an unreadable file or another version reads as empty."""
    parsed = _read_json(os.path.join(directory, "quota-cache.json"))
    if not isinstance(parsed, dict) or not (is_number(parsed.get("version")) and parsed["version"] == 1):
        return {}
    return {name: _cache_entries(parsed.get(name)) for name in ("byAccountId", "byEmail", "byWorkspace")}


def _quota_workspace_id(account: Account) -> str | None:
    """quotaWorkspaceId: the selected workspace, else the stored binding or the token's claim."""
    if _has_workspaces(account):
        workspace = _selected_workspace(account)
        selected = _trimmed(workspace.get("id")) if workspace else None
    else:
        selected = _trimmed(account.get("accountId")) or _jwt_account_id(account.get("accessToken"))
    return _trimmed(_native_workspace_id(account, selected))


def _cache_entry(cache: dict, account: Account, accounts: list[Account]) -> dict | None:
    """findQuotaCacheEntryForAccount: the exact workspace, legacy entries only for the stored binding."""
    workspace_id = _quota_workspace_id(account)
    record_id = _trimmed(account.get("recordId"))
    if not record_id and "refreshToken" in account and "addedAt" in account:
        record_id = resolve_record_id(account)
    key = _scope_id("oauth", record_id, workspace_id) if workspace_id and record_id else None
    scoped = cache.get("byWorkspace", {}).get(key) if key else None
    account_id = _trimmed(account.get("accountId"))
    if workspace_id != account_id or (_has_workspaces(account) and not workspace_id):
        return scoped

    def newer(legacy: dict) -> dict:
        return scoped if scoped and scoped["updatedAt"] >= legacy["updatedAt"] else legacy

    if account_id and _unique_index(accounts, "accountId", account_id) is not None and account_id in cache.get("byAccountId", {}):
        return newer(cache["byAccountId"][account_id])
    email = _email(account.get("email"))
    if email and _unique_index(accounts, "email", email) is not None and email in cache.get("byEmail", {}):
        return newer(cache["byEmail"][email])
    return scoped


def _valid_reset_window(window: object) -> bool:
    if not isinstance(window, dict):
        return False
    used, resets, minutes = window.get("usedPercent", 0), window.get("resetsAt"), window.get("windowDurationMins")
    return (is_finite_number(used) and 0 <= used <= 100
            and (resets is None or (is_finite_number(resets) and resets >= 0))
            and (minutes is None or (is_finite_number(minutes) and minutes >= 0)))


def _valid_reset_snapshot(snapshot: object) -> bool:
    if not isinstance(snapshot, dict) or not all(key in snapshot for key in ("availableCount", "ordinaryUsageAllowed", "planType")):
        return False
    count = snapshot["availableCount"]
    return (is_finite_number(snapshot.get("updatedAt"))
            and (count is None or (is_safe_integer(count) and count >= 0))
            and (snapshot["ordinaryUsageAllowed"] is None or isinstance(snapshot["ordinaryUsageAllowed"], bool))
            and (snapshot["planType"] is None or isinstance(snapshot["planType"], str))
            and _valid_reset_window(snapshot.get("primary")) and _valid_reset_window(snapshot.get("secondary")))


def _reset_readings(directory: str) -> dict[str, dict]:
    """ResetCreditService.status (runtime/reset-credits.js): snapshots of a valid regular file.

    The state's pending and receipt fields are not validated.
    """
    path = os.path.join(directory, "reset-credits.json")
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return {}
    except OSError:
        return {}
    state = _read_json(path)
    if not isinstance(state, dict) or not (is_number(state.get("version")) and state["version"] in (1, 2, 3)):
        return {}
    snapshots = state.get("snapshots", {})
    if state.get("policy", "manual") not in _RESET_POLICIES or not isinstance(snapshots, dict):
        return {}
    return snapshots if all(_valid_reset_snapshot(snapshot) for snapshot in snapshots.values()) else {}


def _reset_key(account: Account) -> str | None:
    """resetTargetForStoredAccount (runtime/account-reset-credits.js) key."""
    selected = _selected_workspace(account) if _has_workspaces(account) else None
    if _has_workspaces(account) and (selected is None or selected.get("enabled") is False):
        return None
    stored = selected.get("id") if selected is not None and selected.get("id") is not None else account.get("accountId")
    workspace_id = _native_workspace_id(account, stored)
    if not workspace_id or workspace_id.startswith("org-") or account.get("enabled") is False or "refreshToken" not in account:
        return None
    return _scope_id("oauth", resolve_record_id(account), workspace_id)


def _reset_quota(snapshot: dict) -> dict:
    """resetSnapshotQuota: a usage reading taken during a reset-credit check."""
    def window(raw: dict) -> Window:
        result = {"usedPercent": raw["usedPercent"]} if "usedPercent" in raw else {}
        if is_finite_number(raw.get("resetsAt")):
            result["resetAtMs"] = min(raw["resetsAt"] * 1000, snapshot["updatedAt"] + MAX_RATE_LIMIT_DELAY_MS)
        if raw.get("windowDurationMins") is not None:
            result["windowMinutes"] = raw["windowDurationMins"]
        return result
    return {"updatedAt": snapshot["updatedAt"], "primary": window(snapshot["primary"]), "secondary": window(snapshot["secondary"])}


def _unexpired(window: Window, updated_at: int | float, now: int) -> Window:
    """forecastQuotaWindow: a window past its reset is reported empty."""
    reset, minutes = window.get("resetAtMs"), window.get("windowMinutes")
    expires_at = reset if reset is not None else (updated_at + minutes * 60_000 if minutes and minutes > 0 else None)
    return {} if expires_at is not None and now >= expires_at else window


def _cached_quotas(accounts: list[Account], directory: str, now: int) -> list[dict | None]:
    cache, readings = _quota_cache(directory), _reset_readings(directory)
    quotas: list[dict | None] = []
    for account in accounts:
        entry = _cache_entry(cache, account, accounts) if cache else None
        key = _reset_key(account) if readings else None
        reading = readings.get(key) if key else None
        # status.js:330: a reading from the last minute that is newer than the cache entry wins.
        if reading is not None and (entry["updatedAt"] if entry else 0) < reading["updatedAt"] <= now \
                and now - reading["updatedAt"] <= RESET_READING_MAX_AGE_MS:
            entry = _reset_quota(reading)
        if entry is None:
            quotas.append(None)
            continue
        primary = _unexpired(entry["primary"], entry["updatedAt"], now)
        secondary = _unexpired(entry["secondary"], entry["updatedAt"], now)
        reported = any(is_finite_number(window.get("usedPercent")) for window in (primary, secondary))
        quotas.append({"updatedAt": entry["updatedAt"], "primary": primary, "secondary": secondary} if reported else None)
    return quotas
