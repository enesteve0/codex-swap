"""Token refresh must interoperate with codex-multi-auth's own router (compat/ oracle).

Upstream's token URL is fixed to auth.openai.com; the driver redirects exactly that URL to the
same local fake endpoint Python uses, so both sides' requests are counted in one place.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import oracle
from codex_swap.auth import refresh
from codex_swap.pool import paths, store
from codex_swap.pool.record_id import resolve_record_id
from codex_swap.proxy import policy
from test_refresh import (FAR, NOW, REUSED, FakeTokenEndpoint, Reply, access_token, endpoint,  # noqa: F401
                          fresh_module_state, jwt, native_access, row, token_body)

pytestmark = oracle.requires_oracle


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def lease_dir() -> Path:
    return Path(paths.multi_auth_dir()) / "refresh-leases"


def last_json(stdout: str) -> dict:
    return json.loads(stdout.rstrip("\n").split("\n")[-1])


def clear_pool_files(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for name in os.listdir(os.path.dirname(path)):
        if name.startswith(os.path.basename(path)):
            target = os.path.join(os.path.dirname(path), name)
            os.rmdir(target) if os.path.isdir(target) else os.unlink(target)


# --- Lease interop ------------------------------------------------------------------------

def test_python_leader_and_upstream_follower_spend_the_token_once(endpoint: FakeTokenEndpoint, temp_home: Path) -> None:
    rotated = token_body(access_token(), "rt-rotated")
    endpoint.replies["rt-1"] = Reply(body=rotated)
    endpoint.gate = threading.Event()
    path = str(Path(paths.pool_path()))
    store.transaction(lambda _: {"version": 3, "accounts": [row()], "activeIndex": 0}, path)
    outcome: dict[str, Any] = {}
    leader = threading.Thread(target=lambda: outcome.update(fresh=refresh.ensure_fresh(row(), auth_base=endpoint.base,
                                                                                               now_ms=NOW)))
    leader.start()
    assert endpoint.arrived.wait(10)  # Python holds the lease; its request is in flight.
    follower = oracle.spawn("refresh_queue", temp_home, token="rt-1", fakeBase=endpoint.base)
    assert follower.stdout and follower.stdout.readline() == "READY\n"
    time.sleep(0.5)  # several of upstream's 150 ms polls against our lock
    endpoint.gate.set()
    leader.join(15)
    out, err = follower.communicate(timeout=60)
    assert follower.returncode == 0, err[-2000:]
    upstream = last_json(out)
    assert upstream["lockAtStart"] is True and upstream["elapsedMs"] >= 400
    assert endpoint.count() == 1
    assert upstream["result"]["refresh"] == outcome["fresh"]["refreshToken"] == "rt-rotated"
    assert upstream["result"]["access"] == outcome["fresh"]["accessToken"]
    assert upstream["result"]["expires"] == outcome["fresh"]["expiresAt"]
    assert store.read_pool(path)["accounts"][0]["refreshToken"] == "rt-rotated"


def test_upstream_leader_and_python_follower_spend_the_token_once(endpoint: FakeTokenEndpoint, temp_home: Path) -> None:
    endpoint.replies["rt-1"] = Reply(body=token_body(access_token(), "rt-rotated", id_token="idt"))
    endpoint.gate = threading.Event()
    leader = oracle.spawn("refresh_queue", temp_home, token="rt-1", fakeBase=endpoint.base)
    assert endpoint.arrived.wait(30)  # upstream holds the lease; its request is in flight.
    lock_file = lease_dir() / f"{sha('rt-1')}.lock"
    assert lock_file.exists()
    outcome: dict[str, Any] = {}

    def follow() -> None:
        started = time.monotonic()
        outcome["result"] = refresh._refresh("rt-1", endpoint.base, None)
        outcome["waited"] = time.monotonic() - started

    follower = threading.Thread(target=follow)
    follower.start()
    time.sleep(0.5)
    assert follower.is_alive()  # waiting on upstream's lock, not refreshing
    endpoint.gate.set()
    follower.join(15)
    out, err = leader.communicate(timeout=60)
    assert leader.returncode == 0, err[-2000:]
    upstream = last_json(out)
    assert upstream["lockAtStart"] is False and endpoint.count() == 1
    assert outcome["result"] == upstream["result"] and outcome["result"]["refresh"] == "rt-rotated"
    assert outcome["waited"] >= 0.45
    assert not lock_file.exists()


def test_neither_side_steals_an_expired_lock_left_by_a_dead_holder(endpoint: FakeTokenEndpoint, temp_home: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Both wait out their budget and leave the lock. Upstream then reports the lease as busy; Codex
    Swap, seeing the owner is gone, says the login needs sign-in (the deviation in docs/PYTHON-PORT.md):
    that lock is never released, so no wait ever ends it."""
    monkeypatch.setenv("CODEX_AUTH_REFRESH_LEASE_WAIT_MS", "1000")
    lease_dir().mkdir(parents=True)
    lock_file = lease_dir() / f"{sha('rt-1')}.lock"
    dead = json.dumps({"tokenHash": sha("rt-1"), "pid": 999_999_999, "acquiredAt": 1_000, "expiresAt": 31_000,
                       "nonce": "00000000-0000-4000-8000-000000000000"}) + "\n"
    lock_file.write_text(dead)
    started = time.monotonic()
    with pytest.raises(refresh.RefreshError, match="a refresh was interrupted — sign in again") as caught:
        refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    python_wait = time.monotonic() - started
    upstream = oracle.call("refresh_queue", temp_home, env=oracle.safe_env(temp_home, CODEX_AUTH_REFRESH_LEASE_WAIT_MS="1000"),
                           token="rt-1", fakeBase=endpoint.base)
    assert (caught.value.reason, caught.value.invalidated) == ("lease_orphaned", True)
    assert upstream["result"] == {"type": "failed", "reason": "coordination_error",
                                  "message": "Refresh blocked by lease coordination."}
    assert 0.9 < python_wait < 15 and 900 <= upstream["elapsedMs"] < 15_000  # both waited out the 1 s budget
    assert endpoint.count() == 0 and lock_file.read_text() == dead


