"""Which saved account serves a request, and what an upstream rejection does to the pool.

Pure ports of codex-multi-auth 2.26.2's routing rules (runtime-rotation-proxy.js,
runtime/rotation-account-selection.js, accounts.js, accounts/rate-limits.js and
request/rate-limit-decision.js), so both routers read and write the same markers. Where
Codex Swap's product rules are simpler (docs/PRODUCT.md), the simpler rule wins: selection
starts at the request family's saved cursor, and only a confirmed quota 429, a 401 that does not
invalidate the login, or a transport error moves a request to another account. A pool login's
problem never reaches Codex as a 401, which Codex answers by refreshing its own login: a 401 that
invalidates the login ends the request with ``signed_out``'s 400 (upstream also stops there, with a
401), and a pin that cannot be refreshed gets ``needs_sign_in``'s or ``codex_own_login``'s.

A ``coswap run`` session's account is upstream's ephemeral per-invocation pin (``forcedAccountIndex``,
issue #623): it takes precedence over the stored pin for that router and never writes the selection.
Upstream names it by index; Codex Swap names it by account identity (``model.identity``) and resolves
it in each read of the pool, because a swap, move, insert or removal renumbers the slots.
"""
from __future__ import annotations

import email.utils
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from ..model import clean, index_of, key, ref
from ..pool._js import is_finite_number, js_to_number, js_trim
from ..pool.schema import MODEL_FAMILIES
from ..usage import workspace_id

Account = dict[str, Any]
Pool = dict[str, Any]

# Upstream keys rate limits and the selection cursor by the request's family: a Responses
# request uses its model's prompt family, every other route uses "codex".
CODEX_FAMILY = "codex"
RESPONSES_FAMILY = "gpt-5.2"
LUNA_RESERVE_MODEL = "gpt-reserve"  # metered separately (constants.js)
RATE_LIMIT_CACHE_TTL_MS = 60 * 60_000  # a local quota rejection lasts at most an hour
DEFAULT_RETRY_AFTER_MS = 60_000
AUTH_FAILURE_COOLDOWN_MS = 30_000
TOKEN_INVALIDATION_COOLDOWN_MS = 5 * 60_000
NETWORK_ERROR_COOLDOWN_MS = 6_000
MAX_ATTEMPTS = 4  # DEFAULT_MAX_RUNTIME_ACCOUNT_ATTEMPTS
AUTH_INVALIDATION_MARKER = "token-invalid — re-login needed"
# A request's skip reason for an account whose refresh token is also Codex's own login (never refreshed here).
CODEX_LOGIN = "codex-own-login"
# A forced pin whose account has left the pool (upstream's out-of-range pin).
MISSING = "missing"
PERMANENT_REASONS = frozenset({"disabled", "workspace-disabled", AUTH_INVALIDATION_MARKER, MISSING})

_TOKEN_INVALIDATION_PHRASES = ("invalidated oauth token", "authentication token has been invalidated",
                               "oauth token has been invalidated", "token has been invalidated")
_QUOTA_TEXT = re.compile(r"\busage[ _-]+limit[ _-]+(?:reached|exceeded|exhausted)\b"
                         r"|\bquota[ _-]+(?:reached|exceeded|exhausted)\b", re.IGNORECASE | re.ASCII)
_LEADING_INT = re.compile(r"[+-]?[0-9]+")


def model_family(model: str | None) -> str:
    """getModelFamily(model ?? CURRENT_CODEX_MODEL) for a Responses request. In 2.26.2 every
    model profile, and the default profile an unknown model falls back to, is in the gpt-5.2
    prompt family, codex-named models included (checked against upstream's whole model map)."""
    return RESPONSES_FAMILY


# Rate-limit markers (accounts/rate-limits.js)

def quota_key(family: str, model: str | None = None) -> str:
    """getQuotaKey(family, model)."""
    return f"{family}:{model}" if model else family


def workspace_quota_key(quota: str, workspace: str) -> str:
    """workspaceQuotaKey: JSON.stringify(["workspace", workspaceId, key])."""
    return json.dumps(["workspace", workspace, quota], ensure_ascii=False, separators=(",", ":"))


def _deadline(account: Mapping[str, Any], quota: str, workspace: str | None) -> float:
    """quotaResetTime: the later of the unscoped and the workspace-scoped deadline."""
    times = account.get("rateLimitResetTimes")
    times = times if isinstance(times, dict) else {}
    values = [times.get(quota), times.get(workspace_quota_key(quota, workspace)) if workspace else None]
    return max((value for value in values if is_finite_number(value)), default=0)


