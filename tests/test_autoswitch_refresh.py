"""The live auto-switch engine refreshes an expired candidate before reading its usage, as Claude
Swap's collection does (autoswitch.py `_refresh_expired`, autoswitch_pool.py `refresh_expired`).

Real `ensure_fresh` and the shared refresh lease against a local fake token endpoint, real pool
writes, a fake usage endpoint and a fake clock. Watching (`list`, `status`, the dashboard) never
refreshes."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from collections.abc import Callable
from typing import Any

import pytest

from autoswitch_fixtures import (CLAIM, FAR_MS, Harness, Reading, account, jwt, keyof, pinned_name, pool, pool_bytes,
                                 seed, state, stop_all_engines, write_pool)
from codex_swap import data_paths, switcher, usage_store
from codex_swap.pool import paths
from codex_swap.auth import refresh
from codex_swap.autoswitch import QuarantineEvent, TickOutcome
from codex_swap.cli import main
from codex_swap.fsutil import atomic_write_json
from codex_swap.local import LocalBackend
from codex_swap.settings import AutoSwitchSettings
from codex_swap.usage import FetchOutcome
from test_refresh import FakeTokenEndpoint, Reply, lease_dir, sha, token_body

EXPIRED = 1  # an access token that expired long ago
INVALIDATED = Reply(status=401, body={"error": {"message": "Your refresh token has been invalidated", "code": "x"}})


@pytest.fixture(autouse=True)
def fresh_refresh_state() -> Any:
    refresh._reset_for_tests()
    yield
    refresh._reset_for_tests()


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> Any:
    yield
    stop_all_engines()


@pytest.fixture
def endpoint() -> Any:
    fake = FakeTokenEndpoint()
    yield fake
    fake.close()


def new_token(name: str) -> str:
    """A rotated access token for a fixture account: same user and workspace, so the usage store
    can read it and the account keeps its identity."""
    return jwt({CLAIM: {"chatgpt_user_id": f"user-{name}", "chatgpt_account_id": f"ws-{name}",
                        "email": f"{name}@example.test"}, "rotated": True})


def rotates(endpoint: FakeTokenEndpoint, name: str) -> None:
    endpoint.replies[f"refresh-{name}"] = Reply(body=token_body(new_token(name), f"refresh-{name}-2"))


class Engine(Harness):
    """A Harness whose freshen is the real ensure_fresh against the fake token endpoint, counting
    the accounts it was asked for."""

    def __init__(self, endpoint: FakeTokenEndpoint, **options: Any) -> None:
        self.asked: list[str] = []

        def freshen(row: dict, **kw: Any) -> dict:
            self.asked.append(row["accountId"].removeprefix("ws-"))
            return refresh.ensure_fresh(row, auth_base=endpoint.base, **kw)

        super().__init__(freshen=freshen, **options)


def sentinel(h: Harness, name: str) -> str | None:
    return h.source.usage_entries_by_account(set())[keyof(name)].sentinel


def stored(name: str) -> dict:
    return json.loads(data_paths.usage_cache_path().read_text())["accounts"].get(keyof(name), {})


# The live switch


def test_a_live_tick_refreshes_an_expired_candidate_reads_it_and_switches_to_it(endpoint: FakeTokenEndpoint) -> None:
    rotates(endpoint, "b")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (92, 10), "c": (40, 10)})  # b: unread since its token expired
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    assert [r["form"]["refresh_token"] for r in endpoint.requests] == ["refresh-b"], "refreshed once"
    assert h.tokens == [("b", new_token("b"))], "its usage was read with the refreshed token"
    saved = pool()["accounts"][1]
    assert (saved["refreshToken"], saved["accessToken"]) == ("refresh-b-2", new_token("b"))
    assert saved["expiresAt"] == h.clock() * 1000 + 3_600_000
    assert "account-quarantined" not in h.kinds()


def test_escalation_refreshes_every_expired_candidate_it_reads(endpoint: FakeTokenEndpoint) -> None:
    """Phase A's one poll takes b; the active account near its line makes the tick read every
    candidate, and c, refreshed there, is the better target."""
    rotates(endpoint, "b")
    rotates(endpoint, "c")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c", expiresAt=EXPIRED)])
    h = Engine(endpoint, replies={"b": Reading(60, 10), "c": Reading(10, 10)})
    seed(h.clock, {"a": (92, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"
    assert [r["form"]["refresh_token"] for r in endpoint.requests] == ["refresh-b", "refresh-c"]
    assert h.tokens == [("b", new_token("b")), ("c", new_token("c"))]


def test_a_ticks_refreshes_stop_starting_once_their_time_budget_is_spent(endpoint: FakeTokenEndpoint,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """Refreshes run one at a time; past REFRESH_BUDGET_S no new one starts, so a stalled token
    endpoint cannot stretch a tick past a live loop's heartbeat gap. The rest wait for a later tick."""
    from types import SimpleNamespace

    from codex_swap import autoswitch_pool
    elapsed = [0.0]
    monkeypatch.setattr(autoswitch_pool, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    rotates(endpoint, "b")
    rotates(endpoint, "c")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c", expiresAt=EXPIRED)])
    h = Engine(endpoint, replies={"b": Reading(10, 10), "c": Reading(5, 5)})
    asked = h.asked

    def slow_refresh(*args: Any, **kw: Any) -> None:
        elapsed[0] += autoswitch_pool.REFRESH_BUDGET_S  # this refresh used the whole budget

    original = h.source._freshen
    h.source._freshen = lambda row, **kw: (slow_refresh(), original(row, **kw))[1]
    seed(h.clock, {"a": (92, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    assert [r["form"]["refresh_token"] for r in endpoint.requests] == ["refresh-b"]
    assert "c" not in asked and sentinel(h, "c") == "token-expired"


def test_the_held_account_pick_refreshes_an_expired_held_account(endpoint: FakeTokenEndpoint) -> None:
    """With no candidate due, the spare poll goes to an account held out of routing; expired, it is
    refreshed first. Its router cooldown is not the refresh's to clear."""
    rotates(endpoint, "c")
    write_pool([account("a"), account("b"),
                account("c", expiresAt=EXPIRED, coolingDownUntil=FAR_MS, cooldownReason="network-error")])
    h = Engine(endpoint, replies={"c": Reading(10, 10)})
    seed(h.clock, {"a": (50, 10), "b": (40, 10)})
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["below-threshold"]
    assert endpoint.count("refresh-c") == 1 and h.tokens == [("c", new_token("c"))]
    saved = pool()["accounts"][2]
    assert saved["refreshToken"] == "refresh-c-2" and saved["coolingDownUntil"] == FAR_MS


def test_a_dry_run_never_refreshes_an_expired_candidate(endpoint: FakeTokenEndpoint) -> None:
    rotates(endpoint, "b")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, dry_run=True, replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (92, 10), "c": (40, 10)})
    before = pool_bytes()
    assert h.tick() is TickOutcome.SWITCHED
    assert h.switches()[0].dry_run and h.switches()[0].to_ref == {"number": 3, "email": "c@example.test"}
    assert endpoint.count() == 0 and h.asked == [] and h.fetched == []
    assert pool_bytes() == before and not data_paths.autoswitch_state_path().exists()
    assert sentinel(h, "b") == "token-expired"


def test_a_once_run_under_a_live_loop_never_refreshes(endpoint: FakeTokenEndpoint) -> None:
    rotates(endpoint, "b")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, alive=lambda pid: True, replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (92, 10), "c": (40, 10)})
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "owner": {
        "id": "another-engine", "pid": 4242, "startedAt": h.clock(), "heartbeatAt": h.clock(),
        "heartbeatMaxGapS": 1200.0, "account": None, "pending": None, "before": None}})
    before = pool_bytes()
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["another-engine-live"]
    assert endpoint.count() == 0 and h.asked == [] and pool_bytes() == before
    assert sentinel(h, "b") == "token-expired"