@pytest.mark.parametrize("age_ms, followed", [(5_000, True), (21_000, False)])
def test_both_sides_honor_the_twenty_second_result_lifetime(endpoint: FakeTokenEndpoint, temp_home: Path,
                                                            age_ms: int, followed: bool) -> None:
    published = {"type": "success", "access": "at-published", "refresh": "rt-published", "expires": FAR,
                 "multiAccount": True}
    lease_dir().mkdir(parents=True)
    for token in ("rt-py", "rt-node"):
        (lease_dir() / f"{sha(token)}.result.json").write_text(json.dumps(
            {"tokenHash": sha(token), "createdAt": time.time() * 1000 - age_ms, "result": published}) + "\n")
    python_result = refresh._refresh("rt-py", endpoint.base, None)
    upstream_result = oracle.call("refresh_queue", temp_home, token="rt-node", fakeBase=endpoint.base)["result"]
    assert (python_result == published) is followed and (upstream_result == published) is followed
    assert endpoint.count("rt-py") == endpoint.count("rt-node") == (0 if followed else 1)


# --- Pending-auth interop -----------------------------------------------------------------

def entry(prior: str, new: str, at: int, record_id: str | None = None, **extra: Any) -> dict:
    value = {"prior": sha(prior), "recordId": record_id, "refreshToken": new, "accessToken": f"at-{new}",
             "expiresAt": FAR, "at": at, **extra}
    return {k: v for k, v in value.items() if v is not None}


def journal(*entries: dict) -> str:
    return json.dumps({"version": 1, "entries": list(entries)}) + "\n"