def rate_limited_until(account: Mapping[str, Any], family: str, model: str | None, workspace: str | None) -> float:
    """When isRateLimitedForFamily stops blocking `model` (0 or past when it does not block)."""
    model_until = _deadline(account, quota_key(family, model), workspace) if model else 0
    if model == LUNA_RESERVE_MODEL:
        return model_until
    return max(model_until, _deadline(account, quota_key(family), workspace))


def mark_rate_limited(account: Account, retry_ms: float, family: str, model: str | None, workspace: str,
                      now: int) -> None:
    """markRateLimitedWithReason(account, retryAfterMs, family, "quota", model, scope, {workspaceId})."""
    reset_at = now + min(max(0, math.floor(retry_ms)), RATE_LIMIT_CACHE_TTL_MS)
    times = account.get("rateLimitResetTimes")
    if not isinstance(times, dict):
        times = account["rateLimitResetTimes"] = {}
    name = workspace_quota_key(quota_key(family, model) if model == LUNA_RESERVE_MODEL else quota_key(family), workspace)
    current = times.get(name)
    times[name] = max(current if is_finite_number(current) else 0, reset_at)


# Eligibility and selection (accounts.js getManagedAccountRuntimeSkipReason, chooseAccount)

def invalidated(account: Mapping[str, Any]) -> bool:
    stamp = account.get("authInvalidatedAt")
    return is_finite_number(stamp) and stamp > 0


def skip_reason(account: Mapping[str, Any], family: str, model: str | None, now: int, *,
                pinned: bool = False) -> str | None:
    """Why `account` cannot serve `model` now, or None. A pin may retry through a network-error
    cooldown, as upstream's allowPinnedCooldown does."""
    if account.get("enabled") is False:
        return "disabled"
    workspace = workspace_id(account)
    if workspace is None:
        return "workspace-disabled"
    if invalidated(account):
        return AUTH_INVALIDATION_MARKER
    if now < rate_limited_until(account, family, model, workspace):
        return "rate-limited"
    until, reason = account.get("coolingDownUntil"), account.get("cooldownReason")
    if is_finite_number(until) and now < until and not (pinned and reason == "network-error"):
        return f"cooling-down:{reason}" if isinstance(reason, str) and reason else "cooling-down"
    return None


def pin_skip_reason(account: Mapping[str, Any], now: float) -> str | None:
    """Why the router could not serve `account` as the pin now, for any request, or None.

    Checks both families a Codex request is routed under: the codex family and the Responses
    family (`model_family`), which is where a usage-limit 429 on a Responses request leaves its
    marker. A codex-family check alone would miss the marker a pinned session actually hits.
    """
    for family in (CODEX_FAMILY, model_family(None)):
        reason = skip_reason(account, family, None, now, pinned=True)  # type: ignore[arg-type]
        if reason is not None:
            return reason
    return None


def pinned_index(pool: Pool | None) -> int | None:
    """The stored pin; the pool reader already drops one that is out of range."""
    pin = pool.get("pinnedAccountIndex") if pool else None
    return pin if isinstance(pin, int) and not isinstance(pin, bool) and 0 <= pin < len(pool["accounts"]) else None


@dataclass(frozen=True)
class Pin:
    """The pin a request is routed under. ``index`` is its slot in this read of the pool, None when a
    forced account has left it; ``forced`` says whether it is a ``coswap run`` session's account."""

    index: int | None
    forced: bool = False


def effective_pin(pool: Pool | None, forced: str | None = None) -> Pin | None:
    """``state.forcedAccountIndex ?? storageMeta.pinnedAccountIndex``: a session's account (by identity)
    over the stored pin; None in automatic mode. A forced account that has left the pool is still a
    pin, with no index, so the request fails closed instead of falling back to another account."""
    if forced is not None:
        return Pin(index_of(pool["accounts"] if pool else [], forced), forced=True)
    index = pinned_index(pool)
    return None if index is None else Pin(index)


def _clamp(value: object, fallback: int) -> int:
    """clampNonNegativeInt."""
    if not is_finite_number(value):
        return fallback
    return 0 if value < 0 else math.floor(value)  # type: ignore[operator, call-overload]


def cursor(pool: Pool, family: str) -> int:
    """`family`'s cursor as AccountManager loads it: activeIndexByFamily[family], else activeIndex."""
    count = len(pool["accounts"])
    if not count:
        return 0
    families = pool.get("activeIndexByFamily")
    families = families if isinstance(families, dict) else {}
    return _clamp(families.get(family), _clamp(pool.get("activeIndex"), 0) % count) % count