def test_the_live_loop_that_owns_the_pins_refreshes(endpoint: FakeTokenEndpoint) -> None:
    rotates(endpoint, "b")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (50, 10), "c": (40, 10)})
    h.engine.claim()
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["below-threshold"]
    assert endpoint.count("refresh-b") == 1 and sentinel(h, "b") is None


# Failed refreshes


def test_a_dead_refresh_token_is_quarantined_and_the_next_candidate_is_used(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["refresh-b"] = INVALIDATED
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint)
    seed(h.clock, {"a": (92, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"
    quarantined = h.last("account-quarantined")
    assert isinstance(quarantined, QuarantineEvent)
    assert (quarantined.number, quarantined.email, quarantined.reason) == ("2", "b@example.test", "invalid_grant")
    assert keyof("b") in state()["quarantine"]
    assert pool()["accounts"][1].get("authInvalidatedAt"), "the shared protocol marks an invalidated login"
    assert endpoint.count() == 1 and h.asked == ["b", "c"], "b once (never again in escalation), then the target"
    assert stored("b")["lastError"] == "invalid_grant"


def test_a_lease_an_interrupted_refresh_left_behind_is_quarantined_and_the_next_candidate_is_used(
        endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    """b's refresh lease belongs to a process that died mid-refresh: the lock is never released (nor
    stolen), so b needs sign-in. Treated as a dead refresh token, minus the pool mark: the lease is
    local, so nothing is written for it."""
    monkeypatch.setenv("CODEX_AUTH_REFRESH_LEASE_WAIT_MS", "200")
    lease_dir().mkdir(parents=True)
    lock = lease_dir() / f"{sha('refresh-b')}.lock"
    lock.write_text(json.dumps({"tokenHash": sha("refresh-b"), "pid": 999_999_999, "acquiredAt": 1, "expiresAt": 2,
                                "nonce": "interrupted"}) + "\n")
    held = lock.read_bytes()
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint)
    seed(h.clock, {"a": (92, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"
    quarantined = h.last("account-quarantined")
    assert isinstance(quarantined, QuarantineEvent)
    assert (quarantined.number, quarantined.email, quarantined.reason) == ("2", "b@example.test", "lease-orphaned")
    assert quarantined.human() == ("Account-2 (b@example.test) quarantined: lease-orphaned. "
                                   "Sign in again with 'coswap add 2' to recover.")
    assert keyof("b") in state()["quarantine"]
    assert "authInvalidatedAt" not in pool()["accounts"][1], "nothing written to the shared pool for a local lease"
    assert lock.read_bytes() == held, "the lock is never stolen"
    assert endpoint.count("refresh-b") == 0 and h.asked == ["b", "c"]
    assert stored("b")["lastError"] == "lease-orphaned"
    assert switcher.ERROR_NOTES["lease-orphaned"] == "a refresh was interrupted — sign in again with 'coswap add'"


def test_a_login_that_is_also_codexs_own_is_quarantined_until_its_credential_changes(
        endpoint: FakeTokenEndpoint, caplog: pytest.LogCaptureFixture) -> None:
    """b's refresh token is also Codex's own login (codex-multi-auth can copy that login into the pool),
    which only Codex refreshes. The engine says so (its own note, not "refresh-failed" or "network?"),
    quarantines b like a dead token, and releases it once the credential changes: a new sign-in."""
    caplog.set_level(logging.INFO, logger="codex-swap")
    auth = Path(paths.codex_home()) / "auth.json"
    auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "codex-own-access",
                                                                   "refresh_token": "refresh-b"}}))
    held = auth.read_bytes()
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (92, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"
    quarantined = h.last("account-quarantined")
    assert isinstance(quarantined, QuarantineEvent)
    assert (quarantined.number, quarantined.email, quarantined.reason) == ("2", "b@example.test", "codex-login")
    assert endpoint.count() == 0 and auth.read_bytes() == held, "never refreshed, auth.json only read"
    assert "error" not in h.kinds(), "no 'could not freshen any candidate (network?)'"
    assert stored("b")["lastError"] == "codex-login"
    assert switcher.ERROR_NOTES["codex-login"] == ("this login is also Codex's own sign-in, which Codex refreshes "
                                                   "itself; sign it in again with 'coswap add' to give the pool its "
                                                   "own login")
    messages = [r.getMessage() for r in caplog.records if r.name == "codex-swap"]
    assert messages.count("Not refreshing account #2: its login is also Codex's own sign-in, which Codex refreshes") == 1
    assert not [m for m in messages if m.startswith("Could not refresh")]
    # A new sign-in gives b a login of its own: released, then refreshed and read on a later tick.
    rows = pool()["accounts"]
    rows[1]["refreshToken"] = "refresh-b-own"
    write_pool(rows, pinnedAccountIndex=2)
    endpoint.replies["refresh-b-own"] = Reply(body=token_body(new_token("b"), "refresh-b-own-2"))
    h.clock.advance(31)
    h.tick()
    released = h.last("account-unquarantined")
    assert released is not None and (released.number, released.reason) == ("2", "credentials-replaced")
    assert endpoint.count("refresh-b-own") == 1 and pool()["accounts"][1]["refreshToken"] == "refresh-b-own-2"


def test_an_account_quarantined_mid_tick_leaves_the_ticks_candidates(endpoint: FakeTokenEndpoint) -> None:
    """With b out, every candidate left is exhausted: the all-exhausted verdict, not an unreadable
    candidate's "no qualifying candidate"."""
    endpoint.replies["refresh-b"] = INVALIDATED
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint)
    seed(h.clock, {"a": (100, 10), "c": (100, 10)})
    assert h.tick() is TickOutcome.BLOCKED
    assert "account-quarantined" in h.kinds() and h.kinds()[-1] == "all-exhausted"


LEASE_HELD = "lease-busy"
TRANSIENT = "transient"


@pytest.mark.parametrize("failure", [LEASE_HELD, TRANSIENT])
def test_a_failed_refresh_skips_the_candidate_without_quarantine_and_a_later_tick_retries(
        endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
        failure: str) -> None:
    caplog.set_level(logging.INFO, logger="codex-swap")
    lock = lease_dir() / f"{sha('refresh-b')}.lock"
    if failure == LEASE_HELD:
        monkeypatch.setenv("CODEX_AUTH_REFRESH_LEASE_WAIT_MS", "200")
        lease_dir().mkdir(parents=True)
        # A live holder (this process's pid): an old lease whose owner is gone would be orphaned.
        lock.write_text(json.dumps({"tokenHash": sha("refresh-b"), "pid": os.getpid(), "acquiredAt": 1,
                                    "expiresAt": 2, "nonce": "held"}) + "\n")
    else:
        endpoint.replies["refresh-b"] = Reply(status=500, body={"error": "server_error"})
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (50, 10), "c": (40, 10)})
    before = pool_bytes()
    assert h.tick() is TickOutcome.NO_ACTION
    assert h.asked == ["b"] and endpoint.count() == (0 if failure == LEASE_HELD else 1)
    assert "account-quarantined" not in h.kinds() and "quarantine" not in state()
    assert sentinel(h, "b") == "token-expired" and h.fetched == []
    row = stored("b")
    assert row["lastError"] == ("lease-busy" if failure == LEASE_HELD else "refresh-failed")
    assert row["backoffUntil"] == h.clock() + 30.0
    if failure == LEASE_HELD:
        assert pool_bytes() == before, "a held lease writes nothing"
    [logged] = [r for r in caplog.records if r.getMessage().startswith("Could not refresh")]
    assert logged.getMessage() == (f"Could not refresh account #2 before reading its usage ({failure}); "
                                   "retrying after its backoff")
    assert logged.levelno == (logging.INFO if failure == LEASE_HELD else logging.WARNING)
    assert "refresh-b" not in caplog.text and "b@example.test" not in caplog.text, "the slot only"
    # The next tick, still inside the backoff: no new attempt.
    assert h.tick() is TickOutcome.NO_ACTION and h.asked == ["b"]
    # Later, the lease is free (or the endpoint answers): the retry refreshes and reads it. The
    # transient failure also cooled b down in the pool for 30 s, as the shared protocol does.
    lock.unlink(missing_ok=True)
    rotates(endpoint, "b")
    h.clock.advance(31)
    assert h.tick() is TickOutcome.NO_ACTION
    assert h.asked == ["b", "b"] and endpoint.count("refresh-b") == (1 if failure == LEASE_HELD else 2)
    assert sentinel(h, "b") is None and h.tokens == [("b", new_token("b"))]
    assert pool()["accounts"][1]["refreshToken"] == "refresh-b-2"