def auth(prior: str, new: str, at: int, record_id: str | None = None) -> dict:
    value = {"priorRefreshToken": prior, "recordId": record_id, "refreshToken": new, "accessToken": f"at-{new}",
             "expiresAt": FAR, "at": at}
    return {k: v for k, v in value.items() if v is not None}


# 1000 entries, each `at` shared by two of them: the cap drops the oldest, ties in array order.
CAPPED = journal(*[entry(f"old-{i}", f"n-{i}", at=(i * 7919) % 500) for i in range(1000)])
PENDING_CASES = [
    {"journalText": None, "auth": auth("rt-1", "rt-2", NOW, "record:a")},
    {"journalText": None, "auth": auth("rt-1", "rt-2", NOW)},
    # Chaining: rt-1 is itself only journaled (spent rt-0); the entry follows to rt-2 and gains the id.
    {"journalText": journal(entry("rt-0", "rt-1", 5)), "auth": auth("rt-1", "rt-2", NOW, "record:a")},
    {"journalText": journal(entry("rt-0", "rt-1", 5, " record:old ")), "auth": auth("rt-1", "rt-2", NOW, "record:a")},
    # Entries keyed by the spent or the new token are replaced; unknown fields are dropped.
    {"journalText": journal(entry("rt-1", "x", 1), entry("rt-2", "y", 2), entry("rt-9", "z", 3, extra="dropped")),
     "auth": auth("rt-1", "rt-2", NOW)},
    {"journalText": CAPPED, "auth": auth("rt-1", "rt-2", 0, "record:a")},
    # A torn journal, or one upstream's schema rejects (null recordId), is never replaced.
    {"journalText": journal(entry("old-3", "n-3", 1))[:-3], "auth": auth("rt-1", "rt-2", NOW)},
    {"journalText": json.dumps({"version": 1, "entries": [{**entry("a", "b", 1), "recordId": None}]}),
     "auth": auth("rt-1", "rt-2", NOW)},
    {"journalText": None, "resetMarker": True, "auth": auth("rt-1", "rt-2", NOW)},
]


def python_record(case: dict) -> dict:
    path = paths.pool_path()
    clear_pool_files(path)
    if case["journalText"] is not None:
        Path(store.pending_auth_path(path)).write_text(case["journalText"])
    if case.get("resetMarker"):
        Path(store.reset_marker_path(path)).write_text("")
    a = case["auth"]
    try:
        refresh.record_pending_auth(path, prior_refresh_token=a["priorRefreshToken"], record_id=a.get("recordId"),
                                    refresh_token=a["refreshToken"], access_token=a["accessToken"],
                                    expires_at=a["expiresAt"], at=a["at"])
        error = None
    except ValueError:
        error = True
    pending = Path(store.pending_auth_path(path))
    return {"error": error, "text": pending.read_text() if pending.exists() else None}


def test_pending_auth_journals_are_byte_identical(temp_home: Path) -> None:
    upstream = oracle.call("pending_record_many", temp_home, cases=PENDING_CASES)["results"]
    for case, expected in zip(PENDING_CASES, upstream):
        python = python_record(case)
        assert python["text"] == expected["text"], case
        assert bool(python["error"]) == ("error" in expected), (case, expected)
    capped = json.loads(upstream[5]["text"])["entries"]
    assert len(capped) == 1000 and capped[-1]["prior"] == sha("rt-1")
    assert upstream[-1]["error"] == "ESTALE"