def _order(pool: Pool | None, family: str, forced: str | None = None) -> list[tuple[int, Account]]:
    """The pin alone in pinned mode (nothing when a forced account has left the pool), otherwise every
    slot starting at the family's cursor."""
    accounts = pool["accounts"] if pool else []
    pin = effective_pin(pool, forced)
    if pin is not None:
        return [] if pin.index is None else [(pin.index, accounts[pin.index])]
    if not accounts:
        return []
    start = cursor(pool, family)  # type: ignore[arg-type]
    return [((start + step) % len(accounts), accounts[(start + step) % len(accounts)]) for step in range(len(accounts))]


def eligible_count(pool: Pool | None, family: str, model: str | None, now: int, forced: str | None = None) -> int:
    pinned = effective_pin(pool, forced) is not None
    return sum(skip_reason(account, family, model, now, pinned=pinned) is None
               for _, account in _order(pool, family, forced))


def choose(pool: Pool | None, family: str, model: str | None, tried: set[str], skips: dict[str, str],
           now: int, forced: str | None = None) -> tuple[int, Account] | None:
    """The first eligible account in order that this request has not tried yet; with ``forced`` (a
    ``coswap run`` session's account identity), that account or nothing.

    Records why each passed-over account was skipped, by account key (model.key), so a pool
    reorder during the request cannot move a reason to another account; a tried account keeps
    the verdict of its attempt."""
    pinned = effective_pin(pool, forced) is not None
    for index, account in _order(pool, family, forced):
        account_key = key(ref(account))
        if account_key in tried:
            continue
        reason = skip_reason(account, family, model, now, pinned=pinned)
        if reason is None:
            return index, account
        skips[account_key] = reason
    return None


def skips_by_slot(pool: Pool | None, skips: Mapping[str, str]) -> dict[int, str]:
    """The request's skip reasons at each account's index in `pool`, as error bodies report them.
    An account no longer in the pool drops out."""
    found = ((index, skips.get(key(ref(account)))) for index, account in enumerate(pool["accounts"] if pool else []))
    return {index: reason for index, reason in found if reason is not None}


def recovery_at(account: Mapping[str, Any], family: str, model: str | None, now: int) -> float | None:
    """When a temporarily blocked account can serve again (rate limit or cooldown), if known."""
    if skip_reason(account, family, model, now) in PERMANENT_REASONS:
        return None
    until = account.get("coolingDownUntil")
    latest = max(rate_limited_until(account, family, model, workspace_id(account)),
                 until if is_finite_number(until) else 0)
    return latest if latest > now else None


# Pool edits written back after an attempt (accounts.js, rotation-token-refresh.js)

def mark_auth_cooldown(account: Account, cooldown_ms: int, now: int) -> None:
    """applyMonotonicAuthCooldown: never shortens a cooldown that ends later."""
    existing = account.get("coolingDownUntil")
    if now + cooldown_ms > (existing if is_finite_number(existing) else 0):
        account["coolingDownUntil"] = now + cooldown_ms
        account["cooldownReason"] = "auth-failure"


def mark_network_cooldown(account: Account, now: int) -> None:
    """markAccountCoolingDown(account, networkErrorCooldownMs, "network-error")."""
    account["coolingDownUntil"] = now + NETWORK_ERROR_COOLDOWN_MS
    account["cooldownReason"] = "network-error"


def mark_invalidated(account: Account, code: str, now: int) -> None:
    """markAuthInvalidated plus the token-invalidation cooldown."""
    account["authInvalidatedAt"] = now
    account["authInvalidationErrorCode"] = code
    mark_auth_cooldown(account, TOKEN_INVALIDATION_COOLDOWN_MS, now)


def move_cursor(pool: Pool, account: Account, family: str, now: int, forced: str | None = None) -> bool:
    """markSwitched(account, "rotation", family) as buildStorageSnapshot saves it: every family's
    cursor, activeIndex following the codex family, never affinityGeneration. Not in pinned mode,
    a forced pin included (persistRuntimeActiveAccount returns early for any pin). False when
    nothing changes."""
    index = next(i for i, row in enumerate(pool["accounts"]) if row is account)
    if effective_pin(pool, forced) is not None or cursor(pool, family) == index:
        return False
    cursors = {name: cursor(pool, name) for name in MODEL_FAMILIES} | {family: index}
    families = pool.get("activeIndexByFamily")
    if not isinstance(families, dict):
        families = pool["activeIndexByFamily"] = {}
    families.update(cursors)
    pool["activeIndex"] = cursors[CODEX_FAMILY]
    account["lastSwitchReason"] = "rotation"
    account["lastUsed"] = now  # the hybrid selector stamps the account it picks
    return True


