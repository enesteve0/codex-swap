"""The shared usage cache every surface reads: last good readings plus fetch and backoff state.

Ported from Claude Swap's usage_store.py and its collector (switcher._collect_usage_entries)
(realiti4/claude-swap, MIT). The file is ``<data root>/cache/usage.json``; rows are keyed by
``model.key(ref)`` (record identity and workspace), so a reorder or a token refresh keeps an
account's history and a removed slot's number never serves another account's reading. It holds
readings and fetch state only: no token, header or response body.

A failed request updates the error and backoff fields and never touches the last good reading
(stale-on-error). States derived from the credential ("needs sign-in", "disabled", …) are
re-derived on every pass and never written.

The server's refusal of a saved login (usage.AUTH_KINDS: a revoked login, a deactivated workspace
or account, an unexplained 401) is stored with a short hash of the credential it refused
(``credentialFingerprint``, ``credential_fingerprint``) and the server's code (``lastErrorCode``).
It is never trusted for a decision and reads as a sentinel. While the pool row still holds that
credential, a definitive refusal stops every request, and an unexplained 401 waits
AUTH_UNKNOWN_BACKOFF_S before each retry and then stops too. A new credential (a sign-in, or a
router's refresh) makes the refusal history: the account is read again at once.

Locking protocol, never holding the lock across network I/O:
(a) lock, re-read, decide and claim the accounts to fetch (``claimUntil``), unlock;
(b) fetch with no lock held;
(c) lock, re-read, merge the outcomes fenced by their claims, write, unlock.
The bounded claim lets concurrent collectors skip an account another process is fetching; a
crashed claimer's claim ages out.

Readings another machine took can be adopted (``adopt``, for ``coswap import-usage``), with a hold
(``heldUntil``) that keeps every collector on this machine from fetching the account meanwhile.

Not ported (no Codex equivalent): the dead refresh-token quarantine (the store never refreshes a
token: only the live auto-switch engine does, before asking it, and it quarantines a dead login
itself) and header-probe rejections. The refusals above stand in for Claude Swap's
refused-credential stamps, keyed by the usage endpoint's own answer.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import data_paths
from .fsutil import atomic_write_json, read_text_with_retry
from .locking import FileLock
from .model import Quota, Window, key, ref
from .poll_policy import (EDGE_BACKOFF_S, EXHAUSTED_INTERVAL_S, JITTER_FRAC, RECENT_429_WINDOW_S, RESET_SLACK_S,
                          SERVE_TTL_S, plan_after_fetch, relevant_windows)
from .usage import (AUTH_KINDS, AUTH_REVOKED, AUTH_STOP_KINDS, AUTH_UNKNOWN, ERROR_CODE, FetchOutcome,
                    fetch_outcomes, request_blocker)

# New fields are optional, so a file written before them still loads (and older builds ignore them).
SCHEMA_VERSION = 1

# Freshness is the reader's judgment per purpose. SERVE_TTL_S (fresher: serve without fetching)
# doubles as the per-account rate governor; STALE_OK_S is how long a reading is trusted for a
# switch decision.
STALE_OK_S = 300.0
# Covers the stagger, the bounded requests and queueing, so another surface cannot reclaim an
# account whose request is still in flight.
CLAIM_TTL_S = 90.0
# Deliberate staleness (failure backoff, a scheduler-chosen cadence) extends decision trust past
# STALE_OK_S, never past this.
TRUST_MAX_AGE_S = 3600.0
# A 429 throttles polling without moving the account's real windows, and use only rises within a
# window, so a reading kept through a 429 is a lower bound until its earliest window reset; this
# bounds that trust when no reset is known.
RATE_LIMIT_TRUST_MAX_AGE_S = 7200.0
# Failure backoff without a Retry-After: 30 s × 2^(n-1), capped.
BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 600.0
BACKOFF_MAX_SHIFT = 32
# An unexplained 401 (usage.AUTH_UNKNOWN): the waits before each retry while the same credential
# keeps getting one: 30 minutes, then 2 hours, then 6 hours. One more counts as a revoked login,
# which is not asked again until the credential changes.
AUTH_UNKNOWN_BACKOFF_S = (1800.0, 7200.0, 21600.0)
# The fields that describe the server's refusal of one credential, dropped with it.
_AUTH_FIELDS = ("lastErrorCode", "credentialFingerprint", "authFailures")
# A long Retry-After is honored with this margin (a retry exactly on the deadline was measured to
# re-block for another hour), bounded by RETRY_AFTER_FLOOR_CAP_S.
RETRY_AFTER_MARGIN_S = 900.0
RETRY_AFTER_FLOOR_CAP_S = 4500.0
# Delay between successive request launches in one pass, so accounts never burst the endpoint
# from one address in the same instant.
FETCH_STAGGER_S = 0.25

_logger = logging.getLogger("codex-swap")


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _code(value: object) -> str | None:
    """A stored server code, when it is an identifier (usage.ERROR_CODE): never other text."""
    return value if isinstance(value, str) and ERROR_CODE.fullmatch(value) else None


def _auth_kind(kind: object) -> str | None:
    """``kind`` when it is the server's refusal of a saved login (usage.AUTH_KINDS), else None. The one
    test every reader of a refusal goes through: trust, the decision value and the request stop."""
    return kind if isinstance(kind, str) and kind in AUTH_KINDS else None


def credential_fingerprint(account: Mapping[str, Any]) -> str:
    """A short hash of the saved credential a usage request is made with (the row's access and refresh
    tokens), to tell one credential from the next: a sign-in or a router's refresh replaces it. Never
    the tokens themselves."""
    tokens = [account.get(field) if isinstance(account.get(field), str) else ""
              for field in ("accessToken", "refreshToken")]
    return hashlib.sha256(json.dumps(tokens).encode("utf-8")).hexdigest()[:16]


def _same_credential(row: Mapping[str, Any], fingerprint: str | None) -> bool:
    """Whether a stored refusal was for the credential ``fingerprint`` names. A reader with no pool row
    to compare (``fingerprint`` None) takes it that it was."""
    return fingerprint is None or row.get("credentialFingerprint") == fingerprint


def _standing_refusal(row: Mapping[str, Any], fingerprint: str | None) -> str | None:
    """The row's refusal of the saved login while it still describes that credential, else None."""
    kind = _auth_kind(row.get("lastError"))
    return kind if kind is not None and _same_credential(row, fingerprint) else None


