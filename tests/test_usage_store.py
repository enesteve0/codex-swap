"""The shared usage cache: what is served, what is fetched, backoff, 429 holds, trust and claims."""
from __future__ import annotations

import base64
import json
import os
import threading
from dataclasses import replace
from typing import Any

import pytest

from codex_swap import data_paths
from codex_swap.locking import FileLock, LockError
from codex_swap.model import Quota, Window, key, ref
from codex_swap.usage import FetchOutcome
from codex_swap.usage_store import (BACKOFF_CAP_S, CLAIM_TTL_S, FETCH_STAGGER_S, UsageEntry, UsageStore,
                                    collect_usage, credential_fingerprint, due_candidate, failure_backoff_s,
                                    failure_kind, merge_quota, reading_to_json)

FAR = 4102444800000
START = 1_800_000_000.0


def token(user: str = "user-1") -> str:
    body = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {"chatgpt_user_id": user}}).encode())
    return "e30." + body.rstrip(b"=").decode() + ".sig"


def account(workspace: str, **extra: Any) -> dict:
    return {"recordId": "rec-" + workspace, "accountId": workspace, "refreshToken": "fixture-refresh-" + workspace,
            "addedAt": 1, "lastUsed": 1, "accessToken": token(), "expiresAt": FAR, **extra}


def reading(five: float = 10.0, week: float = 20.0, *, reset_ms: float = FAR, plan: str | None = "plus") -> Quota:
    return Quota(observed_at=START * 1000, five_hour=Window(five, reset_ms, 18000), weekly=Window(week, reset_ms, 604800),
                 plan_type=plan)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