# Upstream rejections (request/rate-limit-decision.js, runtime-rotation-proxy.js)

def _parse(text: str) -> Any:
    def reject(literal: str) -> Any:
        raise ValueError(f"invalid JSON literal {literal}")
    try:
        return json.loads(text, parse_constant=reject)
    except (ValueError, RecursionError):
        return None


def error_code(text: str) -> str | None:
    """extractErrorCodeFromBody: `code` or `error.code`, trimmed."""
    parsed = _parse(text) if js_trim(text) else None
    if not isinstance(parsed, dict):
        return None
    code = parsed.get("code")
    if not (isinstance(code, str) and js_trim(code)):
        error = parsed.get("error")
        code = error.get("code") if isinstance(error, dict) else None
    return js_trim(code) if isinstance(code, str) and js_trim(code) else None


def is_quota_429(status: int, text: str) -> bool:
    """isSubscriptionQuota429: a 429 that names usage or quota exhaustion, not capacity."""
    if status != 429:
        return False
    code = (error_code(text) or "").lower()
    if "usage_limit" in code or "quota" in code:
        return True
    return not code and bool(_QUOTA_TEXT.search(text))


def is_token_invalidation(text: str) -> bool:
    lower = text.lower()
    return any(phrase in lower for phrase in _TOKEN_INVALIDATION_PHRASES)


def _parse_int(text: str) -> int | None:
    """Number.parseInt(text, 10)."""
    match = _LEADING_INT.match(js_trim(text))
    return int(match[0]) if match else None


def retry_after_header_ms(headers: Mapping[str, str], now: int) -> float | None:
    """parseRetryAfterHeaderMs: retry-after-ms, then retry-after as seconds or an HTTP date."""
    raw = headers.get("retry-after-ms")
    parsed = _parse_int(raw) if raw else None
    if parsed is not None and parsed > 0:
        return parsed
    raw = headers.get("retry-after")
    if not raw:
        return None
    seconds = _parse_int(raw)
    if seconds is not None and seconds > 0:
        return seconds * 1000
    try:
        moment = email.utils.parsedate_to_datetime(raw).timestamp() * 1000
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return moment - now if moment > now else None


def retry_after_body_ms(text: str, now: int) -> float | None:
    """parseRetryAfterBodyMs: error.retry_after_ms, error.retry_after, then error.resets_at."""
    parsed = _parse(text) if js_trim(text) else None
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(error, dict):
        return None
    milliseconds = js_to_number(error.get("retry_after_ms"))
    if math.isfinite(milliseconds) and milliseconds > 0:
        return milliseconds
    seconds = js_to_number(error.get("retry_after"))
    if math.isfinite(seconds) and seconds > 0:
        return seconds * 1000
    reset = js_to_number(error["resets_at"] if error.get("resets_at") is not None else error.get("reset_at"))
    if math.isfinite(reset) and reset > 0:
        reset_ms = reset * 1000 if reset < 10_000_000_000 else reset
        if reset_ms > now:
            return reset_ms - now
    return None


# Error bodies sent to Codex. Never 503 for these: Codex retries a 503 about 30 times. Never 401
# either: Codex answers a 401 by refreshing its own login and retrying.