def _reset_failures(row: dict) -> None:
    """Drop a row's failure state: the kind, the count, the wait and a refusal's fields (its code,
    credential and count)."""
    row.update(lastError=None, consecutiveFailures=0, backoffUntil=None)
    for field in _AUTH_FIELDS:
        row.pop(field, None)


# Readings as stored


def _window_to_json(window: Window) -> dict[str, Any]:
    data: dict[str, Any] = {"usedPercent": window.used_percent}
    if window.reset_at_ms is not None:
        data["resetAtMs"] = window.reset_at_ms
    if window.length_seconds is not None:
        data["lengthSeconds"] = window.length_seconds
    return data


def _window_from_json(data: object) -> Window | None:
    if not isinstance(data, dict):
        return None
    used = _num(data.get("usedPercent"))
    if used is None:
        return None
    length = _num(data.get("lengthSeconds"))
    return Window(used, _num(data.get("resetAtMs")), length if length and length > 0 else None)


def reading_to_json(quota: Quota) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if quota.five_hour is not None:
        data["fiveHour"] = _window_to_json(quota.five_hour)
    if quota.weekly is not None:
        data["weekly"] = _window_to_json(quota.weekly)
    if quota.plan_type:
        data["planType"] = quota.plan_type
    return data


def reading_from_json(data: object, fetched_at: float) -> Quota | None:
    if not isinstance(data, dict):
        return None
    plan = data.get("planType")
    return Quota(observed_at=fetched_at * 1000, five_hour=_window_from_json(data.get("fiveHour")),
                 weekly=_window_from_json(data.get("weekly")), plan_type=plan if isinstance(plan, str) and plan else None)


# The read model