def test_a_python_journal_entry_is_applied_by_upstream_and_back(temp_home: Path) -> None:
    path = paths.pool_path()
    store.transaction(lambda _: {"version": 3, "accounts": [row(refreshToken="rt-1", authInvalidatedAt=5,
                                                                cooldownReason="auth-failure", coolingDownUntil=FAR),
                                                            row(refreshToken="rt-b", accountId="acct-b", email="b@x.test")],
                                 "activeIndex": 0}, path)
    refresh.record_pending_auth(path, prior_refresh_token="rt-1", record_id="record:a", refresh_token="rt-2",
                                access_token="at-rt-2", expires_at=FAR, at=NOW)
    loaded = oracle.call("load", temp_home)["result"]
    assert loaded["accounts"][0]["refreshToken"] == "rt-2" and loaded["accounts"][0]["recordId"] == "record:a"
    assert "authInvalidatedAt" not in loaded["accounts"][0] and "cooldownReason" not in loaded["accounts"][0]
    assert {k: v for k, v in loaded.items() if not k.startswith("restore")} == store.read_pool(path)
    # Upstream journals the next rotation of that journaled token (its op starts from a clean
    # pool directory); a pool still holding the spent rt-1 then reads as rt-3 on both sides.
    upstream_journal = oracle.call("pending_record_many", temp_home, cases=[
        {"journalText": journal(entry("rt-1", "rt-2", NOW, "record:a")), "auth": auth("rt-2", "rt-3", NOW + 1)}])
    store.transaction(lambda _: {"version": 3, "accounts": [row(refreshToken="rt-1")], "activeIndex": 0}, path)
    Path(store.pending_auth_path(path)).write_text(upstream_journal["results"][0]["text"])
    assert store.read_pool(path)["accounts"][0]["refreshToken"] == "rt-3"
    assert store.read_pool(path) == {k: v for k, v in oracle.call("load", temp_home)["result"].items()
                                     if not k.startswith("restore")}


# --- Persisted rotation and failure handling vs ensureFreshAccessToken ----------------------

def pool_text(*accounts: dict, **extra: Any) -> str:
    return json.dumps({"version": 3, "accounts": list(accounts), "activeIndex": 0, **extra}, indent=2)


def scenario(name: str, accounts: list[dict], reply: Reply | None, index: int = 0) -> dict:
    return {"name": name, "accounts": accounts, "reply": reply, "index": index}


