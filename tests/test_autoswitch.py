"""The auto-switch engine's decisions (autoswitch.py), ported from Claude Swap's scenarios, over a
fixture pool and usage readings seeded into the usage store, with a fake clock. Usage requests
and token refreshes are fakes; the pool writes are real (the `autoswitch` op through the pool
transaction)."""
from __future__ import annotations

import functools
import json
import threading
from typing import Any

import pytest

from autoswitch_fixtures import (stop_all_engines, FAR_MS, Clock, Harness, Reading, account, keyof, name_at, pinned_name, pool,
                                 pool_bytes, seed, state, write_pool)
from codex_swap import autoswitch, data_paths
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.auth import refresh
from codex_swap.autoswitch import (AllExhaustedEvent, ErrorEvent, NoSwitchEvent, PollEvent, QuarantineEvent,
                                   RestoreEvent, SleepEvent, SwitchEvent, TickOutcome, UnquarantineEvent)
from codex_swap.proxy import policy
from codex_swap.settings import AutoSwitchSettings
from codex_swap.usage import FetchOutcome, classify_auth
from codex_swap.usage_store import UsageStore, credential_fingerprint
from test_refresh import FakeTokenEndpoint, Reply, access_token, token_body


@pytest.fixture(autouse=True)
def fresh_refresh_state() -> Any:
    refresh._reset_for_tests()
    yield
    refresh._reset_for_tests()


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> Any:
    yield
    stop_all_engines()


def forget_last_switch() -> None:
    """A new scenario in the same data root: no cooldown or no-return bar from the last one."""
    data_paths.autoswitch_state_path().unlink(missing_ok=True)


# Thresholds and the proactive switch


def test_below_the_line_nothing_happens_and_nothing_is_written() -> None:
    write_pool()
    h = Harness()
    seed(h.clock, {"a": (50, 20), "b": (10, 10), "c": (40, 40)})
    before = pool_bytes()
    assert h.tick() is TickOutcome.NO_ACTION
    assert h.reasons() == ["below-threshold"]
    assert h.last("no-switch").detail == "5h 50% < 90%"
    assert pool_bytes() == before and state() == {}
    poll = h.last("poll")
    assert isinstance(poll, PollEvent)
    assert poll.to_json() | {"ts": "T"} == {
        "schemaVersion": 1, "event": "poll", "ts": "T", "active": {"number": 1, "email": "a@example.test"},
        "headroomPct": {"1": 50.0, "2": 90.0, "3": 60.0}, "threshold": 90.0,
        "windowsPct": {"1": {"5h": 50.0, "7d": 20.0}, "2": {"5h": 10.0, "7d": 10.0}, "3": {"5h": 40.0, "7d": 40.0}}}
    assert poll.human() == ("Account-1 (a@example.test): 5h 50% used (switch at 90%) | others: "
                            "#2: 5h 10% · 7d 10%, #3: 5h 40% · 7d 40%")


def test_at_the_line_it_pins_the_account_with_the_most_headroom() -> None:
    write_pool()
    h = Harness()
    seed(h.clock, {"a": (92, 20), "b": (10, 10), "c": (40, 40)})
    assert h.tick() is TickOutcome.SWITCHED
    [switch] = h.switches()
    assert switch.to_json() | {"ts": "T"} == {
        "schemaVersion": 1, "event": "switch", "ts": "T", "trigger": "proactive",
        "from": {"number": 1, "email": "a@example.test"}, "to": {"number": 2, "email": "b@example.test"},
        "warnings": [], "dryRun": False}
    assert switch.human() == "Switched Account-1 -> Account-2 (b@example.test) (proactive)"
    saved = pool()
    assert (name_at(saved, saved["pinnedAccountIndex"]), saved["activeIndex"], set(saved["activeIndexByFamily"].values())) == \
        ("b", 1, {1})
    assert saved["affinityGeneration"] == 6 and saved["accounts"][1]["lastSwitchReason"] == "best"
    recorded = state()
    assert (recorded["lastSwitchTo"], recorded["lastSwitchFrom"], recorded["leftHeadroom"], recorded["leftTrigger"]) == \
        (keyof("b"), keyof("a"), 8.0, "proactive")
    assert recorded["lastSwitchAt"] == h.clock()
    assert "owner" not in recorded, "a single tick never owns its pin"
    assert h.freshened == ["b"]