@dataclass(frozen=True)
class UsageEntry:
    """One account's usage state at read time. ``sentinel`` is the collector's live overlay (why no
    request may be made; never stored); ``age_s`` and ``trust_extended`` are computed per read."""

    sentinel: str | None = None
    last_good: Quota | None = None
    fetched_at: float | None = None
    age_s: float | None = None
    last_attempt_at: float | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    backoff_until: float | None = None
    next_poll_at: float | None = None
    poll_interval_s: float | None = None
    # When the endpoint last answered 429. Kept across later successes: the planner floors the
    # cadence until RECENT_429_WINDOW_S has passed.
    last_429_at: float | None = None
    trust_extended: bool = False
    claim_until: float | None = None
    # Until when a reading adopted from another machine (``coswap import-usage --hold``) keeps every
    # collector off this account.
    held_until: float | None = None
    # The code the server's error body named for the last failure (an identifier only), if any.
    error_code: str | None = None

    @property
    def plan_type(self) -> str | None:
        return self.last_good.plan_type if self.last_good is not None else None

    @property
    def auth_failure(self) -> str | None:
        """The usage endpoint's refusal of this account's saved login (one of usage.AUTH_KINDS) while it
        stands. ``UsageStore.entries`` leaves out a refusal of a credential the account no longer has."""
        return _auth_kind(self.last_error)

    def fresh(self, now: float, ttl: float = SERVE_TTL_S) -> bool:
        return self.fetched_at is not None and now - self.fetched_at <= ttl

    def in_backoff(self, now: float) -> bool:
        return self.backoff_until is not None and now < self.backoff_until

    def recent_429(self, now: float) -> bool:
        """Whether the post-429 cadence still applies. Measured from when the 429's backoff lifts
        (not the 429 itself), so the first success after an hour-long block still counts it."""
        if self.last_429_at is None:
            return False
        anchor = self.last_429_at
        if self.last_error == "http-429" and self.backoff_until is not None and self.backoff_until > anchor:
            anchor = self.backoff_until
        return now < anchor + RECENT_429_WINDOW_S

    def claimed(self, now: float) -> bool:
        return self.claim_until is not None and now < self.claim_until

    def held(self, now: float) -> bool:
        """Whether an adopted reading's hold still keeps collectors off."""
        return self.held_until is not None and now < self.held_until

    def decision_value(self) -> Quota | str | None:
        """What a switch decision runs on: the sentinel, else a standing refusal of the saved login (a
        sentinel too: no reading of a refused login is trusted, however recent), else the last good
        reading while it is recent enough to trust (STALE_OK_S, or ``trust_extended``), else None
        (unknown)."""
        if self.sentinel is not None:
            return self.sentinel
        if self.auth_failure is not None:
            return self.auth_failure
        if self.last_good is not None and self.age_s is not None and (self.age_s <= STALE_OK_S or self.trust_extended):
            return self.last_good
        return None

    def display_quota(self, now: float) -> Quota | None:
        """What a card shows: the last good reading, marked stale (``unavailable``) while the account
        cannot be read or its last request failed; ``unavailable`` alone when there is no reading."""
        failing = self.sentinel is not None or self.consecutive_failures > 0
        if self.last_good is not None:
            return replace(self.last_good, unavailable=True) if failing else self.last_good
        if failing:
            return Quota(observed_at=(self.last_attempt_at or now) * 1000, unavailable=True)
        return None


def with_sentinel(entry: UsageEntry, sentinel: str | None) -> UsageEntry:
    return entry if sentinel is None else replace(entry, sentinel=sentinel)


# The failure kinds this code writes to a row's lastError: usage.classify_error's (an HTTP status as
# "http-<code>"), usage.classify_auth's refusals of a saved login, and the auto-switch engine's refresh
# failures (autoswitch_pool._REFRESH_OUTCOMES).
FAILURE_KINDS = frozenset({"timeout", "tls-cert", "network", "bad-response", "identity-mismatch",
                           "invalid_grant", "lease-orphaned", "codex-login", "lease-busy",
                           "refresh-failed"}) | AUTH_KINDS
_HTTP_KIND = re.compile(r"http-[0-9]{3}")


def failure_kind(value: object) -> str | None:
    """A stored ``lastError`` when it is one of the kinds this code writes, else None.

    The file is read as any process left it, so a screen shows only a known kind: never a message,
    a URL, a token or other text. classify_error's last resort, an exception's class name, is
    dropped too: it names an unexpected error, not a usage failure the user can act on."""
    if isinstance(value, str) and (value in FAILURE_KINDS or _HTTP_KIND.fullmatch(value)):
        return value
    return None


def _plan_oversleeps_interval(next_poll_at: float | None, poll_interval_s: float | None, now: float) -> bool:
    """Whether a deadline is further away than the bounded planner can produce."""
    if next_poll_at is None:
        return False
    interval = max(poll_interval_s or EXHAUSTED_INTERVAL_S, EXHAUSTED_INTERVAL_S)
    return next_poll_at > now + interval * (1.0 + JITTER_FRAC) + RESET_SLACK_S


def plan_oversleeps_interval(entry: UsageEntry, now: float) -> bool:
    return _plan_oversleeps_interval(entry.next_poll_at, entry.poll_interval_s, now)


def due_candidate(candidates: list[str], entries: Mapping[str, UsageEntry], now: float) -> str | None:
    """The due candidate least recently attempted or measured (the auto engine's one alternate per
    tick), or None. Due: past its plan, not in backoff, not held and not readable only as a sentinel."""
    due: list[tuple[float, str]] = []
    for account_key in candidates:
        entry = entries.get(account_key)
        if entry is None:
            due.append((0.0, account_key))
            continue
        if entry.sentinel is not None or entry.in_backoff(now) or entry.held(now):
            continue
        if entry.next_poll_at is not None and now < entry.next_poll_at and not plan_oversleeps_interval(entry, now):
            continue
        due.append((max(entry.fetched_at or 0.0, entry.last_attempt_at or 0.0), account_key))
    return min(due)[1] if due else None


def _earliest_reset(last_good: Quota | None) -> float | None:
    resets = [reset for _, _, reset in relevant_windows(last_good) if reset is not None]
    return min(resets) if resets else None