ROTATED = access_token("acct-1", "one@example.test")
SCENARIOS = [
    scenario("legacy row without recordId", [row(refreshToken="rt-a")],
             Reply(body=token_body(ROTATED, "rt-a2"))),
    scenario("stored recordId, org-sourced workspace keeps its id",
             [row(refreshToken="rt-b", recordId="record:b", accountId="org-ws", accountIdSource="org")],
             Reply(body=token_body(access_token("acct-tok"), "rt-b2"))),
    scenario("id_token-sourced id follows the token", [row(refreshToken="rt-c", accountIdSource="id_token")],
             Reply(body=token_body(access_token("acct-new", "New@Example.test"), "rt-c2"))),
    scenario("no source: the id follows the token", [row(refreshToken="rt-d", accountIdSource=None)],
             Reply(body=token_body(access_token("acct-new"), "rt-d2"))),
    scenario("invalidated row with an auth cooldown is cleared",
             [row(refreshToken="rt-e", enabled=True, authInvalidatedAt=NOW - 5, authInvalidationErrorCode="token_invalidated",
                  coolingDownUntil=NOW + 200_000, cooldownReason="auth-failure")],
             Reply(body=token_body(ROTATED, "rt-e2"))),
    scenario("live rate-limit cooldown survives", [row(refreshToken="rt-f", coolingDownUntil=NOW + 60_000,
                                                       cooldownReason="rate-limit")],
             Reply(body=token_body(ROTATED, "rt-f2"))),
    scenario("expired network cooldown is cleared", [row(refreshToken="rt-g", coolingDownUntil=NOW - 1,
                                                         cooldownReason="network-error")],
             Reply(body=token_body(ROTATED, "rt-g2"))),
    scenario("no refresh_token in the response keeps the token", [row(refreshToken="rt-h")],
             Reply(body=token_body(ROTATED, None, id_token="idt"))),
    scenario("second member of a shared workspace",
             [row(refreshToken="rt-i1", email="one@example.test"),
              row(refreshToken="rt-i2", email="two@example.test", recordId="record:i2", lastUsed=5)],
             Reply(body=token_body(access_token("acct-1", "two@example.test"), "rt-i3")), index=1),
    scenario("usable token: no request, no write", [row(refreshToken="rt-j", expiresAt=NOW + 61_000)], None),
    scenario("invalidation phrase", [row(refreshToken="rt-k")],
             Reply(status=401, body={"error": {"message": "Your authentication token has been invalidated. Please sign in again.",
                                               "code": "token_invalidated"}})),
    scenario("server error", [row(refreshToken="rt-m")], Reply(status=503, body="<html>busy</html>")),
    scenario("connection dropped", [row(refreshToken="rt-n")], Reply(close=True)),
    scenario("200 that is not JSON", [row(refreshToken="rt-o")], Reply(body="{oops")),
    scenario("200 failing the schema", [row(refreshToken="rt-p")], Reply(body={"access_token": "at", "expires_in": -1})),
    scenario("empty refresh_token", [row(refreshToken="rt-q")], Reply(body=token_body(ROTATED, ""))),
    scenario("short auth cooldown extended by an invalidation", [row(refreshToken="rt-s", coolingDownUntil=NOW + 5_000,
                                                                     cooldownReason="auth-failure")],
             Reply(status=401, body="Encountered invalidated oauth token for user, failing request")),
    scenario("phrase on a 2xx body is not an invalidation", [row(refreshToken="rt-t")],
             Reply(body="token has been invalidated")),
    scenario("a bare 403 is transient on both sides", [row(refreshToken="rt-v")],
             Reply(status=403, body="<html><title>Just a moment...</title></html>")),
]
# Refusals codex-multi-auth only cools down, since it reads no OAuth code and none of its phrases is
# there, but the official Codex CLI treats as permanent: Codex Swap also marks them invalidated, with
# their code (docs/PYTHON-PORT.md). Each pairs the scenario with that code.
PERMANENT_HERE = [
    (scenario("invalid_grant", [row(refreshToken="rt-l", recordId="record:l")],
              Reply(status=400, body={"error": "invalid_grant", "error_description": "Refresh token has already been used"})),
     "invalid_grant"),
    (scenario("longer non-auth cooldown is kept", [row(refreshToken="rt-r", coolingDownUntil=NOW + 600_000,
                                                       cooldownReason="network-error")],
              Reply(status=400, body={"error": "invalid_grant"})), "invalid_grant"),
    (scenario("refresh_token_reused", [row(refreshToken="rt-u")], Reply(status=401, body=REUSED)), "refresh_token_reused"),
    (scenario("refresh_token_expired on a 400", [row(refreshToken="rt-x")],
              Reply(status=400, body={"error": {"code": "refresh_token_expired", "message": "expired"}})),
     "refresh_token_expired"),
    (scenario("invalid_grant on a 403", [row(refreshToken="rt-y")], Reply(status=403, body={"error": "invalid_grant"})),
     "invalid_grant"),
]
# And the other way: a 429 or 5xx is transient here, as in the official CLI, even when its body holds
# one of upstream's phrases, which upstream then reads as an invalidation.
TRANSIENT_HERE = [
    scenario("a 5xx with a phrase", [row(refreshToken="rt-w")], Reply(status=500, body="token has been invalidated")),
    scenario("a 429 with a phrase", [row(refreshToken="rt-z")],
             Reply(status=429, body={"error": {"message": "Your authentication token has been invalidated."}})),
]


def with_record_ids(text: str) -> dict:
    """Upstream's save serializes its whole in-memory pool, which stamps the derived recordId on
    every legacy row; Python leaves rows it does not rotate alone. Filling the derived id in on
    both sides hides only that: a rotated row's id must have been stored before its token changed."""
    pool = json.loads(text)
    for account in pool["accounts"]:
        account.setdefault("recordId", resolve_record_id(account))
    return pool