class Fetch:
    """Stands in for usage.fetch_outcomes: records which accounts were requested."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.outcomes: dict[str, FetchOutcome] = {}
        self.stagger: float | None = None

    def __call__(self, accounts: list[dict], cancel: threading.Event, *, stagger: float) -> dict[str, FetchOutcome]:
        self.stagger = stagger
        self.calls.append([a["accountId"] for a in accounts])
        return {key(ref(a)): self.outcomes.get(a["accountId"], FetchOutcome(quota=reading())) for a in accounts}

    @property
    def last(self) -> list[str]:
        return self.calls[-1] if self.calls else []


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(clock: Clock) -> UsageStore:
    return UsageStore(clock=clock)


@pytest.fixture
def fetch() -> Fetch:
    return Fetch()


ACCOUNTS = [account("ws-a"), account("ws-b"), account("ws-off", enabled=False)]
KEYS = [key(ref(a)) for a in ACCOUNTS]


def collect(store: UsageStore, fetch: Fetch, accounts: list[dict] = ACCOUNTS, **kwargs: Any) -> dict[str, UsageEntry]:
    return collect_usage(store, accounts, kwargs.pop("cancel", threading.Event()), fetch=fetch, rng=lambda: 0.5, **kwargs)


def rows() -> dict:
    return json.loads(data_paths.usage_cache_path().read_text())["accounts"]


# Serving and fetching


def test_the_first_pass_fetches_usable_accounts_and_stores_no_secret(store, fetch, clock) -> None:
    entries = collect(store, fetch)
    assert fetch.calls == [["ws-a", "ws-b"]] and fetch.stagger == FETCH_STAGGER_S == 0.25
    assert entries[KEYS[0]].last_good == replace_observed(reading(), START)
    assert entries[KEYS[0]].plan_type == "plus" and entries[KEYS[0]].last_good.weekly.length_seconds == 604800
    assert entries[KEYS[2]].sentinel == "disabled" and entries[KEYS[2]].last_good is None
    assert set(rows()) == set(KEYS[:2])  # An account that allows no request is never written.
    text = data_paths.usage_cache_path().read_text()
    assert "fixture-refresh" not in text and token() not in text and "accessToken" not in text
    assert json.loads(text)["schemaVersion"] == 1
    if os.name != "nt":
        assert data_paths.usage_cache_path().stat().st_mode & 0o777 == 0o600


def replace_observed(quota: Quota, at: float) -> Quota:
    return replace(quota, observed_at=at * 1000)


def test_a_reading_younger_than_three_minutes_is_served_from_the_store(store, fetch, clock) -> None:
    collect(store, fetch)
    for offset in (60, 179.9):
        clock.now = START + offset
        collect(store, fetch)
        collect(store, fetch, force=True)  # Even the refresh key never beats the serve TTL.
    assert len(fetch.calls) == 1


def test_the_schedule_decides_after_three_minutes_and_force_overrides_it(store, fetch, clock) -> None:
    collect(store, fetch)  # Others start at 300 s (no jitter at rng 0.5).
    assert rows()[KEYS[0]]["nextPollAt"] == START + 300 and rows()[KEYS[0]]["pollIntervalS"] == 300
    clock.now = START + 200
    collect(store, fetch)
    assert len(fetch.calls) == 1  # Stale, but not due yet.
    collect(store, fetch, force=True)
    assert fetch.last == ["ws-a", "ws-b"]
    assert rows()[KEYS[0]]["pollIntervalS"] == 450  # No movement: 300 × 1.5.
    clock.now = START + 200 + 449
    collect(store, fetch)
    assert len(fetch.calls) == 2
    clock.now = START + 200 + 450
    collect(store, fetch)
    assert len(fetch.calls) == 3 and rows()[KEYS[0]]["pollIntervalS"] == 600  # Capped at ten minutes.


def test_the_active_account_uses_the_active_cadence_and_the_urgent_hook(store, fetch, clock) -> None:
    collect(store, fetch, active_key=KEYS[0])
    assert rows()[KEYS[0]]["pollIntervalS"] == 180 and rows()[KEYS[1]]["pollIntervalS"] == 300
    clock.now = START + 181
    fetch.outcomes["ws-a"] = FetchOutcome(quota=reading(five=80.0))  # 10 -> 80: rising inside 90 - 15.
    collect(store, fetch, active_key=KEYS[0])
    assert rows()[KEYS[0]]["pollIntervalS"] == 60


def test_a_pass_with_nothing_due_writes_nothing(store, fetch, clock) -> None:
    collect(store, fetch)
    before = data_paths.usage_cache_path().read_bytes()
    stamp = data_paths.usage_cache_path().stat().st_mtime_ns
    clock.now = START + 100
    collect(store, fetch)
    assert data_paths.usage_cache_path().read_bytes() == before
    assert data_paths.usage_cache_path().stat().st_mtime_ns == stamp


def test_on_fetch_runs_once_and_only_when_a_request_goes_out(store, fetch, clock) -> None:
    calls: list[int] = []
    collect(store, fetch, on_fetch=lambda: calls.append(1))
    clock.now = START + 100
    collect(store, fetch, on_fetch=lambda: calls.append(2))
    assert calls == [1]


# Failures, backoff and 429 holds


def test_a_failure_backs_off_exponentially_and_keeps_the_last_reading(store, fetch, clock) -> None:
    collect(store, fetch)
    clock.now = START + 300
    fetch.outcomes["ws-a"] = FetchOutcome(error="network")
    entry = collect(store, fetch)[KEYS[0]]
    assert entry.consecutive_failures == 1 and entry.backoff_until == START + 330
    assert entry.last_good is not None and entry.fetched_at == START  # Stale-on-error.
    shown = entry.display_quota(clock.now)
    assert shown is not None and shown.unavailable and shown.five_hour == Window(10.0, FAR)
    clock.now = START + 329
    collect(store, fetch, force=True)
    assert len(fetch.calls) == 2  # Backoff wins even over the refresh key.
    clock.now = START + 330
    assert collect(store, fetch, force=True)[KEYS[0]].backoff_until == START + 330 + 60
    fetch.outcomes.pop("ws-a")
    clock.now = START + 390
    entry = collect(store, fetch, force=True)[KEYS[0]]
    assert (entry.consecutive_failures, entry.last_error, entry.backoff_until) == (0, None, None)
    assert entry.display_quota(clock.now) == replace_observed(reading(), START + 390)


def test_backoff_numbers() -> None:
    assert [failure_backoff_s(n, None) for n in (1, 2, 3, 5, 6, 40, 5000)] == [30, 60, 120, 480, 600, 600, 600]
    assert failure_backoff_s(1, 0) == 300  # The saturated-budget edge on a 429.
    assert failure_backoff_s(1, 0, rate_limited=False) == 30  # Retry-After: 0 on a 503 means retry now.
    assert failure_backoff_s(1, 120) == 120 and failure_backoff_s(6, 120) == 600  # Never shorter than the curve.
    assert failure_backoff_s(1, 3600) == 4500  # A long 429 ask gets the 900 s margin...
    assert failure_backoff_s(1, 10**9) == 4500 and failure_backoff_s(1, float("inf")) == 4500  # ...capped.
    assert failure_backoff_s(1, 5000, rate_limited=False) == 3600  # Other failures: no margin, trust cap.
    assert BACKOFF_CAP_S == 600


def test_a_429_holds_the_account_and_floors_the_next_cadence(store, fetch, clock) -> None:
    fetch.outcomes["ws-a"] = FetchOutcome(error="http-429", retry_after_s=3600)
    entry = collect(store, fetch)[KEYS[0]]
    assert entry.last_429_at == START and entry.backoff_until == START + 4500
    assert entry.display_quota(clock.now) == Quota(observed_at=START * 1000, unavailable=True)
    clock.now = START + 4499
    collect(store, fetch, force=True)
    assert fetch.last == ["ws-b"]
    clock.now = START + 4500
    fetch.outcomes.pop("ws-a")
    collect(store, fetch, active_key=KEYS[0])
    # The post-429 floor (the active default 180 × 1.5 is below it), though the 429 is over an hour old:
    # recency counts from the end of its hold.
    assert rows()[KEYS[0]]["pollIntervalS"] == 360
    assert rows()[KEYS[0]]["last429At"] == START  # Kept across the success.


# Trust for decisions


def test_trust_windows(store, fetch, clock) -> None:
    collect(store, fetch)
    clock.now = START + 299
    assert isinstance(store.entries([KEYS[0]])[KEYS[0]].decision_value(), Quota)
    store.set_poll_plan({KEYS[0]: (None, None)})
    clock.now = START + 301
    assert store.entries([KEYS[0]])[KEYS[0]].decision_value() is None  # Older than 300 s, nothing deliberate.
    store.set_poll_plan({KEYS[0]: (START + 900, 600)})  # A scheduler-chosen wait extends trust.
    assert isinstance(store.entries([KEYS[0]])[KEYS[0]].decision_value(), Quota)
    clock.now = START + 400
    fetch.outcomes["ws-b"] = FetchOutcome(error="timeout")
    collect(store, fetch, force=True)
    clock.now = START + 3600  # Failing: trusted while failing, up to an hour after the reading.
    assert isinstance(store.entries([KEYS[1]])[KEYS[1]].decision_value(), Quota)
    clock.now = START + 3601
    assert store.entries([KEYS[1]])[KEYS[1]].decision_value() is None


def test_a_reading_kept_through_a_429_is_trusted_until_its_window_resets(store, fetch, clock) -> None:
    resets = (START + 5000) * 1000
    fetch.outcomes["ws-a"] = FetchOutcome(quota=reading(reset_ms=resets))
    collect(store, fetch)
    clock.now = START + 300
    fetch.outcomes["ws-a"] = FetchOutcome(error="http-429", retry_after_s=3600)
    collect(store, fetch)
    clock.now = START + 4999
    assert isinstance(store.entries([KEYS[0]])[KEYS[0]].decision_value(), Quota)
    clock.now = START + 5000
    assert store.entries([KEYS[0]])[KEYS[0]].decision_value() is None
    # Without a known reset the ceiling is two hours after the reading.
    fetch.outcomes["ws-b"] = FetchOutcome(quota=Quota(observed_at=0, five_hour=Window(10.0)))
    clock.now = START + 6000
    collect(store, fetch, force=True)
    fetch.outcomes["ws-b"] = FetchOutcome(error="http-429", retry_after_s=0)
    clock.now = START + 6300
    collect(store, fetch, force=True)
    clock.now = START + 6000 + 7199
    assert isinstance(store.entries([KEYS[1]])[KEYS[1]].decision_value(), Quota)
    clock.now = START + 6000 + 7200
    assert store.entries([KEYS[1]])[KEYS[1]].decision_value() is None


# Claims, cancellation and the file


def test_another_collectors_claim_is_skipped_until_it_ages_out(store, fetch, clock) -> None:
    claims = store.reserve([KEYS[0]], respect_plans=True)
    assert list(claims) == [KEYS[0]]
    collect(store, fetch)
    assert fetch.last == ["ws-b"]
    assert store.entries([KEYS[0]])[KEYS[0]].claimed(clock.now)
    clock.now = START + CLAIM_TTL_S  # The claimer crashed: its claim expires.
    collect(store, fetch)
    assert fetch.last == ["ws-a"]
    # The crashed claimer's late result is ignored: its claim was replaced.
    assert store.record({KEYS[0]: FetchOutcome(error="network")}, claims) == set()
    assert rows()[KEYS[0]].get("consecutiveFailures") == 0


def test_a_cancelled_pass_makes_no_request_and_records_no_failure(store, fetch, clock) -> None:
    cancel = threading.Event()
    cancel.set()
    collect(store, fetch, cancel=cancel)
    assert fetch.calls == [] and not data_paths.usage_cache_path().exists()

    def cancelled(accounts: list[dict], cancel: threading.Event, *, stagger: float) -> dict[str, FetchOutcome]:
        return {key(ref(a)): FetchOutcome(skipped="cancelled") for a in accounts}

    collect_usage(store, ACCOUNTS, threading.Event(), fetch=cancelled)
    for row in rows().values():
        assert row["claimUntil"] == 0.0 and "consecutiveFailures" not in row and "backoffUntil" not in row
    collect(store, fetch)  # Released at once, not after the claim TTL.
    assert fetch.last == ["ws-a", "ws-b"]


def test_a_fetcher_that_raises_releases_its_claims(store, clock) -> None:
    def broken(accounts: list[dict], cancel: threading.Event, *, stagger: float) -> dict[str, FetchOutcome]:
        raise RuntimeError("fixture")

    with pytest.raises(RuntimeError):
        collect_usage(store, ACCOUNTS, threading.Event(), fetch=broken)
    assert all(row["claimUntil"] == 0.0 for row in rows().values())


@pytest.mark.parametrize("content", ["{broken", '{"schemaVersion": 2, "accounts": {}}', "[]",
                                     '{"schemaVersion": 1, "accounts": []}'])
def test_an_unreadable_or_future_file_reads_as_empty(store, fetch, content: str) -> None:
    data_paths.usage_cache_path().parent.mkdir(parents=True)
    data_paths.usage_cache_path().write_text(content)
    assert store.entries(KEYS) == {k: UsageEntry() for k in KEYS}
    collect(store, fetch)
    assert fetch.calls == [["ws-a", "ws-b"]]


def test_garbage_in_a_row_is_ignored(store, fetch, clock) -> None:
    data_paths.usage_cache_path().parent.mkdir(parents=True)
    data_paths.usage_cache_path().write_text(json.dumps({"schemaVersion": 1, "accounts": {KEYS[0]: {
        "fetchedAt": START, "lastGood": {"fiveHour": {"usedPercent": "lots"}, "weekly": {"usedPercent": 5,
                                                                                         "lengthSeconds": -1}},
        "consecutiveFailures": True, "backoffUntil": "soon", "nextPollAt": None}}}))
    entry = store.entries([KEYS[0]])[KEYS[0]]
    assert entry.last_good == Quota(observed_at=START * 1000, weekly=Window(5.0))
    assert entry.last_good.weekly.length_seconds is None and entry.consecutive_failures == 0
    assert entry.backoff_until is None


def test_the_store_lock_excludes_other_holders(store, fetch) -> None:
    lock = FileLock(data_paths.cache_dir() / ".usage.lock")
    assert lock.acquire()
    try:
        assert not FileLock(data_paths.cache_dir() / ".usage.lock").acquire(timeout=0.2)
    finally:
        lock.release()
    other = FileLock(data_paths.cache_dir() / ".usage.lock")
    assert other.acquire(timeout=0.2)
    other.release()


def test_claims_and_outcomes_wait_for_another_process_holding_the_lock(clock, fetch) -> None:
    store = UsageStore(clock=clock, lock_timeout=0.2)
    claims = store.reserve([KEYS[0]], respect_plans=True)
    holder = FileLock(data_paths.cache_dir() / ".usage.lock")  # Another process mid-write.
    assert holder.acquire()
    try:
        before = data_paths.usage_cache_path().read_bytes()
        with pytest.raises(LockError):
            store.reserve([KEYS[1]], respect_plans=True)
        with pytest.raises(LockError):
            store.record({KEYS[0]: FetchOutcome(quota=reading())}, claims)
        with pytest.raises(LockError):
            collect(store, fetch)
        assert fetch.calls == [] and data_paths.usage_cache_path().read_bytes() == before
    finally:
        holder.release()
    assert store.record({KEYS[0]: FetchOutcome(quota=reading())}, claims) == {KEYS[0]}


def test_due_candidate_picks_the_least_recently_touched_due_account(store, fetch, clock) -> None:
    collect(store, fetch)
    entries = store.entries(KEYS[:2])
    assert due_candidate(KEYS[:2], entries, clock.now) is None
    clock.now = START + 300
    assert due_candidate(KEYS[:2], store.entries(KEYS[:2]), clock.now) == KEYS[0]
    assert due_candidate(["unknown", *KEYS[:2]], store.entries(KEYS[:2]), clock.now) == "unknown"


def test_merge_takes_the_newer_of_store_and_cached_quota() -> None:
    live = Quota(observed_at=2000, five_hour=Window(10))
    cached = Quota(observed_at=3000, five_hour=Window(50))
    assert merge_quota(live, cached) is cached and merge_quota(cached, live) is cached
    assert merge_quota(None, cached) is cached and merge_quota(live, None) is live
    kept = merge_quota(Quota(observed_at=4000, unavailable=True), cached)
    assert kept is not None and kept.unavailable and kept.five_hour == Window(50)


def test_failure_kind_passes_every_kind_this_code_writes_and_nothing_else() -> None:
    """The dashboard shows a stored lastError only as a known kind. Every kind classify_error and the
    engine's refresh outcomes write passes, so a new kind cannot vanish from the screen unnoticed;
    anything else in the file (a message, a URL, a token, control characters, an exception's class
    name) is dropped."""
    import http.client
    import ssl
    import urllib.error

    from codex_swap.autoswitch_pool import _REFRESH_OUTCOMES
    from codex_swap.switcher import ERROR_NOTES
    from codex_swap.usage import AUTH_KINDS, _InvalidBody, _UnexpectedIdentity, classify_auth, classify_error

    def status(code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError("https://example.test/usage", code, "fixture", None, None)  # type: ignore[arg-type]

    errors: list[BaseException] = [status(429), status(401), status(500), status(302), TimeoutError(),
                                   urllib.error.URLError(TimeoutError()),
                                   urllib.error.URLError(ssl.SSLCertVerificationError("fixture")),
                                   urllib.error.URLError("refused"), _InvalidBody(), ValueError("fixture"),
                                   _UnexpectedIdentity(), OSError("fixture"), http.client.IncompleteRead(b"")]
    written = {classify_error(error)[0] for error in errors}
    written |= {outcome.error for outcome in _REFRESH_OUTCOMES.values() if outcome.error}
    written |= {classify_auth(status, json.dumps(body).encode())[0] for status in (401, 402, 403) for body in (
        {}, {"code": "token_revoked"}, {"detail": {"code": "deactivated_workspace"}}, {"code": "account_deleted"})}
    assert written >= {"http-429", "timeout", "tls-cert", "network", "bad-response", "identity-mismatch",
                       "invalid_grant", "lease-orphaned", "codex-login", "lease-busy", "refresh-failed",
                       "http-402", "http-403", *AUTH_KINDS}
    assert set(ERROR_NOTES) >= AUTH_KINDS | {"http-401", "http-403"}, "plain words for each refusal"
    for kind in written | set(ERROR_NOTES):
        assert failure_kind(kind) == kind, kind
    assert classify_error(KeyError("fixture"))[0] == "KeyError"  # classify_error's last resort
    for stored in ("KeyError", "https://chatgpt.com/backend-api/wham/usage", "Usage request failed: 500 Internal",
                   "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0.sig", "fixture-refresh-token-value", "http-429\x1b[2J",
                   " http-429", "http-4290", "HTTP-429", "http-\u0664\u0662\u0669", "", None, 429, ["http-429"]):
        assert failure_kind(stored) is None, stored


def test_a_readings_last_failure_is_display_only() -> None:
    """Quota.last_error, like plan_at, takes no part in equality (the row flash compares readings) and is
    never written to the usage cache."""
    plain = Quota(observed_at=1000, five_hour=Window(5))
    failed = replace(plain, last_error="http-429")
    assert failed == plain and failed.last_error == "http-429"
    assert reading_to_json(failed) == reading_to_json(plain) == {"fiveHour": {"usedPercent": 5}}


# The usage endpoint's refusals of a saved login


def test_a_revoked_login_reads_as_its_refusal_and_is_never_asked_again(store, fetch, clock) -> None:
    collect(store, fetch)
    clock.now = START + 300
    fetch.outcomes["ws-a"] = FetchOutcome(error="auth-revoked", code="token_revoked")
    entry = collect(store, fetch)[KEYS[0]]
    assert (entry.sentinel, entry.decision_value(), entry.error_code) == ("auth-revoked", "auth-revoked", "token_revoked")
    assert entry.backoff_until is None, "no time lifts it"
    row = rows()[KEYS[0]]
    assert (row["lastError"], row["lastErrorCode"]) == ("auth-revoked", "token_revoked")
    assert row["credentialFingerprint"] == credential_fingerprint(ACCOUNTS[0]) and len(row["credentialFingerprint"]) == 16
    asked = len(fetch.calls)
    for later in (600, 3600, 30 * 86400):
        clock.now = START + 300 + later
        collect(store, fetch)
        collect(store, fetch, force=True)
        collect(store, fetch, only={KEYS[0]}, scheduled=False)  # The engine's escalation read.
        assert store.reserve([KEYS[0]], respect_plans=False, fingerprints={KEYS[0]: row["credentialFingerprint"]}) == {}
    assert all("ws-a" not in call for call in fetch.calls[asked:])


def test_a_new_credential_resumes_polling_at_once(store, fetch, clock) -> None:
    collect(store, fetch)
    clock.now = START + 300
    fetch.outcomes["ws-a"] = FetchOutcome(error="account-deactivated", code="account_deactivated")
    collect(store, fetch)
    clock.now = START + 400
    signed_in = [account("ws-a", refreshToken="fixture-refresh-ws-a-again"), *ACCOUNTS[1:]]
    assert key(ref(signed_in[0])) == KEYS[0], "the same account, a new login"
    fresh_key = {KEYS[0]: credential_fingerprint(signed_in[0])}
    waiting = store.entries([KEYS[0]], fresh_key)[KEYS[0]]
    assert (waiting.last_error, waiting.consecutive_failures, waiting.decision_value()) == (None, 0, None)
    fetch.outcomes.pop("ws-a")
    entry = collect(store, fetch, signed_in)[KEYS[0]]
    assert fetch.last == ["ws-a"] and entry.sentinel is None and isinstance(entry.decision_value(), Quota)
    assert not {"lastErrorCode", "credentialFingerprint", "authFailures"} & set(rows()[KEYS[0]])


def test_an_unexplained_401_waits_30_minutes_then_2_then_6_hours_then_stops(store, fetch, clock) -> None:
    fetch.outcomes["ws-a"] = FetchOutcome(error="auth-unknown")
    entry = collect(store, fetch, force=True)[KEYS[0]]
    assert (entry.last_error, entry.sentinel, entry.decision_value()) == ("auth-unknown", None, "auth-unknown")
    at = START
    for wait in (1800, 7200, 21600):
        assert entry.backoff_until == at + wait
        clock.now = at + wait - 1
        collect(store, fetch, force=True)
        assert fetch.last != ["ws-a"]
        clock.now = at = at + wait
        entry = collect(store, fetch, force=True)[KEYS[0]]
        assert fetch.last[0] == "ws-a"
    assert (entry.last_error, entry.sentinel, entry.backoff_until) == ("auth-revoked", "auth-revoked", None)
    asked = len(fetch.calls)
    clock.now = at + 30 * 86400
    collect(store, fetch, force=True)
    assert all("ws-a" not in call for call in fetch.calls[asked:])


def test_a_refusal_outlives_a_transient_failure_and_restarts_for_a_new_credential(store, fetch, clock) -> None:
    fetch.outcomes["ws-a"] = FetchOutcome(error="auth-unknown")
    collect(store, fetch, force=True)
    clock.now = START + 1800
    fetch.outcomes["ws-a"] = FetchOutcome(error="timeout")
    entry = collect(store, fetch, force=True)[KEYS[0]]
    assert entry.last_error == "auth-unknown" and entry.backoff_until == START + 1800 + 60
    clock.now = START + 1860
    fetch.outcomes["ws-a"] = FetchOutcome(error="auth-unknown")
    assert collect(store, fetch, force=True)[KEYS[0]].backoff_until == START + 1860 + 7200, "the second step"
    refreshed = [account("ws-a", accessToken=token() + "2"), *ACCOUNTS[1:]]  # A router refreshed the login.
    clock.now = START + 1900
    entry = collect(store, fetch, refreshed, force=True)[KEYS[0]]
    assert entry.backoff_until == START + 1900 + 1800 and rows()[KEYS[0]]["authFailures"] == 1, "a new count"


def test_a_refused_login_is_never_trusted(store, fetch, clock) -> None:
    """Neither a recent reading nor a deliberate wait (a failure, a future plan) makes the reading of a
    login the server refused count for a decision."""
    collect(store, fetch)
    clock.now = START + 200
    fetch.outcomes["ws-a"] = FetchOutcome(error="auth-unknown")
    entry = collect(store, fetch, force=True)[KEYS[0]]
    assert entry.age_s == 200 and entry.decision_value() == "auth-unknown", "younger than STALE_OK_S"
    clock.now = START + 400
    assert store.entries([KEYS[0]])[KEYS[0]].trust_extended is False
    fetch.outcomes["ws-b"] = FetchOutcome(error="http-500")
    collect(store, fetch, force=True)
    assert store.entries([KEYS[1]])[KEYS[1]].trust_extended is True, "any other failure keeps it"


def test_a_usage_cache_from_before_refusals_still_loads(store, fetch, clock) -> None:
    """The refusal fields are optional additions: a file without them reads as before, its stored
    "http-401" is an ordinary failure, and the schema version is unchanged."""
    data_paths.usage_cache_path().parent.mkdir(parents=True)
    data_paths.usage_cache_path().write_text(json.dumps({"schemaVersion": 1, "accounts": {
        KEYS[0]: {"lastGood": reading_to_json(reading(48.0)), "fetchedAt": START - 600, "lastAttemptAt": START - 10,
                  "consecutiveFailures": 2, "lastError": "http-401", "backoffUntil": START + 50,
                  "nextPollAt": START - 300, "pollIntervalS": 600.0, "last429At": START - 7200,
                  "claimId": None, "claimUntil": 0.0},
        KEYS[1]: {"lastGood": reading_to_json(reading(5.0)), "fetchedAt": START - 60, "nextPollAt": START + 240,
                  "pollIntervalS": 300.0}}}))
    entries = store.entries(KEYS[:2])
    assert entries[KEYS[0]].last_error == "http-401" and entries[KEYS[0]].error_code is None
    assert entries[KEYS[0]].decision_value() == replace_observed(reading(48.0), START - 600)
    assert entries[KEYS[1]].decision_value() == replace_observed(reading(5.0), START - 60)
    collect(store, fetch)
    assert fetch.calls == [], "the backoff and the plans hold"
    clock.now = START + 50
    entry = collect(store, fetch, force=True)[KEYS[0]]
    assert fetch.last == ["ws-a"] and entry.last_error is None
    assert json.loads(data_paths.usage_cache_path().read_text())["schemaVersion"] == 1