def _rate_limited_trust_ok(last_good: Quota | None, age_s: float | None, now: float) -> bool:
    """Whether a reading kept through a 429 is still trusted: until its earliest window reset and
    at most RATE_LIMIT_TRUST_MAX_AGE_S after it was taken."""
    if age_s is None:
        return False
    ceiling = now + (RATE_LIMIT_TRUST_MAX_AGE_S - age_s)
    soonest = _earliest_reset(last_good)
    return now < (min(soonest, ceiling) if soonest is not None else ceiling)


def failure_backoff_s(consecutive_failures: int, retry_after_s: float | None, *, rate_limited: bool = True) -> float:
    """Seconds to wait after a failed request (Claude Swap's _failure_backoff_s, unchanged).

    Without Retry-After: 30 s × 2^(n-1) up to 600 s. ``Retry-After: 0`` on a 429 is the saturated
    budget: wait at least EDGE_BACKOFF_S. A longer ask than the cap on a 429 gets
    RETRY_AFTER_MARGIN_S on top. Every ask is bounded by the trust its own arm relies on
    (RETRY_AFTER_FLOOR_CAP_S for a 429, TRUST_MAX_AGE_S otherwise), and the wait is never shorter
    than the curve.
    """
    computed = min(BACKOFF_BASE_S * (2 ** min(max(0, consecutive_failures - 1), BACKOFF_MAX_SHIFT)), BACKOFF_CAP_S)
    if retry_after_s is None:
        return computed
    if retry_after_s == 0:
        return computed if not rate_limited else min(max(computed, EDGE_BACKOFF_S), BACKOFF_CAP_S)
    asked = retry_after_s
    if retry_after_s > BACKOFF_CAP_S and rate_limited:
        asked = retry_after_s + RETRY_AFTER_MARGIN_S
    asked = min(asked, RETRY_AFTER_FLOOR_CAP_S if rate_limited else TRUST_MAX_AGE_S)
    return max(asked, computed)


def _refusal(row: dict, kind: str, fingerprint: str | None, now: float) -> tuple[str, float | None]:
    """Record on ``row`` that the server refused the credential ``fingerprint`` names; returns the kind
    to store and until when no request may go out (None for a definitive refusal: no time lifts it,
    only a new credential does). An unexplained 401 waits AUTH_UNKNOWN_BACKOFF_S[n - 1] after the
    n-th in a row for one credential; the one after the last wait counts as a revoked login."""
    strikes = row.pop("authFailures", None)
    strikes = strikes if isinstance(strikes, int) and not isinstance(strikes, bool) and strikes > 0 else 0
    if fingerprint is not None:
        row["credentialFingerprint"] = fingerprint
    if kind != AUTH_UNKNOWN:
        return kind, None
    if strikes >= len(AUTH_UNKNOWN_BACKOFF_S):
        return AUTH_REVOKED, None
    row["authFailures"] = strikes + 1
    return kind, now + AUTH_UNKNOWN_BACKOFF_S[strikes]


def _store_code(row: dict, code: str | None) -> None:
    """Keep the server's code beside the failure kind (an identifier only), or drop an earlier one."""
    if _code(code) is not None:
        row["lastErrorCode"] = code
    else:
        row.pop("lastErrorCode", None)


def _row_eligible(row: Mapping[str, Any], now: float, respect_plans: bool, repair_overslept: bool = False,
                  fingerprint: str | None = None) -> bool:
    """Whether a stored row may be fetched now, evaluated under the lock.

    ``respect_plans`` (on-demand surfaces): stale (older than SERVE_TTL_S) and due (past its plan,
    or no plan yet, or an impossible plan with ``repair_overslept``). Otherwise (the engine, and an
    explicit refresh): due or stale. A definitive refusal of the saved login (AUTH_STOP_KINDS) while
    the row holds the credential ``fingerprint`` names, backoff, an adopted reading's hold and a live
    claim always win. A refusal of an earlier credential no longer holds the account back.
    """
    refusal = _standing_refusal(row, fingerprint)
    if refusal in AUTH_STOP_KINDS:
        return False
    backoff_until = _num(row.get("backoffUntil"))
    if refusal is None and _auth_kind(row.get("lastError")) is not None:
        backoff_until = None  # The wait was for a credential the account no longer has.
    if backoff_until is not None and now < backoff_until:
        return False
    held_until = _num(row.get("heldUntil"))
    if held_until is not None and now < held_until:
        return False
    claim_until = _num(row.get("claimUntil"))
    if claim_until is not None and now < claim_until:
        return False
    fetched_at = _num(row.get("fetchedAt"))
    stale = fetched_at is None or now - fetched_at > SERVE_TTL_S
    next_poll_at = _num(row.get("nextPollAt"))
    poll_due = next_poll_at is not None and now >= next_poll_at
    overslept = repair_overslept and _plan_oversleeps_interval(next_poll_at, _num(row.get("pollIntervalS")), now)
    if respect_plans:
        return stale and (poll_due or next_poll_at is None or overslept)
    if repair_overslept:
        return poll_due or (stale and (next_poll_at is None or overslept))
    return poll_due or stale