def python_ensure(sc: dict, endpoint: FakeTokenEndpoint) -> dict:
    path = paths.pool_path()
    clear_pool_files(path)
    Path(path).write_text(pool_text(*sc["accounts"]))
    account = store.read_pool(path)["accounts"][sc["index"]]
    try:
        fresh = refresh.ensure_fresh(account, auth_base=endpoint.base, now_ms=NOW)
        outcome = {"ok": True, "accessToken": fresh["accessToken"]}
    except refresh.RefreshError as error:
        outcome = {"ok": False, "invalidated": error.invalidated}
    return {**outcome, "text": Path(path).read_text()}


def both_sides(scenarios: list[dict], endpoint: FakeTokenEndpoint, temp_home: Path) -> list[tuple[dict, dict, dict]]:
    """Each scenario through upstream's ensureFreshAccessToken, then Codex Swap's ensure_fresh, each
    spending the refresh token once: (scenario, upstream's outcome, Codex Swap's)."""
    for sc in scenarios:
        if sc["reply"] is not None:
            endpoint.replies[sc["accounts"][sc["index"]]["refreshToken"]] = sc["reply"]
    env = oracle.safe_env(temp_home, CODEX_AUTH_REFRESH_LEASE_DIR=str(temp_home / "upstream-leases"))
    upstream = oracle.call("refresh_ensure_many", temp_home, env=env, fakeBase=endpoint.base, scenarios=[
        {"poolText": pool_text(*sc["accounts"]), "index": sc["index"], "now": NOW} for sc in scenarios])["results"]
    outcomes = []
    for sc, expected in zip(scenarios, upstream):
        token = sc["accounts"][sc["index"]]["refreshToken"]
        before = endpoint.count(token)
        python = python_ensure(sc, endpoint)
        assert "error" not in expected, (sc["name"], expected)
        assert endpoint.count(token) - before == before == (0 if sc["reply"] is None else 1), sc["name"]
        outcomes.append((sc, expected, python))
    return outcomes


def test_persisted_rotations_and_failures_match_upstream(endpoint: FakeTokenEndpoint, temp_home: Path) -> None:
    for sc, expected, python in both_sides(SCENARIOS, endpoint, temp_home):
        assert python["ok"] is expected["ok"], sc["name"]
        if expected["ok"]:
            assert python["accessToken"] == expected["accessToken"], sc["name"]
        else:
            assert python["invalidated"] is bool(expected["invalidated"]), sc["name"]
        assert with_record_ids(python["text"]) == with_record_ids(expected["text"]), sc["name"]
        if sc["reply"] is None:
            assert python["text"] == expected["text"] == pool_text(*sc["accounts"]), sc["name"]


def failed_row(sc: dict, permanent: bool, code: str | None = None) -> dict:
    """The scenario's row after a refused refresh: cooled down (extend only) and, when `permanent`,
    marked invalidated under codex-multi-auth's field names."""
    account = dict(sc["accounts"][sc["index"]])
    account.setdefault("recordId", resolve_record_id(account))
    until = NOW + (300_000 if permanent else 30_000)
    if until > account.get("coolingDownUntil", 0):
        account.update(coolingDownUntil=until, cooldownReason="auth-failure")
    if permanent:
        account.update(authInvalidatedAt=NOW, authInvalidationErrorCode=code or "token_invalidated")
    return account


def split(text: str, index: int) -> tuple[dict, dict]:
    """A saved pool without the row at `index`, and that row."""
    pool = with_record_ids(text)
    return pool, pool["accounts"].pop(index)


def test_refusals_the_codex_cli_calls_permanent_are_marked_where_upstream_only_cools_down(
        endpoint: FakeTokenEndpoint, temp_home: Path) -> None:
    for (sc, expected, python), (_, code) in zip(both_sides([sc for sc, _ in PERMANENT_HERE], endpoint, temp_home),
                                                 PERMANENT_HERE):
        (theirs, their_row), (ours, our_row) = split(expected["text"], sc["index"]), split(python["text"], sc["index"])
        assert ours == theirs, sc["name"]
        assert (expected["ok"], bool(expected["invalidated"])) == (False, False), sc["name"]
        assert their_row == failed_row(sc, permanent=False), sc["name"]
        assert (python["ok"], python["invalidated"]) == (False, True), sc["name"]
        assert our_row == failed_row(sc, permanent=True, code=code), sc["name"]