def test_a_refresh_that_leaves_nothing_readable_counts_as_a_failed_attempt() -> None:
    """A freshen that returns without a usable token (here the Harness's fake, which returns the
    row unchanged) is a failed attempt: recorded with its backoff, never read, never retried at once."""
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Harness(replies={"b": Reading(10, 10)})
    seed(h.clock, {"a": (50, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.NO_ACTION and h.freshened == ["b"] and h.fetched == []
    assert stored("b")["lastError"] == "refresh-failed" and stored("b")["backoffUntil"] == h.clock() + 30.0
    assert h.tick() is TickOutcome.NO_ACTION and h.freshened == ["b"]


# The active account


def test_an_expired_active_account_keeps_the_idle_hold_and_is_never_refreshed(endpoint: FakeTokenEndpoint) -> None:
    rotates(endpoint, "a")
    write_pool([account("a", expiresAt=EXPIRED), account("b"), account("c")])
    h = Engine(endpoint)
    # The active account's reading is due, so it is in the tick's fetch set.
    seed(h.clock, {"a": Reading(95, 10, age=200, next_poll=-10), "b": (10, 10), "c": (20, 10)})
    before = pool_bytes()
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["active-idle"]
    assert h.last("no-switch").detail == "token expired while no router uses it; the router refreshes it on next use"
    assert endpoint.count() == 0 and h.asked == [] and pool_bytes() == before
    assert sentinel(h, "a") == "token-expired"


# The one poll per tick


def lease_busy(row: dict, **_: Any) -> dict:
    raise refresh.RefreshError("busy", reason="coordination_error")


@pytest.mark.parametrize("dry_run, freshen, live_sessions", [
    (True, None, []),
    (False, lease_busy, []),
    (False, None, [{"pid": 4242, "account": keyof("b")}]),
], ids=["dry-run", "failed-refresh", "live-session"])
def test_an_expired_candidate_that_is_not_refreshed_never_starves_the_others(
        dry_run: bool, freshen: Callable[..., Any] | None, live_sessions: list[dict]) -> None:
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c"), account("d")])
    h = Harness(dry_run=dry_run, freshen=freshen, live_sessions=live_sessions,
                replies={"c": Reading(20, 10), "d": Reading(30, 10)})
    seed(h.clock, {"a": (50, 10), "c": Reading(20, 10, age=200, next_poll=-10),
                   "d": Reading(30, 10, age=200, next_poll=-10)})
    for _ in range(3):
        assert h.tick() is TickOutcome.NO_ACTION
    assert sorted(h.fetched) == ["c", "d"], "each due candidate got its poll; b never took the slot again"
    assert sentinel(h, "b") == "token-expired"


# The consume-first re-decision


def test_the_consume_first_refetch_refreshes_an_expired_candidate_too(endpoint: FakeTokenEndpoint) -> None:
    """Phase A polls c (b was attempted more recently); the provisional pick c makes the two-phase
    commit refetch every candidate, and b, refreshed there, resets sooner."""
    rotates(endpoint, "b")
    write_pool([account("a"), account("b", expiresAt=EXPIRED), account("c")])
    h = Engine(endpoint, settings=AutoSwitchSettings(strategy="consume-first"),
               replies={"b": Reading(10, 10, weekly_reset=86400), "c": Reading(20, 30, weekly_reset=3 * 86400)})
    seed(h.clock, {"a": Reading(50, 30, weekly_reset=5 * 86400),
                   "c": Reading(20, 30, weekly_reset=3 * 86400, age=200, next_poll=-10)})
    cache = json.loads(data_paths.usage_cache_path().read_text())
    cache["accounts"][keyof("b")] = {"lastAttemptAt": h.clock() - 10, "fetchedAt": h.clock() - 4000}
    data_paths.usage_cache_path().write_text(json.dumps(cache))
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    assert h.switches()[0].trigger == "consume-first"
    assert endpoint.count("refresh-b") == 1 and h.fetched == ["c", "b"]


# Watching


def test_watching_never_refreshes_a_token(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """`list`, `status --json` and the dashboard's snapshot and usage pass on a pool whose tokens
    all expired: no refresh is attempted and no usage request is made."""
    posts: list[str] = []
    ensured: list[str] = []
    real_ensure = refresh.ensure_fresh
    monkeypatch.setattr(refresh, "_post_refresh", lambda token, base, timeout: posts.append(token) or (500, b""))
    monkeypatch.setattr(refresh, "ensure_fresh", lambda account, **kw: ensured.append(account["email"]) or
                        real_ensure(account, **kw))
    asked: list[str] = []

    def fetch(accounts: list[dict], cancel: object, **_: Any) -> dict[str, FetchOutcome]:
        asked.extend(row["email"] for row in accounts)
        return {}

    monkeypatch.setattr(usage_store, "fetch_outcomes", fetch)
    write_pool([account("a", expiresAt=EXPIRED), account("b", expiresAt=EXPIRED)])
    assert main(["list"], LocalBackend()) == 0
    assert main(["status", "--json"], LocalBackend()) == 0
    out = capsys.readouterr().out
    assert "token expired" in out and '"usageStatus": "token_expired"' in out
    backend = LocalBackend()
    assert len(backend.snapshot().accounts) == 2
    assert all(quota.unavailable for quota in backend.usage(threading.Event(), force=True).values())
    assert posts == [] and ensured == [] and asked == []