def test_per_account_thresholds_decide_departure_and_landing() -> None:
    write_pool()
    AccountsMeta().set_field(keyof("a"), "threshold", 70.0)
    AccountsMeta().set_field(keyof("b"), "threshold", 60.0)
    h = Harness()
    seed(h.clock, {"a": (75, 10), "b": (65, 10), "c": (50, 10)})
    assert h.tick() is TickOutcome.SWITCHED
    poll = h.last("poll")
    assert isinstance(poll, PollEvent) and poll.threshold == 70.0, "the active account's own line"
    # b has more headroom, but it is over its own 60 line: not a landing.
    assert pinned_name() == "c"


def test_the_weekly_window_has_its_own_line_once_set() -> None:
    write_pool()
    h = Harness(settings=AutoSwitchSettings(weekly_threshold=97.0))
    seed(h.clock, {"a": (50, 95), "b": (10, 10)})
    assert h.tick() is TickOutcome.NO_ACTION
    assert h.last("no-switch").detail == "7d 95% < 97%"
    seed(h.clock, {"a": (50, 97), "b": (10, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    poll = h.events[0]
    assert isinstance(poll, PollEvent) and poll.to_json()["weeklyThreshold"] == 97.0
    assert poll.human().startswith("Account-1 (a@example.test): 7d 95% used (switch at 97%)")


def test_a_candidate_must_beat_the_active_by_the_hysteresis_margin() -> None:
    write_pool("ab")
    h = Harness()
    seed(h.clock, {"a": (92, 10), "b": (85, 10)})  # 15 points of headroom against 8: 7 < 10
    before = pool_bytes()
    assert h.tick() is TickOutcome.BLOCKED
    assert h.reasons() == ["no-qualifying-candidate"]
    assert pool_bytes() == before
    seed(h.clock, {"a": (92, 10), "b": (82, 10)})  # 18 against 8: exactly 10
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"


def test_cooldown_holds_a_proactive_switch_but_not_an_escape_at_the_limit() -> None:
    write_pool()
    h = Harness()
    seed(h.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    h.clock.advance(60)
    seed(h.clock, {"a": (10, 10), "b": (95, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons()[-1] == "cooldown"
    seed(h.clock, {"a": (10, 10), "b": (100, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED
    assert h.switches()[-1].trigger == "at-limit" and pinned_name() == "a"
    h.clock.advance(301)
    seed(h.clock, {"a": (95, 10), "b": (100, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"


def test_the_engine_never_undoes_its_own_move_until_the_account_it_left_recovers() -> None:
    """Two accounts burning around the line: the classic flap. After 1 -> 2 the active burns to 95
    while account 1 still holds the 8 points it left with: the all-above margin alone would move
    back (8 >= min(5 x 2, 5 + 3)), so the no-return bar holds. Once account 1's window rolls over it
    has recovered, and the move back is a real one."""
    write_pool("ab")
    h = Harness()
    a_resets = Reading(92, 10, five_reset=7200)
    seed(h.clock, {"a": a_resets, "b": (80, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    h.clock.advance(301)
    seed(h.clock, {"a": Reading(92, 10, five_reset=7200 - 301), "b": (95, 10)})
    assert h.tick() is TickOutcome.BLOCKED
    assert h.reasons()[-1] == "no-qualifying-candidate" and pinned_name() == "b"
    seed(h.clock, {"a": Reading(10, 10, five_reset=18000), "b": (95, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "a"


def test_all_exhausted_sleeps_until_the_earliest_reset_within_the_cap() -> None:
    write_pool()
    h = Harness()
    seed(h.clock, {"a": Reading(100, 20, five_reset=9000), "b": Reading(100, 20, five_reset=3600),
                   "c": Reading(100, 20, five_reset=7200)})
    assert h.tick() is TickOutcome.BLOCKED
    exhausted = h.last("all-exhausted")
    assert isinstance(exhausted, AllExhaustedEvent)
    assert exhausted.earliest_reset_at == autoswitch.datetime.fromtimestamp(
        h.clock() + 3600, tz=autoswitch.timezone.utc).isoformat().replace("+00:00", "Z")
    assert exhausted.human() == f"all accounts exhausted; earliest reset {exhausted.earliest_reset_at}"
    assert h.engine._next_delay(TickOutcome.BLOCKED) == autoswitch.MAX_SLEEP_S


def test_unreadable_active_usage_fails_over_after_unhealthy_ticks_even_across_processes() -> None:
    """``auto --once`` from cron is a fresh engine per tick: the counter persists in the state."""
    write_pool()
    clock = Clock()
    seed(clock, {"b": (10, 10), "c": (40, 10)})
    outcomes = []
    for _ in range(3):
        h = Harness(clock=clock)
        outcomes.append((h.tick(), h.reasons()[-1:] or [h.switches()[-1].trigger]))
        poll = h.events[0]
        assert isinstance(poll, PollEvent) and poll.fetch_errors == {"1": "http-500"}
        assert poll.human().startswith("Account-1 (a@example.test): usage unknown (http-500)")
    assert outcomes == [(TickOutcome.NO_ACTION, ["active-usage-unknown"]),
                        (TickOutcome.NO_ACTION, ["active-usage-unknown"]),
                        (TickOutcome.SWITCHED, ["failover"])]
    assert pinned_name() == "b"


def test_engine_requests_a_due_plan_inside_the_serve_ttl() -> None:
    """Urgent cadence: the active account's plan comes due a minute after its reading, inside the
    180 s serve TTL. The engine's explicit fetch set lets that plan win (Claude Swap's collector);
    the on-demand mode every other surface uses would keep serving the stored reading."""
    write_pool("ab")
    h = Harness()
    seed(h.clock, {"a": Reading(80, 10, age=70, next_poll=-10), "b": (10, 10)})
    h.tick()
    assert h.fetched == ["a"]


def test_an_expired_token_on_the_active_account_is_an_idle_hold() -> None:
    write_pool([account("a", expiresAt=1), account("b")])
    h = Harness()
    seed(h.clock, {"a": (95, 10), "b": (10, 10)})
    assert h.tick() is TickOutcome.NO_ACTION
    assert h.reasons() == ["active-idle"]
    assert h.engine._next_delay(TickOutcome.NO_ACTION) == autoswitch.NO_RESET_FALLBACK_S


# The 401 the usage endpoint sent for a revoked login on Dec 5, through the real classifier.
REVOKED_401 = json.dumps({"error": {"message": "Encountered invalidated oauth token for user, failing request",
                                    "type": None, "code": "token_revoked", "param": None}, "status": 401}).encode()


def revoked() -> FetchOutcome:
    kind, code = classify_auth(401, REVOKED_401)
    return FetchOutcome(error=kind, code=code)


def test_the_engine_never_switches_to_a_login_the_usage_endpoint_revoked() -> None:
    """Dec 5: the active account is over its line; the candidates' last good readings say 0% used, but
    every check of them since answers 401 token_revoked. Those old readings never decide a switch, the
    candidates are not asked again, and one comes back once it is signed in again."""
    write_pool()
    h = Harness()
    old = Reading(0, 0, age=50 * 60, next_poll=-600)
    seed(h.clock, {"a": (95, 40), "b": old, "c": old})
    h.replies.update(a=Reading(95, 40), b=revoked(), c=revoked())
    before = pool_bytes()
    assert h.tick() is TickOutcome.BLOCKED
    assert sorted(h.fetched) == ["b", "c"] and h.reasons() == ["no-comparison"]
    poll = h.last("poll")
    assert isinstance(poll, PollEvent) and poll.fetch_errors == {"2": "auth-revoked", "3": "auth-revoked"}
    assert poll.human().endswith("| others: #2: ? (auth-revoked), #3: ? (auth-revoked)")
    h.replies["a"] = Reading(100, 60)  # At its limit from its next read on.
    for _ in range(10):
        h.clock.advance(60)
        h.tick()
    h.clock.advance(86400)
    h.tick()
    assert h.switches() == [] and pool_bytes() == before
    assert (h.fetched.count("b"), h.fetched.count("c")) == (1, 1)
    assert h.reasons()[-1] == "no-comparison"
    # b is signed in again: a new credential, read at once, and a target from then on.
    write_pool([account("a"), account("b", refreshToken="refresh-b-again"), account("c")])
    h.replies["b"] = Reading(10, 10)
    assert h.tick() is TickOutcome.SWITCHED
    assert pinned_name() == "b" and h.switches()[-1].trigger == "at-limit"
    assert (h.fetched.count("b"), h.fetched.count("c")) == (2, 1)


def test_an_active_login_the_usage_endpoint_revoked_fails_over() -> None:
    """The active account's own check answers 401 token_revoked: its recent reading no longer counts,
    and the engine fails over after the unhealthy ticks, as for any unreadable active account."""
    write_pool()
    h = Harness()
    seed(h.clock, {"a": Reading(20, 10, age=200, next_poll=-1), "b": (10, 10), "c": (40, 10)})
    h.replies["a"] = revoked()
    outcomes = [h.tick() for _ in range(3)]
    assert outcomes == [TickOutcome.NO_ACTION, TickOutcome.NO_ACTION, TickOutcome.SWITCHED]
    assert h.reasons() == ["active-usage-unknown"] * 2 and h.switches()[-1].trigger == "failover"
    assert pinned_name() == "b" and h.fetched.count("a") == 1


def test_a_refusal_of_the_active_login_beats_its_expired_token() -> None:
    """An expired token on the active account is an idle-hold (a router refreshes it when it uses it),
    but not once the usage endpoint refused that very credential: it counts toward failover."""
    expired = account("a", expiresAt=1)
    write_pool([expired, account("b")])
    h = Harness()
    seed(h.clock, {"a": Reading(95, 10, age=600), "b": (10, 10)})
    store = UsageStore(clock=h.clock)
    claims = store.reserve([keyof("a")], respect_plans=False)  # Refused before the token expired.
    assert store.record({keyof("a"): revoked()}, claims,
                        fingerprints={keyof("a"): credential_fingerprint(expired)}) == {keyof("a")}
    outcomes = [h.tick() for _ in range(3)]
    assert outcomes == [TickOutcome.NO_ACTION, TickOutcome.NO_ACTION, TickOutcome.SWITCHED]
    assert "active-idle" not in h.reasons() and pinned_name() == "b"


def test_no_saved_accounts_and_no_candidates() -> None:
    h = Harness()
    assert h.tick() is TickOutcome.NO_ACTION
    assert h.reasons() == ["no-active-account"]
    assert h.events[0].human() == "poll: no active account"
    write_pool("a")
    seed(h.clock, {"a": (95, 10)})
    assert h.tick() is TickOutcome.BLOCKED and h.reasons()[-1] == "no-candidates"
    assert h.engine._next_delay(TickOutcome.BLOCKED) == autoswitch.NO_RESET_FALLBACK_S


# Strategies


def test_weekly_first_lands_on_the_soonest_weekly_reset() -> None:
    readings = {"a": (92, 10), "b": Reading(10, 30, weekly_reset=5 * 86400), "c": Reading(20, 40, weekly_reset=86400)}
    write_pool()
    h = Harness()
    seed(h.clock, readings)
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b", "best: most headroom"
    forget_last_switch()
    write_pool()
    h = Harness(settings=AutoSwitchSettings(strategy="weekly-first"))
    seed(h.clock, readings)
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"


def test_consume_first_moves_below_the_line_to_a_sooner_weekly_reset_with_room() -> None:
    write_pool()
    h = Harness(settings=AutoSwitchSettings(strategy="consume-first"))
    seed(h.clock, {"a": Reading(50, 30, weekly_reset=5 * 86400), "b": Reading(20, 30, weekly_reset=86400),
                   "c": Reading(10, 10, weekly_reset=6 * 86400)})
    assert h.tick() is TickOutcome.SWITCHED
    assert h.switches()[0].trigger == "consume-first" and pinned_name() == "b"
    forget_last_switch()
    write_pool()
    h = Harness(settings=AutoSwitchSettings(strategy="consume-first"))
    seed(h.clock, {"a": Reading(50, 30, weekly_reset=86400), "b": Reading(20, 30, weekly_reset=5 * 86400)})
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["already-consuming-soonest"]
    seed(h.clock, {"a": (50, None), "b": Reading(20, 30, weekly_reset=86400)})
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons()[-1] == "reset-unknown"


def test_priority_consume_first_uses_the_highest_ready_tier() -> None:
    write_pool()
    AccountsMeta().set_field(keyof("b"), "priority", 1)
    AccountsMeta().set_field(keyof("c"), "priority", 5)
    h = Harness(settings=AutoSwitchSettings(strategy="priority-consume-first"))
    seed(h.clock, {"a": (50, 10), "b": (10, 10), "c": (30, 30)})
    assert h.tick() is TickOutcome.SWITCHED
    assert h.switches()[0].trigger == "priority" and pinned_name() == "c"
    h.clock.advance(301)
    seed(h.clock, {"a": (50, 10), "b": (10, 10), "c": (30, 30)})
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons()[-1] == "already-consuming-priority"
    seed(h.clock, {"a": (95, 10), "b": (95, 10), "c": (95, 30)})
    assert h.tick() is TickOutcome.BLOCKED and h.reasons()[-1] == "no-qualifying-candidate"


# Dry-run


def test_dry_run_decides_the_same_and_writes_nothing() -> None:
    write_pool()
    h = Harness(dry_run=True)
    seed(h.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    before = pool_bytes()
    assert h.tick() is TickOutcome.SWITCHED
    [switch] = h.switches()
    assert switch.dry_run and switch.to_json()["dryRun"] is True
    assert switch.human() == "[dry-run] would switch Account-1 -> Account-2 (b@example.test) (proactive)"
    assert pool_bytes() == before
    assert not data_paths.autoswitch_state_path().exists()
    assert h.freshened == [], "a refresh writes the pool"


def test_dry_run_never_refreshes_and_never_quarantines() -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise refresh.RefreshError("dead", invalidated=True)

    write_pool()
    h = Harness(dry_run=True, freshen=broken)
    seed(h.clock, {"a": (92, 10), "b": (10, 10)})
    assert h.tick() is TickOutcome.SWITCHED
    assert "account-quarantined" not in h.kinds() and not data_paths.autoswitch_state_path().exists()


def test_a_dry_run_leaves_a_recovered_quarantine_for_a_live_tick() -> None:
    """Claude Swap's rule: dry-run writes nothing, so a quarantine whose login was replaced since is
    released (a state write) only on a live tick. Until then the account is still no target."""
    from codex_swap.fsutil import atomic_write_json
    write_pool()
    entry = {"email": "b@example.test", "reason": "invalid_grant", "at": "2026-01-01T00:00:00Z",
             "refreshTokenFingerprint": "a-replaced-sign-in"}
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "quarantine": {keyof("b"): entry}})
    recorded = data_paths.autoswitch_state_path().read_bytes()
    dry = Harness(dry_run=True)
    seed(dry.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    assert dry.tick() is TickOutcome.SWITCHED
    assert data_paths.autoswitch_state_path().read_bytes() == recorded
    assert "account-unquarantined" not in dry.kinds()
    [switch] = dry.switches()
    assert switch.dry_run and "Account-3" in switch.human()
    live = Harness()
    seed(live.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    assert live.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    assert "account-unquarantined" in live.kinds() and state()["quarantine"] == {}


# Codex: routability and the pinned account's markers


def test_a_marker_on_the_pinned_account_is_an_immediate_escape() -> None:
    """The router has marked the pinned account rate-limited (a Responses 429), so a pin, which has
    no fallback, cannot serve, whatever the last usage reading said."""
    marked = account("a", rateLimitResetTimes={policy.workspace_quota_key("gpt-5.2", "ws-a"): FAR_MS})
    write_pool([marked, account("b"), account("c")], pinnedAccountIndex=0)
    h = Harness()
    seed(h.clock, {"a": (50, 10), "b": (10, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED
    assert h.switches()[0].trigger == "at-limit" and pinned_name() == "b"
    assert pool()["accounts"][0]["rateLimitResetTimes"], "the marker is the router's"


@pytest.mark.parametrize("cooldown, trigger", [("network-error", None), ("auth-failure", "at-limit")])
def test_the_pinned_account_trigger_follows_the_routers_rule_for_a_pin(cooldown: str, trigger: str | None) -> None:
    """The router still serves a pin through a short network-error cooldown, so that is no reason to
    move the pin (and skip the cooldown and hysteresis); an auth-failure cooldown blocks it."""
    cooling = account("a", coolingDownUntil=FAR_MS, cooldownReason=cooldown)
    write_pool([cooling, account("b"), account("c")], pinnedAccountIndex=0)
    h = Harness()
    seed(h.clock, {"a": (50, 10), "b": (10, 10), "c": (40, 10)})
    if trigger is None:
        assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["below-threshold"]
        assert pinned_name() == "a"
    else:
        assert h.tick() is TickOutcome.SWITCHED and h.switches()[0].trigger == trigger
        assert pinned_name() == "b"


def test_in_automatic_mode_the_router_handles_its_own_markers() -> None:
    marked = account("a", rateLimitResetTimes={policy.workspace_quota_key("gpt-5.2", "ws-a"): FAR_MS})
    write_pool([marked, account("b")])
    h = Harness()
    seed(h.clock, {"a": (50, 10), "b": (10, 10)})
    assert h.tick() is TickOutcome.NO_ACTION and h.reasons() == ["below-threshold"]


@pytest.mark.parametrize("blocker", [
    {"rateLimitResetTimes": {policy.workspace_quota_key("gpt-5.2", "ws-b"): FAR_MS}},
    {"rateLimitResetTimes": {"codex": FAR_MS}},
    {"coolingDownUntil": FAR_MS, "cooldownReason": "auth-failure"},
    {"coolingDownUntil": FAR_MS, "cooldownReason": "network-error"},
    {"authInvalidatedAt": 5},
    {"enabled": False},
], ids=["responses-marker", "codex-marker", "auth-cooldown", "network-cooldown", "needs-sign-in", "disabled"])
def test_only_accounts_a_pin_could_route_to_are_candidates(blocker: dict) -> None:
    write_pool([account("a"), account("b", **blocker), account("c")])
    h = Harness()
    seed(h.clock, {"a": (92, 10), "b": (5, 5), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED
    assert pinned_name() == "c"


def test_an_account_held_by_a_run_session_is_skipped_without_quarantine() -> None:
    write_pool()
    h = Harness()
    h.live_sessions.append({"pid": 4242, "account": keyof("b")})
    seed(h.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"
    assert "account-quarantined" not in h.kinds() and "quarantine" not in state()


def test_a_session_threshold_moves_this_engines_line_only() -> None:
    """The Auto screen's session threshold: this engine decides on it at once; settings.json and a
    second engine keep the configured line."""
    write_pool()
    clock = Clock()
    seed(clock, {"a": (85, 10), "b": (10, 10), "c": (40, 10)})
    session, other = Harness(clock=clock, dry_run=True), Harness(clock=clock, dry_run=True)
    session.engine.apply_threshold(80.0)
    assert session.tick() is TickOutcome.SWITCHED
    poll = session.events[0]
    assert isinstance(poll, PollEvent) and poll.threshold == 80.0
    assert other.tick() is TickOutcome.NO_ACTION and other.reasons() == ["below-threshold"]
    assert not data_paths.settings_path().exists()


# Freshening and quarantine (live only)


def test_a_dead_refresh_token_is_quarantined_and_the_next_target_used() -> None:
    def freshen(row: dict, **_: Any) -> dict:
        if row["refreshToken"] == "refresh-b":
            raise refresh.RefreshError("This login was invalidated by OpenAI; sign in again.", invalidated=True)
        return row

    write_pool()
    h = Harness(freshen=freshen)
    seed(h.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "c"
    quarantined = h.last("account-quarantined")
    assert isinstance(quarantined, QuarantineEvent)
    assert quarantined.to_json() | {"ts": "T"} == {"schemaVersion": 1, "event": "account-quarantined", "ts": "T",
                                                   "number": "2", "email": "b@example.test", "reason": "invalid_grant"}
    assert quarantined.human() == ("Account-2 (b@example.test) quarantined: invalid_grant. "
                                   "Sign in again with 'coswap add 2' to recover.")
    entry = state()["quarantine"][keyof("b")]
    assert entry["refreshTokenFingerprint"] and "refresh-b" not in json.dumps(state())
    # Quarantined: never a candidate. A new sign-in (another refresh token) releases it.
    h.clock.advance(301)
    seed(h.clock, {"a": (10, 10), "b": (5, 5), "c": (95, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "a"
    rows = pool()["accounts"]
    rows[1]["refreshToken"] = "refresh-b-new-sign-in"
    write_pool(rows, pinnedAccountIndex=0)
    h.clock.advance(301)
    seed(h.clock, {"a": (95, 10), "b": (5, 5), "c": (95, 10)})
    assert h.tick() is TickOutcome.SWITCHED and pinned_name() == "b"
    released = h.last("account-unquarantined")
    assert isinstance(released, UnquarantineEvent)
    assert (released.number, released.reason) == ("2", "credentials-replaced")
    assert released.human() == "Account-2 (b@example.test) back in rotation (credentials-replaced)"
    assert state()["quarantine"] == {}


@pytest.mark.parametrize("error, message", [
    (refresh.RefreshError("The token endpoint could not be reached."), "could not freshen any candidate (network?)"),
    (refresh.RefreshError("busy", reason="coordination_error"),
     "could not freshen: another process is refreshing that login — retries next pass"),
], ids=["transient", "lease-busy"])
def test_a_failed_refresh_skips_the_target_without_quarantine(error: Exception, message: str) -> None:
    def freshen(row: dict, **_: Any) -> dict:
        raise error

    write_pool()
    h = Harness(freshen=freshen)
    seed(h.clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    before = pool_bytes()
    assert h.tick() is TickOutcome.ERROR
    failure = h.last("error")
    assert isinstance(failure, ErrorEvent) and failure.message == message and failure.transient
    assert failure.human() == f"error: {message} (will retry)"
    assert pool_bytes() == before and "quarantine" not in state()


def test_a_target_near_expiry_is_refreshed_through_the_shared_lease_before_it_is_pinned() -> None:
    """The real ensure_fresh against a local token endpoint: a live switch refreshes the target's
    token first (rotated into the pool), and an invalidated login is marked in the pool and
    quarantined."""
    endpoint = FakeTokenEndpoint()
    try:
        clock = Clock()
        soon = int(clock() * 1000) + 5 * 60_000  # inside FRESHEN_BUFFER_MS
        endpoint.replies["refresh-b"] = Reply(status=401, body={"error": {"message": "Your refresh token has been "
                                                                                     "invalidated", "code": "x"}})
        endpoint.replies["refresh-c"] = Reply(body=token_body(access_token("ws-c", "c@example.test"), "refresh-c-2"))
        write_pool([account("a"), account("b", expiresAt=soon), account("c", expiresAt=soon)])
        dry = Harness(clock=clock, dry_run=True, freshen=functools.partial(refresh.ensure_fresh, auth_base=endpoint.base))
        seed(clock, {"a": (92, 10), "b": (10, 10), "c": (20, 10)})
        assert dry.tick() is TickOutcome.SWITCHED and endpoint.count() == 0
        live = Harness(clock=clock, freshen=functools.partial(refresh.ensure_fresh, auth_base=endpoint.base))
        assert live.tick() is TickOutcome.SWITCHED
        assert [r["form"]["refresh_token"] for r in endpoint.requests] == ["refresh-b", "refresh-c"]
        saved = pool()
        assert name_at(saved, saved["pinnedAccountIndex"]) == "c"
        assert saved["accounts"][2]["refreshToken"] == "refresh-c-2"
        assert saved["accounts"][1].get("authInvalidatedAt"), "the shared protocol marks an invalidated login"
        assert "account-quarantined" in live.kinds()
    finally:
        endpoint.close()


def test_a_switch_target_that_is_also_codexs_own_login_is_quarantined_never_a_network_error() -> None:
    """The switch-time freshen of the only candidate meets Codex's own login: a quarantine with its
    reason, then no viable target. Never "could not freshen any candidate (network?)"."""
    from pathlib import Path

    from codex_swap.pool import paths
    endpoint = FakeTokenEndpoint()
    try:
        clock = Clock()
        soon = int(clock() * 1000) + 5 * 60_000  # inside FRESHEN_BUFFER_MS, not expired: read, then freshened
        (Path(paths.codex_home()) / "auth.json").write_text(json.dumps({"tokens": {"refresh_token": "refresh-b"}}))
        write_pool([account("a"), account("b", expiresAt=soon)])
        live = Harness(clock=clock, freshen=functools.partial(refresh.ensure_fresh, auth_base=endpoint.base))
        seed(clock, {"a": (92, 10), "b": (10, 10)})
        before = pool_bytes()
        assert live.tick() is TickOutcome.BLOCKED
        assert live.kinds()[-2:] == ["account-quarantined", "no-switch"] and "error" not in live.kinds()
        quarantined = live.last("account-quarantined")
        assert isinstance(quarantined, QuarantineEvent) and (quarantined.number, quarantined.reason) == ("2", "codex-login")
        assert live.last("no-switch").reason == "no-viable-target"
        assert endpoint.count() == 0 and pool_bytes() == before
    finally:
        endpoint.close()


# Two engines


def test_two_engines_contending_switch_once() -> None:
    """Both decide on the same readings; the state lock serializes the rest, and the loser reads
    the winner's lastSwitchAt and backs off (Claude Swap's coordination)."""
    write_pool()
    clock = Clock()
    seed(clock, {"a": (92, 10), "b": (10, 10), "c": (40, 10)})
    barrier = threading.Barrier(2, timeout=10)

    def freshen(row: dict, **_: Any) -> dict:
        barrier.wait()
        return row

    first, second = Harness(clock=clock, freshen=freshen), Harness(clock=clock, freshen=freshen)
    results: dict[str, Any] = {}
    threads = [threading.Thread(target=lambda h=h, n=n: results.__setitem__(n, h.tick()))
               for n, h in (("first", first), ("second", second))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(o.name for o in results.values()) == ["NO_ACTION", "SWITCHED"]
    assert sorted(first.reasons() + second.reasons()) == ["cooldown"]
    assert pool()["affinityGeneration"] == 6 and pinned_name() == "b"


# The loop's cadence and the event forms


def test_sleep_and_jitter_rules() -> None:
    write_pool()
    h = Harness(settings=AutoSwitchSettings(interval_seconds=60.0))
    seed(h.clock, {"a": (50, 10), "b": (10, 10)})
    h.tick()
    delays = {round(h.engine._next_delay(TickOutcome.NO_ACTION)) for _ in range(200)}
    assert min(delays) >= 54 and max(delays) <= 66 and len(delays) > 3, "60 s +-10%"
    sleep = SleepEvent(seconds=600.04, until="2030-03-17T17:56:40Z")
    assert sleep.to_json() | {"ts": "T"} == {"schemaVersion": 1, "event": "sleep", "ts": "T", "seconds": 600.0,
                                             "until": "2030-03-17T17:56:40Z"}
    assert sleep.human() == "sleeping 10m (until 2030-03-17T17:56:40Z)"


def test_the_remaining_event_forms() -> None:
    no = NoSwitchEvent(reason="cooldown")
    assert no.to_json() | {"ts": "T"} == {"schemaVersion": 1, "event": "no-switch", "ts": "T", "reason": "cooldown",
                                          "detail": ""}
    assert no.human() == "no switch: cooldown"
    assert NoSwitchEvent(reason="another-engine-live", detail="pid 7 owns the pins").human() == \
        "no switch: another-engine-live (pid 7 owns the pins)"
    assert AllExhaustedEvent(earliest_reset_at=None).to_json()["earliestResetAt"] is None
    assert AllExhaustedEvent(earliest_reset_at=None).human() == "all accounts exhausted; no reset time known"
    assert ErrorEvent(message="boom", transient=False).human() == "error: boom"
    restore = RestoreEvent(account={"number": 3, "email": "c@example.test"})
    assert restore.to_json() | {"ts": "T"} == {"schemaVersion": 1, "event": "automatic-restored", "ts": "T",
                                               "account": {"number": 3, "email": "c@example.test"}}
    assert restore.human() == "Automatic selection restored; the router resumes at Account-3 (c@example.test)"
    switch = SwitchEvent(trigger="failover", from_ref=None, to_ref={"number": 2, "email": "b@example.test"})
    assert switch.human() == "Switched (none) -> Account-2 (b@example.test) (failover)"