def test_a_429_or_5xx_stays_transient_here_where_upstream_reads_its_phrase_as_an_invalidation(
        endpoint: FakeTokenEndpoint, temp_home: Path) -> None:
    for sc, expected, python in both_sides(TRANSIENT_HERE, endpoint, temp_home):
        (theirs, their_row), (ours, our_row) = split(expected["text"], sc["index"]), split(python["text"], sc["index"])
        assert ours == theirs, sc["name"]
        assert (expected["ok"], bool(expected["invalidated"])) == (False, True), sc["name"]
        assert their_row == failed_row(sc, permanent=True), sc["name"]
        assert (python["ok"], python["invalidated"]) == (False, False), sc["name"]
        assert our_row == failed_row(sc, permanent=False), sc["name"]


def test_upstream_skips_a_row_marked_refresh_token_reused_as_it_skips_token_invalidated(
        endpoint: FakeTokenEndpoint, temp_home: Path) -> None:
    """The row Codex Swap's refresh marks with the official CLI's code loads in codex-multi-auth with
    its mark, and upstream's selection gate skips it as invalidated, exactly as it skips a row marked
    with upstream's own token_invalidated."""
    endpoint.replies["rt-reused"] = Reply(status=401, body=REUSED)
    endpoint.replies["rt-revoked"] = Reply(status=401, body={"error": {
        "message": "Your authentication token has been invalidated.", "code": "token_invalidated"}})
    reused = row(refreshToken="rt-reused", recordId="record:reused")
    revoked = row(refreshToken="rt-revoked", recordId="record:revoked", accountId="acct-2", email="two@example.test")
    healthy = row(refreshToken="rt-ok", recordId="record:ok", accountId="acct-3", email="three@example.test",
                  expiresAt=FAR)
    store.transaction(lambda _: {"version": 3, "accounts": [reused, revoked, healthy], "activeIndex": 0},
                      paths.pool_path())
    for account in (reused, revoked):
        with pytest.raises(refresh.RefreshError) as caught:
            refresh.ensure_fresh(account, auth_base=endpoint.base, now_ms=NOW)
        assert caught.value.invalidated
    loaded = oracle.call("load", temp_home)["result"]["accounts"]
    assert [(a.get("authInvalidatedAt"), a.get("authInvalidationErrorCode")) for a in loaded] == [
        (NOW, "refresh_token_reused"), (NOW, "token_invalidated"), (None, None)]
    reasons = oracle.call("proxy_rate_limits", temp_home, cases=[
        {"account": account, "model": "gpt-6.2-sol", "retryAfterMs": None, "workspaceId": None, "now": NOW}
        for account in loaded])["results"]
    assert [r["reason"] for r in reasons] == [policy.AUTH_INVALIDATION_MARKER, policy.AUTH_INVALIDATION_MARKER, None]


# --- Native login sync vs syncNativeLogin ---------------------------------------------------

def auth_json(access: Any, refresh_token: Any = "rt-native", id_token: str | None = None) -> str:
    tokens: dict[str, Any] = {"access_token": access, "refresh_token": refresh_token}
    if id_token is not None:
        tokens["id_token"] = id_token
    return json.dumps({"auth_mode": "chatgpt", "tokens": tokens})


def native_scenario(name: str, accounts: list[dict], auth: str | None, pending: str | None = None) -> dict:
    return {"name": name, "accounts": accounts, "auth": auth, "pending": pending}


