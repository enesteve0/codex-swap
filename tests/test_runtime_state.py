"""Runtime facts must equal what codex-multi-auth's `status --json` reports on the same files.

Fixtures follow upstream's writers: saveQuotaCache (quota-cache.js), writeSnapshot
(runtime/runtime-observability.js), saveInferenceRequestTime (runtime/inference-activity.js),
ResetCreditService.save (runtime/reset-credits.js) and the router and helper status records
(scripts/codex-app-router.js, scripts/codex.js). Times sit far from every boundary, because
Node reads its clock about a second after the fixture is written.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import oracle
from codex_swap.pool import paths, store
from codex_swap.pool.record_id import resolve_record_id
from codex_swap.runtime_state import RuntimeState, read_runtime_state

CLI = oracle.COMPAT / "node_modules" / "codex-multi-auth" / "scripts" / "codex-multi-auth.js"
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
DROP = object()  # removes a field from _account's defaults

# Fails loudly and leaves a record (outside the temp home) on any network or process use.
NETWORK_GUARD = """
const fs = require("node:fs");
const blocked = (what) => () => { fs.appendFileSync(process.env.NETWORK_GUARD_LOG, what + "\\n"); throw new Error("blocked: " + what); };
const patch = (module, names, prefix) => { for (const name of names) if (typeof module[name] === "function") module[name] = blocked(prefix + name); };
require("node:net").Socket.prototype.connect = blocked("net.Socket.connect");
patch(require("node:net"), ["connect", "createConnection"], "net.");
patch(require("node:tls"), ["connect"], "tls.");
patch(require("node:http"), ["request", "get"], "http.");
patch(require("node:https"), ["request", "get"], "https.");
patch(require("node:dns"), ["lookup", "resolve", "resolve4", "resolve6", "resolveAny"], "dns.");
patch(require("node:dns").promises, ["lookup", "resolve", "resolve4", "resolve6", "resolveAny"], "dns.promises.");
patch(require("node:child_process"), ["spawn", "spawnSync", "exec", "execSync", "execFile", "execFileSync", "fork"], "child_process.");
globalThis.fetch = blocked("fetch");
require("node:module").syncBuiltinESMExports();
"""


# Fixture writers

@pytest.fixture
def multi(temp_home: Path) -> Path:
    return temp_home / ".codex" / "multi-auth"


@pytest.fixture
def now() -> int:
    return int(time.time() * 1000)


@pytest.fixture
def dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def _account(name: str, **fields: object) -> dict:
    account = {"refreshToken": f"rt-{name}", "accessToken": f"at-{name}", "addedAt": 1_700_000_000_000, "lastUsed": 1,
               "accountId": f"acct-{name}", "email": f"{name}@example.test", "enabled": True, "expiresAt": 4102444800000}
    account.update(fields)
    return {key: value for key, value in account.items() if value is not DROP}


def _save_pool(*accounts: dict) -> dict:
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": list(accounts), "activeIndex": 0}))
    pool = store.read_pool()
    assert pool is not None and len(pool["accounts"]) == len(accounts)
    return pool


def _write(path: Path, content: object, *, indent: int | None = 2, newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content, indent=indent)
    path.write_text(text + ("\n" if newline and not isinstance(content, str) else ""))


def _quota_cache(multi: Path, by_account_id: dict | None = None, by_email: dict | None = None,
                 by_workspace: dict | None = None) -> None:
    payload: dict = {"version": 1, "byAccountId": by_account_id or {}, "byEmail": by_email or {}}
    if by_workspace:
        payload["byWorkspace"] = by_workspace
    _write(multi / "quota-cache.json", payload)


def _entry(updated_at: int, primary: dict | None = None, secondary: dict | None = None) -> dict:
    return {"updatedAt": updated_at, "status": 200, "model": "gpt-5-codex", "planType": "plus",
            "primary": primary or {}, "secondary": secondary or {}}


def _window(used: float, now: int, *, reset_in: int | None = 2 * HOUR, minutes: int | None = 300) -> dict:
    window: dict = {"usedPercent": used}
    if minutes is not None:
        window["windowMinutes"] = minutes
    if reset_in is not None:
        window["resetAtMs"] = now + reset_in
    return window


def _snapshot(multi: Path, **fields: object) -> None:
    snapshot = {"version": 1, "updatedAt": 0, "currentRequestId": None, "responsesRequests": 3, "authRefreshRequests": 0,
                "diagnosticProbeRequests": 0, "lastAccountIndex": None, "lastAccountLabel": None,
                "lastAccountEmail": None, "lastAccountId": None, "lastRequestedWorkspaceId": None,
                "lastAccountUpdatedAt": None, "lastInferenceRequestAtByAccount": {},
                "runtimeMetrics": {"startedAt": 0, "totalRequests": 3, "successfulRequests": 3, "failedRequests": 0}}
    snapshot.update(fields)
    _write(multi / "runtime-observability.json", snapshot, newline=False)


def _router(multi: Path, pid: int, updated_at: int, state: str = "running", **fields: object) -> None:
    _write(multi / "app-bind" / "runtime-rotation-app-bind-status.json",
           {"version": 1, "kind": "codex-app-runtime-rotation-router", "state": state, "pid": pid,
            "startedAt": updated_at - HOUR, "updatedAt": updated_at, "baseUrl": "http://127.0.0.1:1",
            "totalRequests": 1, "lastAccountIndex": None, "lastAccountLabel": None, "lastAccountId": None,
            "lastAccountUpdatedAt": updated_at, **fields})


def _helper(multi: Path, pid: int, updated_at: int, name: str | None = None, **fields: object) -> None:
    record = {"version": 1, "kind": "codex-app-runtime-rotation-helper", "state": "running", "pid": pid,
              "startedAt": updated_at - HOUR, "updatedAt": updated_at, "lastAccountIndex": None,
              "lastAccountLabel": None, "lastAccountId": None, "lastAccountEmail": None,
              "lastAccountUpdatedAt": updated_at, **fields}
    _write(multi / (name or f"runtime-rotation-app-helper.{pid}.json"), record)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _activity_key(account_id: str | None, email: str | None, refresh: str | None = None) -> str:
    if account_id and email:
        identity = f"account:{account_id}::email:{email}"
    elif account_id or email:
        identity = f"account:{account_id}" if account_id else f"email:{email}"
    else:
        identity = f"refresh:{_sha256(refresh or '')}"
    return "sha256:" + _sha256(identity)


def _activity(multi: Path, key: str, content: str) -> None:
    _write(multi / "inference-activity" / f"{key[len('sha256:'):]}.json", content)


def _scope(record_id: str, workspace_id: str) -> str:
    return _sha256(json.dumps(["oauth", record_id, workspace_id], separators=(",", ":")))


def _jwt(claims: dict) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _reading(updated_at: int, now: int, used: float) -> dict:
    return {"updatedAt": updated_at, "availableCount": 1, "credits": [{"expiresAt": None, "title": "Reset"}],
            "ordinaryUsageAllowed": True, "planType": "plus",
            "primary": {"usedPercent": used, "resetsAt": (now + 3 * HOUR) // 1000, "windowDurationMins": 300},
            "secondary": {"usedPercent": 10, "resetsAt": None, "windowDurationMins": 10080}}


def _reset_credits(multi: Path, snapshots: dict) -> None:
    _write(multi / "reset-credits.json", {"version": 1, "policy": "manual", "snapshots": snapshots}, indent=None)


# Oracle

def _tree(root: Path) -> dict[str, tuple[int, int]]:
    tree = {}
    for directory, names, files in os.walk(root):
        for name in names + files:
            path = os.path.join(directory, name)
            info = os.lstat(path)
            tree[os.path.relpath(path, root)] = (info.st_size, info.st_mtime_ns)
    return tree


def _status(home: Path, node_args: tuple[str, ...] = (), **env: str) -> dict:
    """Upstream `status --json` in the temp home, which must leave every file there untouched."""
    before = _tree(home)
    done = subprocess.run([oracle.NODE, *node_args, str(CLI), "status", "--json"], capture_output=True, text=True,
                          encoding="utf-8", cwd=home, env=oracle.safe_env(home, **env), timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    assert _tree(home) == before, "status --json changed files in the temp home"
    return json.loads(done.stdout)


def _compare(home: Path, pool: dict, **env: str) -> RuntimeState:
    """Python's reading of the files, after checking it equals upstream's and wrote nothing."""
    status = _status(home, **env)
    upstream = RuntimeState(status["runtimeInUseIndex"], [a["lastInferenceRequestAt"] for a in status["accounts"]],
                            [a["quota"] for a in status["accounts"]])
    before = _tree(home)
    ours = read_runtime_state(pool)
    assert _tree(home) == before
    assert ours == upstream
    return ours


def _used(quota: dict | None) -> tuple:
    """(updatedAt, primary used, secondary used) for asserting which reading was reported."""
    if quota is None:
        return (None,)
    return quota["updatedAt"], quota["primary"].get("usedPercent"), quota["secondary"].get("usedPercent")


# Cached quota

def _lookup_fixture(multi: Path, now: int) -> tuple[dict, list[tuple]]:
    """Accounts found through each cache map, with decoys that must not be used; returns the expected readings."""
    t = now - 10 * MINUTE
    pool = _save_pool(
        _account("a"),
        _account("b", accountId=DROP),
        _account("c", accountId="ws-c1", recordId="record:c", currentWorkspaceIndex=1,
                 workspaces=[{"id": "ws-c1", "name": "One", "enabled": True}, {"id": "ws-c2", "name": "Two", "enabled": True}]),
        _account("d", accountId="ws-d", workspaces=[{"id": "ws-d", "name": "Solo", "enabled": True}]),
        _account("e", accountId=DROP, accessToken=_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "ws-e"}})),
        _account("f", accountId="org-f", codexCliMirror={"forAccountId": "org-f", "accountId": "ws-f"}),
        _account("g"),
        _account("h", addedAt=DROP),
        _account("j", accountId="org-j", accessToken=_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "ws-j"}})),
    )
    rows = pool["accounts"]
    _quota_cache(
        multi,
        by_account_id={"acct-a": _entry(t - 1, _window(11, now), _window(12, now, minutes=10080)),
                       "ws-c1": _entry(t, _window(99, now)),          # c's stored binding, not its selection
                       "ws-d": _entry(t - 4, _window(98, now)),       # older than d's scoped entry
                       "org-f": _entry(t, _window(97, now)),
                       "acct-g": _entry(t - 7, _window(71, now)),     # newer than g's scoped entry
                       "acct-h": _entry(t - 8, _window(81, now)),
                       "org-j": _entry(t, _window(95, now))},         # j's alias, not its workspace
        by_email={"b@example.test": _entry(t - 2, _window(21, now)),
                  "e@example.test": _entry(t, _window(96, now))},      # e has a claim, so no legacy fallback
        by_workspace={_scope("record:c", "ws-c2"): _entry(t - 3, _window(31, now)),
                      _scope(resolve_record_id(rows[3]), "ws-d"): _entry(t - 4, _window(41, now)),
                      _scope(resolve_record_id(rows[4]), "ws-e"): _entry(t - 5, _window(51, now)),
                      _scope(resolve_record_id(rows[5]), "ws-f"): _entry(t - 6, _window(61, now)),
                      _scope(resolve_record_id(rows[6]), "acct-g"): _entry(t - 9, _window(70, now)),
                      # Without addedAt there is no record identity, so this key is never looked up.
                      _scope(resolve_record_id(rows[7]), "acct-h"): _entry(t, _window(94, now)),
                      _scope(resolve_record_id(rows[8]), "ws-j"): _entry(t - 10, _window(91, now))},
    )
    expected = [(t - 1, 11, 12), (t - 2, 21, None), (t - 3, 31, None), (t - 4, 41, None), (t - 5, 51, None),
                (t - 6, 61, None), (t - 7, 71, None), (t - 8, 81, None), (t - 10, 91, None)]
    return pool, expected


@oracle.requires_oracle
def test_quota_is_found_by_workspace_account_id_or_email(temp_home: Path, multi: Path, now: int) -> None:
    pool, expected = _lookup_fixture(multi, now)
    state = _compare(temp_home, pool)
    assert [_used(quota) for quota in state.cached_quota] == expected


@oracle.requires_oracle
def test_shared_emails_and_ids_do_not_borrow_legacy_entries(temp_home: Path, multi: Path, now: int) -> None:
    t = now - 10 * MINUTE
    pool = _save_pool(
        _account("h1", email="shared@example.test"), _account("h2", email="Shared@Example.test "),
        _account("i1", accountId="team"), _account("i2", accountId="team"),
    )
    _quota_cache(multi, by_account_id={"acct-h2": _entry(t, _window(22, now)), "team": _entry(t, _window(99, now))},
                 by_email={"shared@example.test": _entry(t, _window(98, now)), "i1@example.test": _entry(t - 1, _window(31, now))})
    # The id is shared, so the email (unique) names the in-use account.
    _snapshot(multi, updatedAt=now - MINUTE, lastAccountId="team", lastAccountEmail="i2@example.test", lastAccountIndex=0)
    state = _compare(temp_home, pool)
    assert [_used(quota) for quota in state.cached_quota] == [(None,), (t, 22, None), (t - 1, 31, None), (None,)]
    assert state.in_use_index == 3


@oracle.requires_oracle
def test_expired_windows_are_reported_empty(temp_home: Path, multi: Path, now: int) -> None:
    pool = _save_pool(*(_account(f"x{n}") for n in range(7)))
    live = _window(30, now, reset_in=3 * DAY, minutes=10080)
    _quota_cache(multi, by_account_id={
        "acct-x0": _entry(now - HOUR, _window(90, now, reset_in=-HOUR), live),           # reset time passed
        "acct-x1": _entry(now - 6 * HOUR, _window(91, now, reset_in=None), live),        # 5h window elapsed
        "acct-x2": _entry(now - 2 * DAY, _window(92, now, reset_in=-DAY), _window(93, now, reset_in=-HOUR)),
        "acct-x3": _entry(now - HOUR, {"usedPercent": 94, "resetAtMs": 0}, live),        # 0 is a reset time
        "acct-x4": _entry(now - HOUR, {"windowMinutes": 300}, {"resetAtMs": now + HOUR}),  # nothing reported
        "acct-x5": _entry(now - 30 * DAY, {"usedPercent": 95}, {"usedPercent": 96.5}),   # no expiry known
        "acct-x6": _entry(now - 30 * DAY, {"usedPercent": 97, "windowMinutes": 0}, {}),
    })
    state = _compare(temp_home, pool)
    assert state.cached_quota[0] == {"updatedAt": now - HOUR, "primary": {}, "secondary": live}
    assert state.cached_quota[1]["primary"] == {} and state.cached_quota[3]["primary"] == {}
    assert state.cached_quota[2] is None and state.cached_quota[4] is None
    assert [_used(state.cached_quota[n])[1:] for n in (5, 6)] == [(95, 96.5), (97, None)]


@oracle.requires_oracle
def test_a_fresh_reset_credit_reading_replaces_an_older_cache_entry(temp_home: Path, multi: Path, now: int) -> None:
    names = ["r1", "r2", "r3", "r4", "r5"]
    pool = _save_pool(*(_account(n, recordId=f"record:{n}") for n in names[:4]),
                      _account("r5", recordId="record:r5", enabled=False),
                      _account("r6", recordId="record:r6", workspaces=[{"id": "acct-r6", "name": "Off", "enabled": False}]))
    cached = {f"acct-{n}": _entry(now - 10 * MINUTE, _window(20, now)) for n in ("r1", "r2", "r5", "r6")}
    cached["acct-r3"] = _entry(now - 5_000, _window(23, now))
    _quota_cache(multi, by_account_id=cached)
    _reset_credits(multi, {
        _scope("record:r1", "acct-r1"): _reading(now - 20_000, now, 81),
        _scope("record:r2", "acct-r2"): _reading(now - 5 * MINUTE, now, 82),   # older than a minute
        _scope("record:r3", "acct-r3"): _reading(now - 20_000, now, 83),       # older than the cache entry
        _scope("record:r4", "acct-r4"): _reading(now - 20_000, now, 84),       # no cache entry at all
        _scope("record:r5", "acct-r5"): _reading(now - 20_000, now, 85),       # disabled: no reset target
        _scope("record:r6", "acct-r6"): _reading(now - 20_000, now, 86),       # disabled workspace: none either
    })
    state = _compare(temp_home, pool)
    reset_at = (now + 3 * HOUR) // 1000 * 1000
    assert state.cached_quota[0] == {"updatedAt": now - 20_000, "primary": {"usedPercent": 81, "resetAtMs": reset_at, "windowMinutes": 300},
                                     "secondary": {"usedPercent": 10, "windowMinutes": 10080}}
    assert [_used(quota) for quota in state.cached_quota[1:]] == [
        (now - 10 * MINUTE, 20, None), (now - 5_000, 23, None), (now - 20_000, 84, 10), (now - 10 * MINUTE, 20, None),
        (now - 10 * MINUTE, 20, None)]


# Missing, partial and corrupt files

def _corrupt(case: str, multi: Path, now: int) -> None:
    key_a = _activity_key("acct-a", "a@example.test")
    entry = _entry(now - MINUTE, _window(40, now))
    if case == "corrupt cache":
        _write(multi / "quota-cache.json", "{not json")
    elif case == "truncated cache":
        _write(multi / "quota-cache.json", json.dumps({"version": 1, "byAccountId": {"acct-a": entry}}, indent=2)[:60])
    elif case == "cache version 2":
        _write(multi / "quota-cache.json", {"version": 2, "byAccountId": {"acct-a": entry}, "byEmail": {}})
    elif case == "NaN literal":  # JSON.parse rejects the whole file
        _write(multi / "quota-cache.json", json.dumps({"version": 1, "byAccountId": {"acct-a": entry, "acct-z": {
            **entry, "primary": {"usedPercent": float("nan")}}}, "byEmail": {}}, indent=2))
    elif case == "cache version true":
        _write(multi / "quota-cache.json", {"version": True, "byAccountId": {"acct-a": entry}, "byEmail": {}})
    elif case == "invalid entries":
        _quota_cache(multi, by_account_id={"acct-a": {**entry, "model": " "}, "acct-b": {**entry, "status": "200"},
                                           "acct-c": {**entry, "primary": {"usedPercent": "40"}, "secondary": [1]}})
    elif case == "corrupt snapshot":
        _write(multi / "runtime-observability.json", '{"version": 1, "lastAccountId": "acct-a", "updatedAt": ')
    elif case == "snapshot version 2":
        _snapshot(multi, version=2, updatedAt=now, lastAccountId="acct-a", lastInferenceRequestAtByAccount={key_a: now})
    elif case == "snapshot array":
        _write(multi / "runtime-observability.json", [{"lastAccountId": "acct-a", "updatedAt": now}])
    elif case == "bad activity files":
        _activity(multi, key_a, "garbage")
        _activity(multi, _activity_key("acct-b", "b@example.test"), f"{now}" + " " * (64 - len(str(now))))
        _activity(multi, _activity_key("acct-c", "c@example.test"), "-5\n")
    elif case == "bad reset credits":
        valid, invalid = _reading(now - 20_000, now, 81), {**_reading(now - 20_000, now, 82), "availableCount": -1}
        _quota_cache(multi, by_account_id={"acct-a": entry})
        _reset_credits(multi, {_scope("record:a", "acct-a"): valid, "other": invalid})
    elif case == "symlinked reset credits":
        if os.name == "nt":
            pytest.skip("symlinks need extra privileges on Windows")
        _quota_cache(multi, by_account_id={"acct-a": entry})
        _reset_credits(multi, {_scope("record:a", "acct-a"): _reading(now - 20_000, now, 81)})
        os.replace(multi / "reset-credits.json", multi / "real-reset-credits.json")
        os.symlink(multi / "real-reset-credits.json", multi / "reset-credits.json")
    elif case == "corrupt router and helper":
        _write(multi / "app-bind" / "runtime-rotation-app-bind-status.json", "{")
        _write(multi / f"runtime-rotation-app-helper.{os.getpid()}.json", "[]")
        _snapshot(multi, updatedAt=now - MINUTE, lastAccountIndex=1)


@oracle.requires_oracle
@pytest.mark.parametrize("case", ["no files", "corrupt cache", "truncated cache", "cache version 2", "NaN literal",
                                  "cache version true", "invalid entries", "corrupt snapshot", "snapshot version 2",
                                  "snapshot array", "bad activity files", "bad reset credits",
                                  "symlinked reset credits", "corrupt router and helper"])
def test_unreadable_files_read_as_nothing(case: str, temp_home: Path, multi: Path, now: int) -> None:
    pool = _save_pool(_account("a", recordId="record:a"), _account("b"), _account("c"))
    _corrupt(case, multi, now)
    state = _compare(temp_home, pool)
    assert state.last_inference_at == [None, None, None]
    expected_quota = (now - MINUTE, 40, None) if "reset credits" in case else (None,)
    assert [_used(quota) for quota in state.cached_quota] == [expected_quota, (None,), (None,)]
    assert state.in_use_index == (1 if case == "corrupt router and helper" else None)


# Last routed

@oracle.requires_oracle
@pytest.mark.parametrize(("fields", "expected"), [
    ({"lastAccountId": "acct-c", "lastAccountIndex": 0}, 2),                      # id beats a stale index
    ({"lastAccountEmail": " B@Example.test "}, 1),
    ({"lastAccountIndex": 2.7}, 2),
    ({"lastAccountIndex": 0, "lastAccountEmail": "nobody@example.test"}, None),  # index vetoed by the email
    ({"lastAccountIndex": 1, "lastAccountId": "acct-unknown"}, None),            # ... or by the id
    ({"lastAccountIndex": 5}, None),
    ({"lastAccountId": "acct-a", "updatedAt": -25 * HOUR}, None),                # older than a day
    ({"lastAccountId": "acct-a", "updatedAt": -25 * HOUR, "lastAccountUpdatedAt": -HOUR}, 0),
    ({"lastAccountId": "acct-a", "updatedAt": None}, None),                      # no time at all
])
def test_runtime_snapshot_names_the_account_in_use(fields: dict, expected: int | None, temp_home: Path,
                                                   multi: Path, now: int) -> None:
    pool = _save_pool(_account("a"), _account("b"), _account("c"))
    fields = {"updatedAt": -MINUTE, **fields}
    times = {key: (now + value if isinstance(value, int) else 0)
             for key, value in fields.items() if key in ("updatedAt", "lastAccountUpdatedAt")}
    _snapshot(multi, **{**fields, **times})
    assert _compare(temp_home, pool).in_use_index == expected


@oracle.requires_oracle
@pytest.mark.parametrize("case", ["router newer", "router dead", "router stopped", "router updatedAt stale",
                                  "tie goes to snapshot", "helper newest", "legacy helper file", "helper stale",
                                  "helper wrong kind", "helper from the future", "unmatched helper falls through",
                                  "newest helper hides older ones"])
def test_router_and_helper_records_name_the_account_in_use(case: str, temp_home: Path, multi: Path, now: int,
                                                          dead_pid: int) -> None:
    pool = _save_pool(_account("a"), _account("b"), _account("c"))
    _snapshot(multi, updatedAt=now - 2 * MINUTE, lastAccountId="acct-a")
    live = os.getpid()
    expected = {"router newer": 1, "router dead": 0, "router stopped": 0, "router updatedAt stale": 0,
                "tie goes to snapshot": 0, "helper newest": 2, "legacy helper file": 2, "helper stale": 0,
                "helper wrong kind": 0, "helper from the future": 0, "unmatched helper falls through": 1,
                "newest helper hides older ones": 0}[case]
    if case in ("router newer", "router dead", "router stopped", "unmatched helper falls through"):
        pid = dead_pid if case == "router dead" else live
        _router(multi, pid, now - MINUTE, "stopped" if case == "router stopped" else "running",
                lastAccountId="acct-b", lastAccountIndex=1)
    if case == "router updatedAt stale":  # upstream does not read the router's lastAccountUpdatedAt
        _router(multi, live, now - 25 * HOUR, lastAccountUpdatedAt=now - MINUTE, lastAccountId="acct-b")
    if case == "tie goes to snapshot":
        _router(multi, live, now - 2 * MINUTE, lastAccountId="acct-b")
    if case in ("helper newest", "legacy helper file"):
        name = "runtime-rotation-app-helper.json" if case == "legacy helper file" else None
        _helper(multi, live, now - 10_000, name, lastAccountEmail="c@example.test")
    if case == "helper stale":
        _helper(multi, live, now - 30 * MINUTE, lastAccountUpdatedAt=now - 10_000, lastAccountId="acct-c")
    if case == "helper wrong kind":
        _helper(multi, live, now - 10_000, kind="codex-app-runtime-rotation-router", lastAccountId="acct-c")
    if case == "helper from the future":
        _helper(multi, live, now - 10_000, startedAt=now + HOUR, lastAccountId="acct-c")
    if case == "unmatched helper falls through":
        _helper(multi, live, now - 10_000, lastAccountId="acct-unknown", lastAccountIndex=7)
    if case == "newest helper hides older ones":
        _helper(multi, live, now - 5_000, lastAccountId="acct-unknown")
        _helper(multi, live, now - 10_000, "runtime-rotation-app-helper.json", lastAccountId="acct-c")
    assert _compare(temp_home, pool).in_use_index == expected


# Last inference request

@oracle.requires_oracle
def test_inference_times_merge_the_snapshot_and_activity_files(temp_home: Path, multi: Path, now: int) -> None:
    pool = _save_pool(_account("a"), _account("b"), _account("c"), _account("d"), _account("e"),
                      _account("f", accountId=DROP, email=DROP), _account("g", accountId=DROP))
    keys = [_activity_key(f"acct-{n}", f"{n}@example.test") for n in "abcde"]
    keys += [_activity_key(None, None, "rt-f"), _activity_key(None, "g@example.test")]
    t = now - HOUR
    _snapshot(multi, updatedAt=now - MINUTE, lastInferenceRequestAtByAccount={
        keys[0]: t + 1, keys[2]: t + 30, keys[3]: t + 4, keys[6]: t + 7,
        "sha256:" + "A" * 64: t + 99, "account:acct-e": t + 99, keys[4]: -1})
    for index, at in ((1, t + 2), (2, t + 3), (3, t + 40), (5, t + 6)):
        _activity(multi, keys[index], json.dumps(at) + "\n")
    state = _compare(temp_home, pool)
    assert state.last_inference_at == [t + 1, t + 2, t + 30, t + 40, None, t + 6, t + 7]


# Side effects

@oracle.requires_oracle
def test_status_reads_local_files_without_network_or_processes(temp_home: Path, multi: Path, now: int,
                                                              tmp_path: Path) -> None:
    guard, log = tmp_path / "network-guard.cjs", tmp_path / "network-guard.log"
    guard.write_text(NETWORK_GUARD)
    probe = subprocess.run([oracle.NODE, "-r", str(guard), "-e", "try { fetch('http://127.0.0.1:9'); } catch {}"],
                           env={**oracle.safe_env(temp_home), "NETWORK_GUARD_LOG": str(log)}, cwd=tmp_path, timeout=60)
    assert probe.returncode == 0 and log.read_text() == "fetch\n"  # the guard notices a request
    log.unlink()
    pool, expected = _lookup_fixture(multi, now)
    _snapshot(multi, updatedAt=now - 2 * MINUTE, lastAccountId="acct-a",
              lastInferenceRequestAtByAccount={_activity_key("acct-a", "a@example.test"): now - HOUR})
    _router(multi, os.getpid(), now - MINUTE, lastAccountId="acct-g")
    _helper(multi, os.getpid(), now - 10_000, lastAccountId="acct-h")
    _activity(multi, _activity_key("acct-g", "g@example.test"), f"{now - HOUR}\n")
    _reset_credits(multi, {_scope("record:c", "ws-c2"): _reading(now - 20_000, now, 77)})
    status = _status(temp_home, ("-r", str(guard)), NETWORK_GUARD_LOG=str(log))
    assert not log.exists(), log.read_text()
    state = read_runtime_state(pool)
    assert state.in_use_index == status["runtimeInUseIndex"] == 7
    assert state.cached_quota == [account["quota"] for account in status["accounts"]]
    assert [_used(quota)[1] for quota in state.cached_quota] == [77 if n == 2 else row[1] for n, row in enumerate(expected)]


def test_reading_never_writes_and_tolerates_a_missing_directory(temp_home: Path, now: int) -> None:
    pool = _save_pool(_account("a"), _account("b"))
    before = _tree(temp_home)
    missing = str(temp_home / "nowhere")
    assert read_runtime_state(pool, missing, now) == RuntimeState(None, [None, None], [None, None])
    assert read_runtime_state({"version": 3, "accounts": [], "activeIndex": 0}) == RuntimeState(None, [], [])
    assert _tree(temp_home) == before and not os.path.exists(missing)


def test_malformed_values_degrade_instead_of_raising(temp_home: Path, multi: Path, now: int) -> None:
    # Upstream itself throws on some of these (a numeric lastAccountId), so there is no oracle answer.
    pool = _save_pool(
        _account("a", workspaces=[{"id": 7}], currentWorkspaceIndex="0"),
        _account("b", workspaces=["ws"], codexCliMirror="mirror", accessToken="a.%%%.c"),
        _account("c", accountId="org-c", codexCliMirror={"forAccountId": "org-c", "accountId": 5}, accessToken="x.e30.y"),
    )
    _snapshot(multi, updatedAt=now, lastAccountId=123, lastAccountEmail=["x"], lastAccountIndex="1",
              lastInferenceRequestAtByAccount=[1, 2])
    _quota_cache(multi, by_account_id={"acct-a": {**_entry(now), "primary": "x", "secondary": None}})
    (multi / "inference-activity").mkdir()
    (multi / "inference-activity" / f"{_activity_key('acct-b', 'b@example.test')[7:]}.json").mkdir()
    (multi / "app-bind" / "runtime-rotation-app-bind-status.json").mkdir(parents=True)
    _helper(multi, -1, now, lastAccountId="acct-a")
    _write(multi / "reset-credits.json", {"version": 1, "snapshots": {"k": {"updatedAt": now, "primary": 5}}})
    assert read_runtime_state(pool) == RuntimeState(None, [None, None, None], [None, None, None])