class UsageStore:
    """``cache/usage.json``. Every write is read-modify-write under ``cache/.usage.lock``; reads take
    no lock (writes are atomic replaces)."""

    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time,
                 lock_timeout: float = 10.0) -> None:
        self.path = path or data_paths.usage_cache_path()
        self._lock_path = self.path.parent / ".usage.lock"
        self.clock = clock
        self.lock_timeout = lock_timeout

    def _lock(self) -> FileLock:
        return FileLock(self._lock_path, timeout=self.lock_timeout)

    def _read_rows(self) -> dict[str, dict]:
        try:
            raw = json.loads(read_text_with_retry(self.path))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
            return {}  # A future schema: start empty rather than misread it.
        rows = raw.get("accounts")
        return {k: v for k, v in rows.items() if isinstance(v, dict)} if isinstance(rows, dict) else {}

    def _write_rows(self, rows: dict[str, dict]) -> None:
        atomic_write_json(self.path, {"schemaVersion": SCHEMA_VERSION, "accounts": rows})

    def entries(self, keys: Iterable[str], fingerprints: Mapping[str, str] | None = None) -> dict[str, UsageEntry]:
        """The stored state of each account (an empty entry when nothing is stored). ``fingerprints``
        (account key -> ``credential_fingerprint`` of its saved row) leaves out a refusal of a
        credential the account no longer has, with its count and its wait; without it, a stored
        refusal stands."""
        now = self.clock()
        rows = self._read_rows()
        result: dict[str, UsageEntry] = {}
        for account_key in keys:
            row = rows.get(account_key)
            if row is None:
                result[account_key] = UsageEntry()
                continue
            fetched_at = _num(row.get("fetchedAt"))
            last_good = reading_from_json(row.get("lastGood"), fetched_at) if fetched_at is not None else None
            age_s = now - fetched_at if fetched_at is not None else None
            failures = row.get("consecutiveFailures")
            failures = failures if isinstance(failures, int) and not isinstance(failures, bool) and failures > 0 else 0
            next_poll_at = _num(row.get("nextPollAt"))
            claim_until = _num(row.get("claimUntil"))
            held_until = _num(row.get("heldUntil"))
            last_error = row.get("lastError") if isinstance(row.get("lastError"), str) else None
            backoff_until = _num(row.get("backoffUntil"))
            error_code = _code(row.get("lastErrorCode"))
            fingerprint = fingerprints.get(account_key) if fingerprints is not None else None
            if _auth_kind(last_error) is not None and _standing_refusal(row, fingerprint) is None:
                # A sign-in or a refresh replaced the refused credential: nothing is known against
                # the new one yet.
                failures, last_error, backoff_until, error_code = 0, None, None, None
            if last_error == "http-429":
                within_ceiling = _rate_limited_trust_ok(last_good, age_s, now)
            else:
                within_ceiling = age_s is not None and age_s <= TRUST_MAX_AGE_S
            # Staleness the server or the scheduler chose keeps decisions on the last reading. A
            # live claim does too: another collector's result is in flight. So does a live hold:
            # another machine polls this account and hands its readings over. Never a reading of a
            # login the server refused: it may never move again.
            trust_extended = _auth_kind(last_error) is None and within_ceiling and (
                failures > 0 or (next_poll_at is not None and now < next_poll_at)
                or (claim_until is not None and now < claim_until)
                or (held_until is not None and now < held_until))
            result[account_key] = UsageEntry(
                last_good=last_good, fetched_at=fetched_at, age_s=age_s, last_attempt_at=_num(row.get("lastAttemptAt")),
                consecutive_failures=failures, last_error=last_error, backoff_until=backoff_until,
                next_poll_at=next_poll_at, poll_interval_s=_num(row.get("pollIntervalS")),
                last_429_at=_num(row.get("last429At")), trust_extended=trust_extended, claim_until=claim_until,
                held_until=held_until, error_code=error_code)
        return result

    def _mutate(self, keys: Iterable[str], mutator: Callable[[str, dict], None]) -> None:
        with self._lock():
            rows = self._read_rows()
            for account_key in keys:
                mutator(account_key, rows.setdefault(account_key, {}))
            self._write_rows(rows)

    def reserve(self, keys: Iterable[str], *, respect_plans: bool, repair_overslept: bool = False,
                fingerprints: Mapping[str, str] | None = None) -> dict[str, str]:
        """Win the right to fetch: re-check eligibility and stamp a bounded claim in one locked pass.
        ``fingerprints`` (account key -> ``credential_fingerprint``) names the credential each request
        would use: one the server refused for good is never claimed. Returns account key → claim id.
        Writes nothing when nothing is eligible."""
        keys = list(keys)
        if not keys:
            return {}
        now = self.clock()
        won: dict[str, str] = {}
        with self._lock():
            rows = self._read_rows()
            for account_key in keys:
                row = rows.get(account_key)
                fingerprint = fingerprints.get(account_key) if fingerprints is not None else None
                if row is not None and not _row_eligible(row, now, respect_plans, repair_overslept, fingerprint):
                    continue
                row = rows.setdefault(account_key, {})
                claim_id = uuid.uuid4().hex
                row.update(lastAttemptAt=now, claimId=claim_id, claimUntil=now + CLAIM_TTL_S)
                won[account_key] = claim_id
            if won:
                self._write_rows(rows)
        return won

    def record(self, outcomes: Mapping[str, FetchOutcome], claims: Mapping[str, str],
               plans: Mapping[str, tuple[float, float]] | None = None,
               fingerprints: Mapping[str, str] | None = None) -> set[str]:
        """Merge outcomes fenced by the claims that produced them; a late writer whose claim was
        replaced is ignored. A reading resets the failure fields and stores its plan in the same
        write; a failure never touches the last reading; a skipped request only releases its claim.
        A refusal of the saved login is stored with the credential it refused (``fingerprints``:
        account key -> ``credential_fingerprint`` of the row the request used) and outlives a
        transient failure of the same credential. Returns the accepted keys."""
        if not outcomes:
            return set()
        now = self.clock()
        accepted: set[str] = set()
        with self._lock():
            rows = self._read_rows()
            for account_key, outcome in outcomes.items():
                row = rows.get(account_key)
                if row is None or claims.get(account_key) is None or row.get("claimId") != claims[account_key]:
                    continue
                accepted.add(account_key)
                row["claimId"] = None
                row["claimUntil"] = 0.0
                if outcome.skipped is not None:
                    continue
                row["lastAttemptAt"] = now
                if outcome.quota is not None:
                    row["lastGood"] = reading_to_json(outcome.quota)
                    row["fetchedAt"] = now
                    plan = (plans or {}).get(account_key)
                    if plan is not None:
                        row["nextPollAt"], row["pollIntervalS"] = plan
                    row["consecutiveFailures"] = 0
                    row["lastError"] = None
                    row["backoffUntil"] = None
                    for field in _AUTH_FIELDS:
                        row.pop(field, None)
                else:
                    fingerprint = fingerprints.get(account_key) if fingerprints is not None else None
                    if _auth_kind(row.get("lastError")) is not None and _standing_refusal(row, fingerprint) is None:
                        _reset_failures(row)  # This request used a credential that replaced the refused one.
                    failures = int(_num(row.get("consecutiveFailures")) or 0) + 1
                    row["consecutiveFailures"] = failures
                    rate_limited = outcome.error == "http-429"
                    if rate_limited:
                        row["last429At"] = now
                    if _auth_kind(outcome.error) is not None:
                        row["lastError"], row["backoffUntil"] = _refusal(row, outcome.error, fingerprint, now)
                        _store_code(row, outcome.code)
                    else:
                        row["backoffUntil"] = now + failure_backoff_s(failures, outcome.retry_after_s,
                                                                      rate_limited=rate_limited)
                        if _auth_kind(row.get("lastError")) is None:
                            # A refusal of this credential outlives a timeout or a 5xx: it is still
                            # what the account waits on.
                            row["lastError"] = outcome.error
                            _store_code(row, outcome.code)
            if accepted:
                self._write_rows(rows)
        return accepted

    def set_poll_plan(self, plans: Mapping[str, tuple[float | None, float | None]]) -> None:
        """Store a scheduler's ``(nextPollAt, pollIntervalS)`` per account."""
        if not plans:
            return

        def apply(account_key: str, row: dict) -> None:
            row["nextPollAt"], row["pollIntervalS"] = plans[account_key]

        self._mutate(plans.keys(), apply)

    def adopt(self, readings: Mapping[str, tuple[Quota, float]], hold_s: float | None = None) -> set[str]:
        """Merge readings another machine took for the same accounts (Claude Swap's
        ``UsageStore.adopt``, for ``coswap import-usage``).

        ``readings`` maps account key -> ``(reading, age_s)``: how old the reading was when it was
        handed over, so the two machines' clocks never have to agree (``fetchedAt`` becomes
        ``now - age_s`` on this store's clock). A reading replaces ``lastGood`` only when it is
        newer than the stored one, so a reading this machine took itself is never downgraded; it
        keeps the stored plan when it names none. Fetch state (failures, backoff, the poll plan, a
        claim) describes this machine's own requests and is left alone.

        ``hold_s`` > 0 stamps ``heldUntil``: no collector fetches the account before then, and its
        reading stays trusted for decisions meanwhile. A hold never runs past the stored reading's
        earliest window reset, nor past ``TRUST_MAX_AGE_S`` after it was taken. The latest hold
        replaces an earlier one, so 0 lifts it; ``None`` leaves it as it is. Returns the keys whose
        reading was replaced.
        """
        if not readings:
            return set()
        now = self.clock()
        adopted: set[str] = set()

        def apply(account_key: str, row: dict) -> None:
            reading, age_s = readings[account_key]
            fetched_at = now - max(0.0, age_s)
            stored = _num(row.get("fetchedAt"))
            if stored is None or fetched_at > stored:
                if reading.plan_type is None:
                    previous = reading_from_json(row.get("lastGood"), fetched_at)
                    reading = replace(reading, plan_type=previous.plan_type if previous else None)
                row["lastGood"] = reading_to_json(reading)
                row["fetchedAt"] = stored = fetched_at
                adopted.add(account_key)
            if hold_s is None:
                return
            held_until = min(now + hold_s, stored + TRUST_MAX_AGE_S)
            reset_at = _earliest_reset(reading_from_json(row.get("lastGood"), stored))
            if reset_at is not None:
                held_until = min(held_until, reset_at)
            if held_until > now:
                row["heldUntil"] = held_until
            else:
                row.pop("heldUntil", None)

        self._mutate(readings.keys(), apply)
        return adopted

    def clear_failures(self, keys: Iterable[str]) -> None:
        """Make accounts whose saved login was just replaced fetch-eligible again (Claude Swap's
        ``clear_dead_token``, for ``coswap import``): the failure count, error, backoff and claim
        described the old credential. Accounts with nothing stored are left so."""
        keys = list(keys)
        if not keys:
            return
        with self._lock():
            rows = self._read_rows()
            found = [rows[account_key] for account_key in keys if account_key in rows and any(
                rows[account_key].get(field) for field in ("claimId", "consecutiveFailures", "lastError", "backoffUntil",
                                                           *_AUTH_FIELDS))]
            for row in found:
                row.update(claimId=None, claimUntil=0.0)
                _reset_failures(row)
            if found:
                self._write_rows(rows)