def _iso(ms: float) -> str:
    """Date.prototype.toISOString."""
    moment = datetime.fromtimestamp(math.floor(ms) / 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{math.floor(ms) % 1000:03d}Z"


_DESCRIPTIONS = {  # skip reason -> (wording, deadline phrase); describePinnedBlocker
    "rate-limited": ("rate-limited", "the cached rate limit will be rechecked at"),
    "cooling-down": ("cooling down", "the cooldown ends at"),
    "cooling-down:auth-failure": ("cooling down after authentication failures", "the cooldown ends at"),
    "cooling-down:network-error": ("cooling down after network errors", "the cooldown ends at"),
    "auth-failure": ("authentication failure", "the account is expected to be available again at"),
    "network-error": ("upstream network error", "the account is expected to be available again at"),
}


def _skips(skips: Mapping[int, str]) -> dict[str, str]:
    return {str(index): reason for index, reason in sorted(skips.items())}


def pinned_unavailable(index: int | None, skips: Mapping[int, str], reset_at: float | None, now: int, *,
                       forced: bool = False) -> dict[str, Any]:
    """buildPinnedUnavailableErrorBody. A stored pin's remedy points at Codex Swap instead of upstream's
    CLI; a forced pin (a ``coswap run`` session's account) keeps upstream's own remedy and pin source.
    A forced account that has left the pool has no index: upstream's "The pinned account" sentence,
    with its "missing" reason."""
    reason = skips.get(index) if index is not None else MISSING
    wording, deadline = _DESCRIPTIONS.get(reason or "", (reason, "the account is expected to be available again at"))
    if reason in PERMANENT_REASONS:
        reset_at = None
    subject = f"Pinned account {index + 1}" if index is not None else "The pinned account"
    message = f"{subject} is currently unavailable" + (f" ({wording})" if wording else "")
    if reset_at is not None:
        message += f"; {deadline} {_iso(reset_at)}"
    if forced:
        message += "; the pin was set by this session's launcher, so relaunch to select a different account."
    else:
        message += "; switch to another account or return to automatic mode in Codex Swap."
    return {"error": {"message": message, "code": "codex_pinned_account_unavailable", "pinnedAccountIndex": index,
                      "reason": reason, "pin_source": "forced" if forced else "manual",
                      "reset_at": _iso(reset_at) if reset_at is not None else None,
                      "retry_after_ms": max(0, math.floor(reset_at - now)) if reset_at is not None else None,
                      "account_skip_reasons": _skips(skips)}}


def _label(index: int, account: Mapping[str, Any]) -> str:
    """"Account N (email)", the email cleaned of terminal controls; "Account N" without one."""
    email = account.get("email")
    return f"Account {index + 1}" + (f" ({clean(js_trim(email))})" if isinstance(email, str) and js_trim(email) else "")


def _pinned_400(index: int, skips: Mapping[int, str], reason: str, message: str, forced: bool) -> dict[str, Any]:
    """pinned_unavailable's fields, so a reader of either body finds the same ones."""
    return {"error": {"message": message, "code": "codex_pinned_account_unavailable", "pinnedAccountIndex": index,
                      "reason": reason, "pin_source": "forced" if forced else "manual", "reset_at": None,
                      "retry_after_ms": None, "account_skip_reasons": _skips(skips)}}


# The 400s below replace upstream's 401 (and its 503 for a pin already marked). Codex answers a 401 by
# refreshing its own login and retrying, which spends the user's sign-in over a pool account's problem;
# it shows a 400's message and does not retry it.

def needs_sign_in(index: int, account: Mapping[str, Any], skips: Mapping[int, str], *,
                  forced: bool = False) -> dict[str, Any]:
    """A pin whose login needs sign-in."""
    return _pinned_400(index, skips, AUTH_INVALIDATION_MARKER,
                       f"{_label(index, account)} needs sign-in — run coswap add {index + 1}", forced)


def signed_out(index: int, account: Mapping[str, Any], skips: Mapping[int, str], *, moves_on: bool) -> dict[str, Any]:
    """Automatic mode, once a 401 invalidated the serving account's login: the request ends there, as
    upstream's does. `moves_on` adds that the next request uses another account: say it only when the
    mark is saved and another account is eligible."""
    message = f"{_label(index, account)} needs sign-in — run coswap add {index + 1}"
    return {"error": {"message": message + (". Your next request uses another account." if moves_on else ""),
                      "code": "codex_account_needs_sign_in", "accountIndex": index, "reason": AUTH_INVALIDATION_MARKER,
                      "account_skip_reasons": _skips(skips)}}


def codex_own_login(index: int, account: Mapping[str, Any], skips: Mapping[int, str], *,
                    forced: bool = False) -> dict[str, Any]:
    """A pin whose refresh token is also Codex's own login, which the router never refreshes."""
    return _pinned_400(index, skips, CODEX_LOGIN,
                       f"{_label(index, account)} is also Codex's own sign-in, which Codex refreshes itself; sign it "
                       f"in again with coswap add {index + 1} to give the pool its own login.", forced)


def pool_exhausted(reason: str, retry_after_ms: int, skips: Mapping[int, str]) -> dict[str, Any]:
    """writePoolExhausted's body."""
    return {"error": {"message": "All saved Codex accounts are temporarily unavailable for this request.",
                      "code": "codex_runtime_rotation_pool_exhausted", "reason": reason,
                      "retry_after_ms": retry_after_ms, "account_skip_reasons": _skips(skips),
                      "hint": "Open Codex Swap to check each account, sign in again where needed, or wait for a reset."}}


def min_wait_ms(pool: Pool | None, family: str, model: str | None, now: int) -> int:
    """The shortest wait until a temporarily blocked account recovers; 0 when none is known."""
    waits = [at - now for account in (pool["accounts"] if pool else []) if (at := recovery_at(account, family, model, now))]
    return math.ceil(min(waits)) if waits else 0