NATIVE = [
    native_scenario("newer login is adopted",
                    [row(accessToken=native_access(100), coolingDownUntil=FAR, cooldownReason="auth-failure",
                         authInvalidatedAt=7, authInvalidationErrorCode="token_invalidated"),
                     row(refreshToken="rt-b", accountId="acct-b", email="b@x.test")],
                    auth_json(native_access(200))),
    native_scenario("rate-limit cooldown is kept", [row(accessToken=native_access(100), coolingDownUntil=FAR,
                                                        cooldownReason="rate-limit")], auth_json(native_access(200))),
    native_scenario("same access token", [row(accessToken=native_access(200))], auth_json(native_access(200))),
    native_scenario("older login", [row(accessToken=native_access(300))], auth_json(native_access(200))),
    native_scenario("disabled row", [row(accessToken=native_access(100), enabled=False)], auth_json(native_access(200))),
    native_scenario("row token without iat", [row(accessToken=access_token())], auth_json(native_access(200))),
    native_scenario("expired native token", [row(accessToken=native_access(100))],
                    auth_json(native_access(200, exp=1_000_000))),
    native_scenario("id token names someone else", [row(accessToken=native_access(100))],
                    auth_json(native_access(200), id_token=jwt({"email": "other@example.test"}))),
    native_scenario("id token agrees (any case)", [row(accessToken=native_access(100), email="One@Example.test")],
                    auth_json(native_access(200, email="ONE@example.test"),
                              id_token=jwt({"email": "one@EXAMPLE.test"}))),
    native_scenario("no workspace in the token", [row(accessToken=native_access(100))],
                    auth_json(native_access(200, account_id=""))),
    native_scenario("different workspace", [row(accessToken=native_access(100))],
                    auth_json(native_access(200, account_id="acct-2"))),
    native_scenario("empty refresh token", [row(accessToken=native_access(100))], auth_json(native_access(200), "")),
    native_scenario("not JSON", [row(accessToken=native_access(100))], "{"),
    native_scenario("no tokens", [row(accessToken=native_access(100))], json.dumps({"OPENAI_API_KEY": "sk"})),
    native_scenario("no auth.json", [row(accessToken=native_access(100))], None),
    native_scenario("fractional exp", [row(accessToken=native_access(100))],
                    auth_json(access_token(iat=200, exp=4_102_444_800.5))),
    native_scenario("a journaled rotation is newer than auth.json", [row(accessToken=native_access(100))],
                    auth_json(native_access(200)),
                    journal({"prior": sha("rt-1"), "refreshToken": "rt-j", "accessToken": native_access(300),
                             "expiresAt": FAR, "at": 1})),
    native_scenario("auth.json is newer than the journaled rotation", [row(accessToken=native_access(100))],
                    auth_json(native_access(400)),
                    journal({"prior": sha("rt-1"), "refreshToken": "rt-j", "accessToken": native_access(300),
                             "expiresAt": FAR, "at": 1})),
]


def test_native_login_sync_matches_upstream(temp_home: Path) -> None:
    upstream = oracle.call("native_sync_many", temp_home, scenarios=[
        {"poolText": pool_text(*sc["accounts"]), "authText": sc["auth"], "pendingText": sc["pending"]} for sc in NATIVE])["results"]
    path = paths.pool_path()
    auth_path = Path(paths.codex_home()) / "auth.json"
    adopted = []
    for sc, expected in zip(NATIVE, upstream):
        clear_pool_files(path)
        Path(path).write_text(pool_text(*sc["accounts"]))
        if sc["pending"]:
            Path(store.pending_auth_path(path)).write_text(sc["pending"])
        auth_path.unlink(missing_ok=True)
        if sc["auth"] is not None:
            auth_path.write_text(sc["auth"])
        refresh._reset_for_tests()
        assert "error" not in expected, (sc["name"], expected)
        assert refresh.sync_native_login() is expected["adopted"], sc["name"]
        assert json.loads(Path(path).read_text()) == json.loads(expected["text"]), sc["name"]
        if expected["adopted"]:
            adopted.append(sc["name"])
    assert adopted == ["newer login is adopted", "rate-limit cooldown is kept", "id token agrees (any case)",
                       "fractional exp", "auth.json is newer than the journaled rotation"]