def _log_failure(slot: int, outcome: FetchOutcome) -> None:
    """One warning per failed request: the slot, the error kind and the server's code, never the email,
    a token or the response body."""
    cause = outcome.error or ""
    if _code(outcome.code) is not None:
        cause += f" ({outcome.code})"
    if outcome.retry_after_s is not None:
        cause += f", retry-after {outcome.retry_after_s:.0f}s"
    if outcome.error == "http-429":
        cause += " (usage-endpoint budget reached; backing off)"
    _logger.warning("Usage fetch failed for account #%d: %s", slot, cause)


def collect_usage(store: UsageStore, accounts: Sequence[Mapping[str, Any]], cancel: threading.Event, *,
                  force: bool = False, active_key: str | None = None, threshold: float = 90.0,
                  weekly_threshold: float | None = None, fetch: Callable[..., dict[str, FetchOutcome]] | None = None,
                  on_fetch: Callable[[], None] | None = None, stagger: float = FETCH_STAGGER_S,
                  rng: Callable[[], float] = random.random,
                  only: Collection[str] | None = None, scheduled: bool | None = None) -> dict[str, UsageEntry]:
    """One collection pass over the pool's accounts: serve what is fresh, fetch only what is due.

    Accounts whose credential allows no request are never claimed or written; they read as their
    sentinel over the stored reading. Without ``force`` (every surface's normal pass) an account is
    fetched only when its reading is older than SERVE_TTL_S and its plan is due; with ``force``
    (the dashboard's ``f``) a reading older than SERVE_TTL_S is fetched even before its plan.
    Backoff, 429 holds and another process's claim always win. ``on_fetch`` runs once, just
    before the first request of the pass. A cancelled pass releases the claims it did not use.
    ``only`` limits the accounts that may be fetched (``status`` reads just the selected one); the
    others are still returned as stored, and slot numbers in the log stay the pool's.

    An account held for another machine's readings (``adopt``) is never fetched, and its expired
    token is no sentinel while the hold lasts: the held reading is what it waits on.

    An account whose saved credential the server refused for good (AUTH_STOP_KINDS) is never
    fetched until the pool row holds another credential, and reads as that refusal: a sentinel,
    ahead of an expired token. Every surface's pass and the engine's reads come through here, so the
    stop, the waits of an unexplained 401 and the resumption hold for all of them.

    ``scheduled`` (the auto-switch engine, which always passes ``only``) is Claude Swap's explicit
    fetch set: plans do not hold a stale reading back, so a due plan beats the serve TTL (urgent
    cadence); ``scheduled=True`` keeps a valid future plan and repairs only an impossible one,
    ``False`` (escalation) fetches every stale account in ``only``.
    """
    slots = {key(ref(account)): (slot, account) for slot, account in enumerate(accounts, start=1)}
    fingerprints = {account_key: credential_fingerprint(account) for account_key, (_, account) in slots.items()}
    now_ms = store.clock() * 1000
    sentinels = {account_key: reason for account_key, (_, account) in slots.items()
                 if (reason := request_blocker(account, now_ms)) is not None}
    requested = [account_key for account_key in slots
                 if account_key not in sentinels and (only is None or account_key in only)]
    claims: dict[str, str] = {}
    if requested and not cancel.is_set():
        if scheduled is None:
            claims = store.reserve(requested, respect_plans=not force, repair_overslept=not force,
                                   fingerprints=fingerprints)
        else:
            claims = store.reserve(requested, respect_plans=False, repair_overslept=scheduled,
                                   fingerprints=fingerprints)
    if claims:
        if on_fetch is not None:
            on_fetch()
        before = store.entries(claims)
        try:
            found = (fetch or fetch_outcomes)([slots[account_key][1] for account_key in claims], cancel, stagger=stagger)
        except BaseException:
            store.record({account_key: FetchOutcome(skipped="failed") for account_key in claims}, claims)
            raise
        outcomes = {account_key: found.get(account_key) or FetchOutcome(skipped="cancelled") for account_key in claims}
        now = store.clock()
        plans = {}
        for account_key, outcome in outcomes.items():
            prior = before[account_key]
            if outcome.quota is not None:
                plans[account_key] = plan_after_fetch(
                    prev_interval_s=prior.poll_interval_s, prev_quota=prior.last_good, new_quota=outcome.quota,
                    is_active=account_key == active_key, threshold=threshold, weekly_threshold=weekly_threshold,
                    recent_429=prior.recent_429(now), now=now, rng=rng)
                _logger.debug("Usage read for account #%d; next in %.0fs", slots[account_key][0],
                              plans[account_key][0] - now)
            elif outcome.error is not None:
                _log_failure(slots[account_key][0], outcome)
        store.record(outcomes, claims, plans, fingerprints)
    entries = store.entries(slots, fingerprints)
    now = store.clock()
    for account_key, entry in entries.items():
        if sentinels.get(account_key) == "token-expired" and entry.held(now):
            # Held for another machine's readings (Claude Swap's collector skips the expiry for a
            # held account): that reading, not this token's refresh, is what the account waits on,
            # so it stays the decision value. The token is refreshed once the hold lapses.
            del sentinels[account_key]
        refusal = entry.auth_failure
        if refusal in AUTH_STOP_KINDS and sentinels.get(account_key) in (None, "token-expired"):
            # No request goes out until the credential changes, and the server's refusal says more
            # than the token's age. A disabled account or a pool that already says sign-in keeps its
            # own reason.
            sentinels[account_key] = refusal
    return {account_key: with_sentinel(entries[account_key], sentinels.get(account_key)) for account_key in slots}


def replan_new_active(store: UsageStore, account_key: str) -> None:
    """Pull a newly selected account's poll plan to the active floor (Claude Swap's
    _replan_new_active). Its stored plan was computed while it was an idle candidate and may wait up
    to ten minutes. The deadline anchors on the last reading (an old one comes due at once; a
    never-read account keeps no plan) and only ever moves earlier. Best-effort: the switch has
    already committed."""
    from .poll_policy import MIN_INTERVAL_S
    try:
        entry = store.entries([account_key])[account_key]
        if entry.fetched_at is None:
            return
        next_poll = max(store.clock(), entry.fetched_at + MIN_INTERVAL_S)
        if entry.next_poll_at is not None and entry.next_poll_at <= next_poll:
            return
        store.set_poll_plan({account_key: (next_poll, MIN_INTERVAL_S)})
    except Exception as error:  # noqa: BLE001 - never turn a committed switch into a failure
        _logger.warning("Post-switch poll re-plan failed (switch itself succeeded): %s", type(error).__name__)


def merge_quota(live: Quota | None, cached: Quota | None) -> Quota | None:
    """The newer of a live reading and codex-multi-auth's cached quota (live on a tie). A live miss
    with no windows keeps the cached reading, marked stale. The cached quota can be newer:
    codex-multi-auth refreshes it while it routes."""
    if live is not None and live.unavailable and not live.five_hour and not live.weekly and cached is not None:
        return replace(cached, unavailable=True)
    if live is None:
        return cached
    if (cached is not None and not cached.unavailable and (cached.five_hour or cached.weekly)
            and cached.observed_at > live.observed_at):
        return cached
    return live
