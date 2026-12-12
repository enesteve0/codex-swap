"""Auto-switch engine: watch usage, move the pin before an account hits its limit.

Ported from Claude Swap's autoswitch.py (realiti4/claude-swap, MIT), for Codex's five-hour and
weekly windows. ``AutoSwitchEngine`` is UI-agnostic: no printing, no argparse, no TUI imports. It
evaluates a threshold policy each :meth:`~AutoSwitchEngine.tick` and reports everything through
typed events handed to an ``on_event`` callback; the CLI renders them as human lines or JSONL, and
the dashboard and the menu bar consume the same stream.

Policy in one paragraph: when one of the active account's windows reaches its own switch line
(its effective threshold: the per-account override from accounts.json, else
``autoswitch.threshold``; or ``autoswitch.weeklyThreshold`` for the weekly window once that is set),
switch to the candidate with the most headroom measured against its own lines (``lines.py``).
Candidates must sit below every one of their lines and beat the active account by
``hysteresis_pct`` points, and a ``cooldown_seconds`` floor bounds the switch rate (bypassed only
when the active account is at its limit). Physical questions (exhausted, at its limit, when does
quota return) read the raw percentages. Before a live switch the target's token is freshened
(refreshed if it expires within 10 minutes); a target whose refresh token is dead is quarantined
instead. A live tick also refreshes an expired candidate before reading its usage, as Claude Swap's
collection does; the active account's token is left to the router that uses it (the idle-hold).
When the active account's usage is unreadable for ``unhealthy_ticks`` consecutive ticks, the engine
fails over to any healthy candidate.

The Codex equivalents (docs/ARCHITECTURE.md, "The auto-switch engine"):

- The active account is the selected one: the pin, or in automatic mode the router's codex cursor.
  A switch moves the pin (``model.mutate("autoswitch")``), which keeps the router's rate-limit
  markers, so candidates must be routable for a pin (``model.unroutable``), not only Ready, and a
  marker, cooldown or sign-in problem on the pinned active account is an at-limit trigger at once.
- Accounts are identities (``model.key``) in the state file; slot numbers appear only in events.
- A pin has no 429 fallback and Claude Swap has no automatic mode, so a live LOOP owns the pins it
  writes: ``autoswitch_state.json`` records the account, the engine's id, pid and heartbeat, and
  the mode before its first pin. When the loop stops it hands the pin back to automatic selection
  if that was the mode before (``restore-auto``); every command start recovers a dead owner's pin
  the same way (``recover_dead_owner``). ``--once`` never owns a pin.

Cooldown, quarantine and the ownership record persist in ``<data root>/autoswitch_state.json``,
mutated read-modify-write under ``.autoswitch_state.lock``. Lock order is always that lock first,
then the pool's.
"""
from __future__ import annotations

import enum
import json
import logging
import math
import os
import random
import threading
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, ClassVar

from . import data_paths, poll_policy, sessions
from .accounts_meta import AccountPolicy
from .autoswitch_pool import FRESHEN_BUFFER_MS, USAGE_TOKEN_EXPIRED, PoolSource, Restored, pin_key_of
from .backend import BackendError
from .fsutil import atomic_write_json, read_text_with_retry
from .json_output import SCHEMA_VERSION
from .lines import BindingWindow, binding_window, line_room, window_line
from .locking import FileLock, LockError
from .model import Quota, SelectionError
from .poll_policy import ESCALATION_MARGIN_PCT, RESET_SLACK_S, account_headroom, binding_pct, relevant_windows
from .pool import store
from .pool.lock import PoolLockError
from .settings import AutoSwitchSettings, log_unrecognized_keys
from .usage_store import UsageEntry, due_candidate, plan_oversleeps_interval

__all__ = [
    "AllExhaustedEvent", "AutoSwitchEngine", "AutoSwitchEvent", "EngineBusy", "ErrorEvent", "FRESHEN_BUFFER_MS",
    "NoSwitchEvent", "PollEvent", "QuarantineEvent", "RestoreEvent", "SleepEvent", "SwitchEvent", "ThresholdMap",
    "TickOutcome", "UnquarantineEvent", "engine_status", "owner_alive", "pct_label", "quarantined_logins",
    "recover_dead_owner", "release_quarantines",
]

STATE_FILENAME = "autoswitch_state.json"
STATE_SCHEMA_VERSION = 1
STATE_LOCK_NAME = ".autoswitch_state.lock"

_logger = logging.getLogger("codex-swap")

# Systemic freshen refusals, most actionable first (Claude Swap's _SYSTEMIC_MESSAGES). Codex has
# one: another process (codex-multi-auth's router, a `coswap run` router or another Codex Swap
# surface) holds this login's refresh lease. It clears itself; it is not network trouble.
_SYSTEMIC_MESSAGES = {
    "lease-busy": "another process is refreshing that login — retries next pass",
}
_SYSTEMIC_STATUSES = tuple(_SYSTEMIC_MESSAGES)

# Freshen statuses that quarantine the login until its credential changes (a new sign-in): a refresh
# token the token endpoint refused for good, one an interrupted refresh's lease locks for good, and
# one that is also Codex's own login, which only Codex refreshes. The last is no dead token.
_QUARANTINE_STATUSES = ("invalid_grant", "lease-orphaned", "codex-login")
CODEX_LOGIN_STATUS = "codex-login"

# USAGE_TOKEN_EXPIRED is the usage store's sentinel for an expired saved access token. On the
# active account it means no router has used the account lately (routers refresh a token when they
# use it): Claude Swap's idle-hold. A live tick refreshes any other account's expired token before
# reading its usage, so on a candidate it lasts only while that refresh cannot run or fails.

# Sleep caps around a known quota reset. Recheck at the exhausted-account poll cadence: quota can
# return before the reported reset, and a long sleep must not suppress the fetch that finds it.
MAX_SLEEP_S = poll_policy.EXHAUSTED_INTERVAL_S
NO_RESET_FALLBACK_S = 300.0

# Idle-hold cap (elapsed, not ticks): an expired token on the active account normally means nobody
# is using it, but a dead refresh token with an active user would look the same forever, so after
# this long the engine falls back to normal unhealthy counting.
IDLE_HOLD_MAX_S = 30 * 60.0

# Margin on the reset axis for the no-return bar's release: the account we left counts as
# recovered only once its binding reset has moved at least this much nearer.
RECOVERY_HYSTERESIS_S = 300.0

# How near a peer's binding reset must be for the failover release to trust it when the active's
# own reset reads unknown. A 5h window can be up to 5h from resetting, so 4h keeps most of a cycle.
RECOVERY_HORIZON_S = 4 * 3600.0

# Anti-flap margin when every account is over its own switch lines, as a RATIO, capped at
# SPENT_HEADROOM_PCT points (`_all_above_margin_met`).
HORIZON_HEADROOM_RATIO = 2.0

# A headroom edge smaller than this is noise (under two poll intervals of work). It caps the
# anti-flap margin above, and the no-return bar's release asks the account we left to have gained
# at least this much.
SPENT_HEADROOM_PCT = 3.0

# Codex: how long one tick may take beyond its sleep before a live owner's heartbeat reads stale
# (usage requests, refreshes of expired candidates and of the target, each a lease wait plus the
# request, lock waits). The heartbeat records the longest gap it may leave: the longest sleep plus
# this.
TICK_BUDGET_S = 600.0


def _all_above_margin_met(candidate_headroom: float, active_headroom: float) -> bool:
    """Does a candidate beat the active by enough to move, every account over its own lines?

    The margin is ``HORIZON_HEADROOM_RATIO`` times the active's headroom, capped at
    ``SPENT_HEADROOM_PCT`` points. Without a margin, active 5 pts and peer 6 ping-pong; with the
    ratio alone, an active holding 10 points refuses a peer holding 19. Both sides are RAW headroom
    (``100 - max pct``): past its lines an account's line headroom measures the policy, not the
    quota. The return leg is the no-return bar's call (`_no_return_account`).
    """
    required = min(active_headroom * HORIZON_HEADROOM_RATIO, active_headroom + SPENT_HEADROOM_PCT)
    return candidate_headroom >= required


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def pct_label(value: float) -> str:
    """A percentage for display, as configured: 85.555555 stays itself and 99.9 never becomes a
    lying "100". Displayed comparisons must format BOTH sides with this helper."""
    return f"{value:.10g}"


def _below_line_detail(binding: BindingWindow | None, active_headroom: float, threshold: float) -> str:
    """The below-threshold hold, quoting the comparison the engine made: the binding window's own
    pct against its own line ("7d 93% < 97%")."""
    if binding is None:
        return f"{pct_label(100.0 - active_headroom)}% < {pct_label(threshold)}%"
    return f"{binding.label} {pct_label(binding.pct)}% < {pct_label(binding.line)}%"


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AutoSwitchEvent:
    """Base event. ``to_json()`` payloads are additive: consumers must ignore unknown ``event``
    kinds and unknown fields."""

    kind: ClassVar[str] = "event"
    ts: str = field(default_factory=_now_iso, kw_only=True)

    def _fields(self) -> dict:
        return {}

    def to_json(self) -> dict:
        return {"schemaVersion": SCHEMA_VERSION, "event": self.kind, "ts": self.ts, **self._fields()}

    def human(self) -> str:  # pragma: no cover - overridden
        return self.kind


@dataclass(frozen=True)
class PollEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "poll"
    active: dict | None  # {"number": slot, "email": ...}, or None
    headroom: dict[str, float | None]  # slot number -> headroom pct (None = unknown)
    threshold: float
    # slot number -> last fetch-error cause ("http-429", "timeout", "auth-revoked", ...) for accounts
    # whose usage is unknown this tick or whose login the usage endpoint refused.
    fetch_errors: dict[str, str] = field(default_factory=dict)
    # slot number -> window label ("5h", "7d") -> utilization pct.
    windows: dict[str, dict[str, float]] = field(default_factory=dict)
    # The weekly window's switch line when one is configured; emitted only when set.
    weekly_threshold: float | None = None

    def _fields(self) -> dict:
        fields: dict[str, Any] = {"active": self.active, "headroomPct": self.headroom, "threshold": self.threshold}
        if self.fetch_errors:
            fields["fetchErrors"] = self.fetch_errors
        if self.windows:
            fields["windowsPct"] = self.windows
        if self.weekly_threshold is not None:
            fields["weeklyThreshold"] = self.weekly_threshold
        return fields

    def _describe(self, num: str) -> str:
        wins = self.windows.get(num)
        if wins:
            return " · ".join(f"{name} {pct:.0f}%" for name, pct in wins.items())
        h = self.headroom.get(num)
        if h is not None:
            return f"{100 - h:.0f}%"
        err = self.fetch_errors.get(num)
        return f"? ({err})" if err else "?"

    def human(self) -> str:
        if self.active is None:
            return "poll: no active account"
        num = self.active.get("number")
        h = self.headroom.get(str(num))
        line = self.threshold
        wins = self.windows.get(str(num))
        if wins:
            # Name the binding window and quote ITS line, the engine's own rule.
            binding = binding_window(((label, pct, None) for label, pct in wins.items()), self.threshold,
                                     self.weekly_threshold)
            assert binding is not None
            used = f"{binding.label} {binding.pct:.0f}% used"
            line = binding.line
        elif h is not None:
            used = f"{100 - h:.0f}% used"
        else:
            err = self.fetch_errors.get(str(num))
            used = f"usage unknown ({err})" if err else "usage unknown"
        others = ", ".join(f"#{n}: {self._describe(n)}" for n in self.headroom if n != str(num))
        tail = f" | others: {others}" if others else ""
        return f"Account-{num} ({self.active.get('email')}): {used} (switch at {pct_label(line)}%){tail}"


@dataclass(frozen=True)
class SwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "switch"
    trigger: str  # "proactive" | "at-limit" | "failover" | "consume-first" | "priority"
    from_ref: dict | None
    to_ref: dict | None
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def _fields(self) -> dict:
        return {"trigger": self.trigger, "from": self.from_ref, "to": self.to_ref, "warnings": self.warnings,
                "dryRun": self.dry_run}

    def human(self) -> str:
        src = f"Account-{self.from_ref.get('number')}" if self.from_ref else "(none)"
        dst = f"Account-{self.to_ref.get('number')} ({self.to_ref.get('email')})" if self.to_ref else "?"
        prefix = "[dry-run] would switch" if self.dry_run else "Switched"
        return f"{prefix} {src} -> {dst} ({self.trigger})"


@dataclass(frozen=True)
class NoSwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "no-switch"
    reason: str
    detail: str = ""

    def _fields(self) -> dict:
        return {"reason": self.reason, "detail": self.detail}

    def human(self) -> str:
        return f"no switch: {self.reason}" + (f" ({self.detail})" if self.detail else "")


@dataclass(frozen=True)
class QuarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-quarantined"
    number: str
    email: str
    reason: str

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        return (f"Account-{self.number} ({self.email}) quarantined: {self.reason}. "
                f"Sign in again with 'coswap add {self.number}' to recover.")


@dataclass(frozen=True)
class UnquarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-unquarantined"
    number: str
    email: str
    reason: str = "credentials-replaced"

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        return f"Account-{self.number} ({self.email}) back in rotation ({self.reason})"


@dataclass(frozen=True)
class AllExhaustedEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "all-exhausted"
    earliest_reset_at: str | None

    def _fields(self) -> dict:
        return {"earliestResetAt": self.earliest_reset_at}

    def human(self) -> str:
        if self.earliest_reset_at:
            return f"all accounts exhausted; earliest reset {self.earliest_reset_at}"
        return "all accounts exhausted; no reset time known"


@dataclass(frozen=True)
class SleepEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "sleep"
    seconds: float
    until: str

    def _fields(self) -> dict:
        return {"seconds": round(self.seconds, 1), "until": self.until}

    def human(self) -> str:
        return f"sleeping {self.seconds / 60:.0f}m (until {self.until})"


@dataclass(frozen=True)
class ErrorEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "error"
    message: str
    transient: bool = True

    def _fields(self) -> dict:
        return {"message": self.message, "transient": self.transient}

    def human(self) -> str:
        return f"error: {self.message}" + (" (will retry)" if self.transient else "")


@dataclass(frozen=True)
class RestoreEvent(AutoSwitchEvent):
    """Codex-only: a stopping live engine handed its pin back to automatic selection, which resumes
    at ``account`` (the account the engine last chose)."""

    kind: ClassVar[str] = "automatic-restored"
    account: dict

    def _fields(self) -> dict:
        return {"account": self.account}

    def human(self) -> str:
        return (f"Automatic selection restored; the router resumes at Account-{self.account.get('number')} "
                f"({self.account.get('email')})")


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class TickOutcome(enum.Enum):
    """Outcome of one evaluation tick; values double as --once exit codes."""

    SWITCHED = 0
    ERROR = 1
    NO_ACTION = 2
    BLOCKED = 3  # wanted to switch but no viable target / all exhausted


class EngineBusy(BackendError):
    """Another live auto-switch loop owns the pins; only one may at a time."""


def _quota(value: object) -> Quota | None:
    return value if isinstance(value, Quota) else None


def _window_pcts(usage: object) -> dict[str, float]:
    """Ordered window label -> pct: "5h", then "7d"."""
    return {name: pct for name, pct, _ in relevant_windows(_quota(usage))}


_limiting_reset_ts = poll_policy.limiting_reset_ts


def _seven_day_reset_ts(usage: object, now: float) -> float | None:
    """Epoch of an account's weekly window reset, or None if unknown or already past.

    The consume-first strategy ranks by this: the weekly window is the perishable quota. A stale
    snapshot can carry a reset that has since elapsed; as a real instant it would sort the
    just-rolled-over account first, so past == unknown.
    """
    quota = _quota(usage)
    if quota is not None and quota.weekly is not None and quota.weekly.reset_at_ms is not None:
        ts = quota.weekly.reset_at_ms / 1000
        if ts > now:
            return ts
    return None


def _binding_recovery_ts(usage: object, now: float, *, threshold: float | None = None,
                         weekly_threshold: float | None = None, scale: float | None = None) -> float:
    """When this account's binding window comes back, as a sort key.

    The binding window is the one holding the account back (``lines.binding_window``); with one
    line it is the fullest window. Pick the binding window first, then ask for its reset. Returns
    ``inf`` when unknown or already past, so such accounts sort last.
    """
    windows = relevant_windows(_quota(usage))
    if not windows:
        return float("inf")
    if weekly_threshold is None:
        _label, _pct, resets_at = max(windows, key=lambda w: w[1])
    else:
        if threshold is None:
            raise ValueError("threshold is required alongside weekly_threshold")
        binding = binding_window(windows, threshold, weekly_threshold, scale=scale)
        assert binding is not None
        resets_at = binding.resets_at
    return resets_at if resets_at is not None and resets_at > now else float("inf")


class ThresholdMap(dict):
    """Effective switch threshold per account, total by construction: every account with a
    per-account override maps to it; every other account, including one not in the pool at all,
    reads the global ``autoswitch.threshold``."""

    def __init__(self, overrides: Mapping[str, float], default: float) -> None:
        super().__init__(overrides)
        self.default = default

    def __missing__(self, key: str) -> float:
        return self.default


def _every_candidate_above_threshold(candidates: Sequence[str], over: dict[str, bool | None]) -> bool:
    """Whether every measured candidate is at or over its own switch lines. An unmeasured candidate
    does not block the verdict, as long as at least one candidate was measured."""
    measured = [over.get(n) for n in candidates if over.get(n) is not None]
    if not measured:
        return False
    return all(measured)


def _every_account_above_threshold(candidates: Sequence[str], over: dict[str, bool | None],
                                   active_over: bool | None) -> bool:
    """Whether the active account AND every measured candidate are at or over their own lines: the
    state where "land somewhere healthy" has no answer. Requires the active's verdict."""
    if not active_over:
        return False
    return _every_candidate_above_threshold(candidates, over)


def _headroom_by_account(usage: Mapping[str, object]) -> dict[str, float | None]:
    return {num: account_headroom(_quota(value)) for num, value in usage.items()}


# Ownership records of live engines in this process, by engine id. A record that names this
# process's pid is alive only while its engine is here (a stopped engine's pid is still alive).
_LIVE_IDS: set[str] = set()
_LIVE_IDS_LOCK = threading.Lock()


def owner_alive(owner: object, now: float, *, alive: Callable[[int], bool] = sessions.pid_alive) -> bool:
    """Whether an ownership record belongs to a live engine: its pid is alive AND its heartbeat is
    within the gap it promised, so a reused pid cannot keep a dead owner's pin forever."""
    if not isinstance(owner, dict):
        return False
    pid, beat, gap = owner.get("pid"), owner.get("heartbeatAt"), owner.get("heartbeatMaxGapS")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    if pid == os.getpid():
        with _LIVE_IDS_LOCK:
            return owner.get("id") in _LIVE_IDS
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (beat, gap)):
        return False
    if abs(now - beat) > gap:  # type: ignore[operator]
        return False
    return alive(pid)


def _state_path(state_path: Path | None) -> Path:
    return state_path or data_paths.autoswitch_state_path()


def _read_state_file(path: Path) -> dict:
    try:
        raw = json.loads(read_text_with_retry(path))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


class _StateLock:
    """The state file's lock, with a message of its own (FileLock's names the usage cache)."""

    def __init__(self, path: Path) -> None:
        self._lock = FileLock(path.parent / STATE_LOCK_NAME)

    def __enter__(self) -> _StateLock:
        if not self._lock.acquire():
            raise LockError("Another Codex Swap process is holding the auto-switch state. Try again.")
        return self

    def __exit__(self, *args: object) -> None:
        self._lock.release()


def _owner_candidates(owner: Mapping[str, Any]) -> list[str]:
    """The pins an ownership record may have left: the confirmed one and a pending one."""
    return [k for k in (owner.get("account"), owner.get("pending")) if isinstance(k, str) and k]


class AutoSwitchEngine:
    """Threshold-policy auto-switcher over a :class:`PoolSource`.

    ``on_event`` receives every :class:`AutoSwitchEvent`; exceptions it raises are not caught (a
    broken frontend fails loudly). ``clock`` is wall time (persisted timestamps must survive
    processes).

    Thread use (the dashboard and menu bar): ``start()`` runs ``run_loop`` in a background thread;
    ``stop()`` may be called from any thread or a signal handler, and ``stop(wait=True)`` also waits
    for the pin to be handed back. ``set_live`` switches between dry-run and live at runtime, and
    ``apply_threshold`` sets a session-only threshold.
    """

    def __init__(self, source: PoolSource | None, settings: AutoSwitchSettings,
                 on_event: Callable[[AutoSwitchEvent], None], *, dry_run: bool = False,
                 state_path: Path | None = None, clock: Callable[[], float] = time.time,
                 alive: Callable[[int], bool] = sessions.pid_alive) -> None:
        self.source = source or PoolSource(clock=clock)
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self.state_path = _state_path(state_path)
        self.clock = clock
        self._alive = alive
        self.id = uuid.uuid4().hex
        self.pid = os.getpid()
        self._stop = threading.Event()
        # Cuts the current inter-tick sleep short (a session threshold change shows a fresh
        # decision now, not next interval).
        self._wake = threading.Event()
        self._finished = threading.Event()
        self._loop_running = False
        self._thread: threading.Thread | None = None
        self._loop_thread: threading.Thread | None = None
        self._claimed = False
        self._own_lock = threading.RLock()
        self._unhealthy_ticks = 0
        self._health_account: str | None = None
        self._sleep_until_ts: float | None = None
        self._blocked_wait_long = False
        self._idle_hold_since: float | None = None
        self._idle_hold_slow = False
        self._tick_dry = dry_run
        self.source.set_poll_policy_inputs(self._min_effective_threshold(), settings.weekly_threshold)

    # -- state file ---------------------------------------------------------

    def _state_lock(self) -> _StateLock:
        return _StateLock(self.state_path)

    def _read_state(self) -> dict:
        return _read_state_file(self.state_path)

    def _write_state(self, state: dict) -> None:
        state["schemaVersion"] = STATE_SCHEMA_VERSION
        atomic_write_json(self.state_path, state)

    def _mutate_state(self, mutator: Callable[[dict], None]) -> dict:
        """Read-modify-write the state file under its lock; returns the new state. Never called
        while the pool's lock is held."""
        with self._state_lock():
            state = self._read_state()
            mutator(state)
            self._write_state(state)
            return state

    # -- ownership (Codex) ----------------------------------------------------

    def _heartbeat_gap(self) -> float:
        """The longest gap one tick and its sleep may leave between heartbeats."""
        interval = self.settings.interval_seconds
        return max(interval * 1.1, interval, MAX_SLEEP_S, NO_RESET_FALLBACK_S) + TICK_BUDGET_S

    def _own_record(self, account: str | None = None, before: dict | None = None) -> dict:
        now = self.clock()
        return {"id": self.id, "pid": self.pid, "startedAt": now, "heartbeatAt": now,
                "heartbeatMaxGapS": self._heartbeat_gap(), "account": account, "pending": None, "before": before}

    def _is_ours(self, owner: object) -> bool:
        return isinstance(owner, dict) and owner.get("id") == self.id

    def _take_over(self, state: dict) -> None:
        """Write this engine's ownership record into ``state`` (the lock is held). A dead owner whose
        pin is still in place hands over its "before", so the pool still returns to automatic mode
        later. Raises EngineBusy while another live engine owns it."""
        owner = state.get("owner")
        if isinstance(owner, dict) and not self._is_ours(owner):
            if owner_alive(owner, self.clock(), alive=self._alive):
                raise EngineBusy(f"Another auto-switch engine is live (pid {owner.get('pid')}). "
                                 "Stop it first, or watch with --dry-run.")
            record = self._own_record()
            candidates = _owner_candidates(owner)
            if candidates:
                try:
                    pin = pin_key_of(store.read_pool(self.source.pool_path))
                except store.PoolUnreadable:
                    pin = None
                if pin is not None and pin in candidates and isinstance(owner.get("before"), dict):
                    record.update(account=pin, before=owner["before"])
                    _logger.info("Took over a stopped auto-switch engine's pin")
            state["owner"] = record
        elif not self._is_ours(owner):
            state["owner"] = self._own_record()

    def claim(self) -> None:
        """Become the live owner (a live loop, or going live at runtime). Raises EngineBusy while
        another live engine owns the pins, and BackendError inside a ``coswap run`` session shell, where
        Claude Swap refuses every switch (``sessions.refuse_session_shell``)."""
        with self._own_lock:
            if self._claimed:
                return
            sessions.refuse_session_shell()
            with _LIVE_IDS_LOCK:
                _LIVE_IDS.add(self.id)
            try:
                self._mutate_state(self._take_over)
            except BaseException:
                with _LIVE_IDS_LOCK:
                    _LIVE_IDS.discard(self.id)
                raise
            self._claimed = True

    def _heartbeat(self) -> None:
        """Refresh the ownership record (every tick), and end ownership of a pin the user changed:
        if the pool's pin no longer names the engine's account, its stop touches nothing and its
        next switch records "before" afresh. A record lost to another engine while this one looked
        dead is taken back only when nobody live holds it."""
        pin = self.source.pinned_account()

        def beat(state: dict) -> None:
            owner = state.get("owner")
            if not self._is_ours(owner):
                self._take_over(state)
                owner = state["owner"]
            assert isinstance(owner, dict)
            if owner.get("pending") and pin == owner.get("pending"):
                owner.update(account=pin, pending=None)  # a write whose confirmation was lost
            elif owner.get("account") and pin != owner.get("account"):
                _logger.info("The pin changed since the auto-switch engine set it; it is no longer the engine's")
                owner.update(account=None, pending=None, before=None)
            elif owner.get("pending"):
                owner["pending"] = None  # a write that never landed
            owner.update(heartbeatAt=self.clock(), heartbeatMaxGapS=self._heartbeat_gap())

        try:
            self._mutate_state(beat)
        except EngineBusy as error:
            self._emit(ErrorEvent(message=str(error), transient=True))

    def _release(self) -> None:
        """Stop owning: hand an engine-owned pin back to automatic selection when that was the mode
        before, then clear the record. Idempotent. A failed restore keeps the record, so crash
        recovery finishes it later."""
        with self._own_lock:
            if not self._claimed:
                return
            restored: Restored | None = None
            try:
                with self._state_lock():
                    state = self._read_state()
                    owner = state.get("owner")
                    if self._is_ours(owner):
                        assert isinstance(owner, dict)
                        before = owner.get("before")
                        if isinstance(before, dict) and before.get("mode") == "automatic" and _owner_candidates(owner):
                            restored = self.source.restore_automatic(_owner_candidates(owner))
                        state.pop("owner", None)
                        self._write_state(state)
            except (BackendError, SelectionError, store.PoolUnreadable, PoolLockError, LockError, OSError) as error:
                self._emit(ErrorEvent(message=f"could not hand the pin back: {error}", transient=False))
                return
            finally:
                self._claimed = False
                with _LIVE_IDS_LOCK:
                    _LIVE_IDS.discard(self.id)
            if restored is not None:
                self._emit(RestoreEvent(account=restored.ref))

    def _live_conflict(self, state: dict) -> str | None:
        """Why this engine may not write a pin now, or None. A live loop must still hold its own
        record; an engine that is not a live loop (``--once``) yields to a live loop."""
        owner = state.get("owner")
        if self._claimed:
            if self._is_ours(owner):
                return None
            if owner_alive(owner, self.clock(), alive=self._alive):
                return f"pid {owner.get('pid')} owns the pins"  # type: ignore[union-attr]
            return None  # Taken back on this write.
        if owner_alive(owner, self.clock(), alive=self._alive):
            return f"the auto-switch loop running as pid {owner.get('pid')} decides switches"  # type: ignore[union-attr]
        return None

    # -- quarantine -----------------------------------------------------------

    def _quarantine(self, num: str, email: str, reason: str) -> None:
        fingerprint = self.source.refresh_fingerprint(num)
        slot = self.source.account_slot(num)

        def add(state: dict) -> None:
            state.setdefault("quarantine", {})[num] = {"email": email, "reason": reason, "at": _now_iso(),
                                                      "refreshTokenFingerprint": fingerprint}

        self._mutate_state(add)
        self._emit(QuarantineEvent(number=str(slot or "?"), email=email, reason=reason))

    def _release_recovered_quarantines(self, state: dict) -> dict:
        """Drop quarantine entries whose credential was replaced since: a changed refresh-token
        fingerprint (a new sign-in), or an account no longer in the pool."""
        quarantine = state.get("quarantine")
        if not isinstance(quarantine, dict) or not quarantine:
            return state
        present = set(self.source.keys())
        to_release: list[tuple[str, str, str, str]] = []
        for num, entry in quarantine.items():
            entry = entry if isinstance(entry, dict) else {}
            if num not in present:
                to_release.append((num, "?", entry.get("email", ""), "account-replaced"))
                continue
            if self.source.refresh_fingerprint(num) != entry.get("refreshTokenFingerprint"):
                to_release.append((num, str(self.source.account_slot(num)), self.source.account_email(num),
                                   "credentials-replaced"))
        if not to_release:
            return state

        def drop(s: dict) -> None:
            q = s.get("quarantine")
            if isinstance(q, dict):
                for num, _, _, _ in to_release:
                    q.pop(num, None)

        state = self._mutate_state(drop)
        for _, slot, email, reason in to_release:
            self._emit(UnquarantineEvent(number=slot, email=email, reason=reason))
        return state

    # -- tick -----------------------------------------------------------------

    def tick(self) -> TickOutcome:
        """Evaluate once: poll usage, maybe switch. Never raises (a raising ``on_event`` aside)."""
        self._tick_dry = self.dry_run
        try:
            outcome = self._tick_inner()
            self._persist_health_counters(self._health_account)
            return outcome
        except (BackendError, SelectionError, store.PoolUnreadable, PoolLockError, LockError) as e:
            self._emit(ErrorEvent(message=str(e), transient=True))
            return TickOutcome.ERROR
        except Exception as e:  # noqa: BLE001 - safety net; raw messages can carry paths or bodies
            _logger.warning("Auto-switch tick failed: %s", type(e).__name__)
            self._emit(ErrorEvent(message=f"unexpected {type(e).__name__}", transient=True))
            return TickOutcome.ERROR

    def _resolve_thresholds(self, settings: AutoSwitchSettings | None = None, *,
                            policies: Mapping[str, AccountPolicy] | None = None) -> ThresholdMap:
        """The effective threshold for every account, resolved once per tick and passed down."""
        effective = settings or self.settings
        if policies is None:
            policies = self.source.account_policies()
        return ThresholdMap({num: policy.threshold for num, policy in policies.items() if policy.threshold is not None},
                            effective.threshold)

    def _min_effective_threshold(self, thresholds: ThresholdMap | None = None) -> float:
        """The lowest effective threshold across switchable accounts, for poll cadence only (urgent
        mode fires at ``pct >= line - 15``, so the fleet minimum can only make collection earlier)."""
        try:
            thresholds = thresholds if thresholds is not None else self._resolve_thresholds()
            values = [thresholds[num] for num in self.source.switchable_accounts()]
        except Exception:  # noqa: BLE001 - before the first load there is no snapshot
            values = []
        return min(values) if values else self.settings.threshold

    def _refresh_poll_policy_inputs(self, thresholds: ThresholdMap) -> None:
        """Re-pin poll cadence from this tick's threshold map (a `coswap threshold` written by
        another process changes the lines and must change the cadence too)."""
        self.source.set_poll_policy_inputs(self._min_effective_threshold(thresholds), self.settings.weekly_threshold)

    def _load_health_counters(self, state: dict, current: str) -> None:
        """Seed the unreadable-active counters from the state file, so ``auto --once`` keeps counting
        toward failover. Counters left by another account, or older than twice the idle-hold cap,
        are dropped."""
        ticks, since, at = state.get("unhealthyTicks"), state.get("idleHoldSince"), state.get("healthTickAt")
        fresh = (state.get("healthAccount") == current and isinstance(at, (int, float)) and not isinstance(at, bool)
                 and 0 <= self.clock() - at <= 2 * IDLE_HOLD_MAX_S)
        self._unhealthy_ticks = (ticks if fresh and isinstance(ticks, int) and not isinstance(ticks, bool) and ticks > 0
                                 else 0)
        self._idle_hold_since = (float(since) if fresh and isinstance(since, (int, float)) and not isinstance(since, bool)
                                 else None)

    def _persist_health_counters(self, current: str | None) -> None:
        if self._tick_dry:
            return
        ticks, since = self._unhealthy_ticks, self._idle_hold_since
        now = self.clock()

        def store_counters(state: dict) -> None:
            if current is not None and (ticks or since is not None):
                state.update(unhealthyTicks=ticks, idleHoldSince=since, healthAccount=current, healthTickAt=now)
            else:
                for key in ("unhealthyTicks", "idleHoldSince", "healthAccount", "healthTickAt"):
                    state.pop(key, None)

        stored = self._read_state()
        if not (ticks or since is not None) and "healthAccount" not in stored:
            return
        self._mutate_state(store_counters)

    def _tick_inner(self) -> TickOutcome:
        self._sleep_until_ts = None
        self._blocked_wait_long = False
        self._idle_hold_slow = False
        settings = self.settings
        priority_mode = settings.strategy == "priority-consume-first"
        self.source.load()
        if self._claimed:
            self._heartbeat()
        state = self._read_state()
        if not self._tick_dry:
            # Dry-run must not write anything, so recovered quarantines are only released on live ticks.
            state = self._release_recovered_quarantines(state)
        quarantined = set(state.get("quarantine", {}) if isinstance(state.get("quarantine"), dict) else {})
        # Claude Swap's collection refreshes an expired inactive account before reading its usage.
        # A refresh writes the pool, so only a tick that may write one does: live, and no other live
        # loop owns the pins.
        refreshing = not self._tick_dry and self._live_conflict(state) is None

        current = self.source.current_account()
        if current is not None and current != self._health_account:
            self._load_health_counters(state, current)
            self._health_account = current
        if current is None:
            self._emit(PollEvent(active=None, headroom={}, threshold=settings.threshold,
                                 weekly_threshold=settings.weekly_threshold))
            self._emit(NoSwitchEvent(reason="no-active-account", detail="sign in with 'coswap add' first"))
            return TickOutcome.NO_ACTION

        active_ref = self.source.account_ref(current)
        policies = self.source.account_policies()
        thresholds = self._resolve_thresholds(settings, policies=policies)
        self._refresh_poll_policy_inputs(thresholds)
        entries, usage, headroom = self._collect_scheduled_usage(
            current, quarantined, threshold=thresholds[current], weekly_threshold=settings.weekly_threshold,
            refresh=refreshing)
        slot = self._slot_label
        self._emit(PollEvent(
            active=active_ref,
            headroom={slot(num): h for num, h in headroom.items()},
            # The active account's own line: the number the UI renders as "the threshold" must be
            # the one the departure gate below used.
            threshold=thresholds[current],
            weekly_threshold=settings.weekly_threshold,
            # Usage unknown this tick, or a login the usage endpoint refused (its sentinel is the error).
            fetch_errors={slot(num): entry.last_error for num, entry in entries.items()
                          if entry.last_error and usage.get(num) in (None, entry.last_error)},
            windows={slot(num): pcts for num, value in usage.items() if (pcts := _window_pcts(value))},
        ))

        active_headroom = headroom.get(current)
        active_binding: BindingWindow | None = None
        # Codex: the router reports that the pinned active account cannot serve (a rate-limit
        # marker, a cooldown, sign-in needed), by its own rule for a pin. A pin has no fallback, so
        # this is at its limit now, whatever the last usage reading says.
        blocked = self.source.pin_blocker(current) if self.source.pinned_account() == current else None
        if blocked is not None:
            if active_headroom is not None:
                self._unhealthy_ticks = 0
                self._idle_hold_since = None
            trigger = "at-limit"
        elif active_headroom is not None:
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            # Each window against its OWN line, the closest one decides (lines.py).
            active_binding = self._binding(usage.get(current), settings, thresholds[current])
            below = (not active_binding.over if active_binding is not None
                     else (100.0 - active_headroom) < thresholds[current])
            if below:
                if settings.strategy != "consume-first" and not priority_mode:
                    self._emit(NoSwitchEvent(reason="below-threshold", detail=_below_line_detail(
                        active_binding, active_headroom, thresholds[current])))
                    return TickOutcome.NO_ACTION
                # consume-first: below the threshold, still move to whichever account's weekly
                # window resets soonest, to burn the most perishable quota first.
                trigger = "priority" if priority_mode else "consume-first"
            else:
                # Exhaustion is physical: at-limit reads the raw headroom.
                trigger = "at-limit" if active_headroom <= 0 else "proactive"
        else:
            if usage.get(current) == USAGE_TOKEN_EXPIRED:
                # The saved token expired: no router has used this account lately (they refresh a
                # token when they use it). The engine leaves it to them, as Claude Swap defers the
                # active account's refresh to the CLI that owns it. Nothing to switch for yet;
                # crawl slowly instead of burning failover ticks.
                now = self.clock()
                if self._idle_hold_since is None:
                    self._idle_hold_since = now
                if now - self._idle_hold_since <= IDLE_HOLD_MAX_S:
                    self._unhealthy_ticks = 0
                    self._idle_hold_slow = True
                    self._emit(NoSwitchEvent(reason="active-idle", detail=(
                        "token expired while no router uses it; the router refreshes it on next use")))
                    return TickOutcome.NO_ACTION
                # Held far longer than any idle nap: likely a dead refresh token with an active
                # user. Fall through to normal unhealthy counting so failover can still happen.
                _logger.warning("Active token expired for over %.0f minutes; resuming unhealthy counting "
                                "(dead refresh token?)", IDLE_HOLD_MAX_S / 60)
            else:
                # Unreadable, or refused by the usage endpoint (its sentinel, never a trusted reading,
                # and ahead of an expired token): count toward failover.
                self._idle_hold_since = None
            self._unhealthy_ticks += 1
            if self._unhealthy_ticks < settings.unhealthy_ticks:
                self._emit(NoSwitchEvent(reason="active-usage-unknown",
                                         detail=f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} before failover"))
                return TickOutcome.NO_ACTION
            trigger = "failover"

        if trigger in ("proactive", "consume-first", "priority") and self._in_cooldown(state):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        # -- candidate selection ------------------------------------------
        switchable = self.source.switchable_accounts()
        candidates = [num for num in switchable if num != current and num not in quarantined]
        if trigger in ("consume-first", "priority") and not candidates and active_headroom is not None:
            # Healthy below-threshold account with no peer to compare against: the same state
            # `best` reports as below-threshold, so the exit codes agree across strategies.
            self._emit(NoSwitchEvent(reason="below-threshold", detail=_below_line_detail(
                active_binding, active_headroom, thresholds[current])))
            return TickOutcome.NO_ACTION
        if not candidates:
            # Won't change until the user adds or recovers an account: no point re-polling at full cadence.
            self._blocked_wait_long = True
            self._emit(NoSwitchEvent(reason="no-candidates"))
            return TickOutcome.BLOCKED

        consume_first = settings.strategy == "consume-first"

        def _rank(**kw: Any) -> tuple[list[str], bool, float | None]:
            """Rank with the no-return bar, and WITHOUT it if that empties AND the barred account is
            a different proposition from the one we left (`_left_account_recovered`). Emptiness
            alone cannot be the release: on two accounts barring the only candidate always empties
            the list, so the bar would be inert at the fleet size the flap was reported on."""
            if priority_mode:
                # Strict landing and a stable priority/reset ordering make the escape and no-return
                # heuristics unnecessary; a recovered higher tier reclaims work after the cooldown.
                return self._rank_priority_candidates(
                    candidates=kw["candidates"], usage=kw["usage"], headroom=kw["headroom"], current=current,
                    active_enabled=current in switchable, settings=settings, now=kw["now"], thresholds=thresholds,
                    policies=policies)
            # Recomputed per snapshot: the consume-first two-phase commit replaces `headroom` and
            # `active_headroom` and re-ranks.
            recovered = self._left_account_recovered(state, kw["usage"], kw["headroom"], kw["active_headroom"],
                                                     kw["settings"], kw["now"], kw["current"],
                                                     thresholds=kw["thresholds"])
            no_return = self._no_return_account(trigger, state, kw["headroom"], kw["active_headroom"], recovered,
                                                kw["settings"], kw["current"], thresholds=kw["thresholds"],
                                                usage=kw["usage"])
            ranked = self._rank_candidates(no_return=no_return, **kw)
            if no_return is not None and not ranked[0] and recovered:
                unbarred = self._rank_candidates(no_return=None, **kw)
                if unbarred[0]:
                    return unbarred
            return ranked

        decided_now = self.clock()
        ordered, any_known, active_reset_ts = _rank(
            trigger=trigger, consume_first=consume_first, candidates=candidates, usage=usage, headroom=headroom,
            current=current, active_headroom=active_headroom, settings=settings, now=decided_now, thresholds=thresholds)

        if (trigger == "consume-first" or priority_mode) and ordered:
            # Two-phase commit: the provisional pick may ride a stale snapshot (consume-first decides
            # below the threshold, outside the escalation band). A switch is imminent, so spend the
            # fetches now and re-decide on fresh data.
            if refreshing:
                self._refresh_expired({current, *candidates}, current, quarantined, scheduled=False)
                candidates = [num for num in candidates if num not in quarantined]
            entries = self.source.usage_entries_by_account({current, *candidates}, cancel=self._stop)
            usage = {num: entry.decision_value() for num, entry in entries.items()}
            headroom = _headroom_by_account(usage)
            active_headroom = headroom.get(current)
            decided_now = self.clock()
            ordered, any_known, active_reset_ts = _rank(
                trigger=trigger, consume_first=consume_first, candidates=candidates, usage=usage, headroom=headroom,
                current=current, active_headroom=active_headroom, settings=settings, now=decided_now,
                thresholds=thresholds)

        priority_active_ready = priority_mode and current in switchable and self._priority_ready(
            usage.get(current), headroom.get(current), settings, thresholds[current])

        if not ordered:
            if priority_active_ready:
                self._emit(NoSwitchEvent(reason="already-consuming-priority", detail=(
                    "no usable account has higher priority or an earlier weekly reset in this tier")))
                return TickOutcome.NO_ACTION
            if priority_mode:
                self._emit(NoSwitchEvent(reason="no-qualifying-candidate", detail=(
                    "no candidate is below every switch line with readable usage; waiting for recovery")))
                return TickOutcome.BLOCKED
            if not any_known:
                # No candidate readable this tick, for every strategy.
                self._emit(NoSwitchEvent(reason="no-comparison", detail="no candidate has readable usage"))
                return TickOutcome.BLOCKED
            if trigger == "consume-first":
                # Below the threshold and healthy: staying put is correct, never a block.
                if active_reset_ts is None:
                    self._emit(NoSwitchEvent(reason="reset-unknown", detail=(
                        "active account's weekly reset time is unknown; consume-first is idle until it is reported")))
                    return TickOutcome.NO_ACTION
                self._emit(NoSwitchEvent(reason="already-consuming-soonest",
                                         detail="no sooner-resetting account with room to spare"))
                return TickOutcome.NO_ACTION
            # "All exhausted" (and its bounded reset-aware sleep) only when literally true: every
            # candidate's usage known and at its limit.
            candidate_headrooms = [headroom.get(n) for n in candidates]
            truly_exhausted = all(h is not None and h <= 0 for h in candidate_headrooms)
            if not truly_exhausted:
                self._emit(NoSwitchEvent(reason="no-qualifying-candidate", detail=(
                    "no candidate is below its switch lines and better than the active account by the hysteresis "
                    "margin, or usage is unreadable this tick")))
                return TickOutcome.BLOCKED
            self._blocked_wait_long = True
            earliest = self._earliest_recovery(usage)
            if earliest is not None:
                self._sleep_until_ts = earliest.timestamp() + RESET_SLACK_S
            self._emit(AllExhaustedEvent(
                earliest_reset_at=earliest.isoformat().replace("+00:00", "Z") if earliest else None))
            return TickOutcome.BLOCKED

        # -- freshen + switch ----------------------------------------------
        # The departure snapshot of the account we are leaving, from the SAME usage the ranking
        # just decided on.
        left_snapshot = (active_headroom, _binding_recovery_ts(
            usage.get(current), decided_now, threshold=thresholds[current],
            weekly_threshold=settings.weekly_threshold, scale=settings.threshold))
        if not self._tick_dry:
            # Codex: a pool write (a refresh included) belongs to the live loop that owns the pins.
            conflict = self._live_conflict(self._read_state())
            if conflict is not None:
                self._emit(NoSwitchEvent(reason="another-engine-live", detail=conflict))
                return TickOutcome.NO_ACTION
        transient_failure = False
        systemic = ""
        for num in ordered:
            email = self.source.account_email(num)
            if trigger == "consume-first" or (priority_mode and num in candidates):
                # The phase-2 refetch is best-effort (backoff, a concurrent poller); consume-first is
                # opportunistic, so never act on stale data or slide to a worse-ranked target.
                entry = entries.get(num)
                if entry is None or not entry.fresh(self.clock()):
                    self._emit(NoSwitchEvent(reason="stale-usage", detail=(
                        f"account {self.source.account_slot(num)} usage could not be refreshed this tick "
                        "(backoff or a concurrent poller); retrying")))
                    if priority_mode and not priority_active_ready:
                        continue
                    return TickOutcome.NO_ACTION
            if self._tick_dry:
                # Dry-run stops at the decision: no token refresh, no quarantine writes.
                return self._perform(num, email, trigger, left_snapshot)
            status = self.source.freshen(num)
            if status in _QUARANTINE_STATUSES:
                self._quarantine(num, email, status)
                continue
            if status == "transient":
                transient_failure = True
                continue
            if status in _SYSTEMIC_STATUSES:
                if not systemic or _SYSTEMIC_STATUSES.index(status) < _SYSTEMIC_STATUSES.index(systemic):
                    systemic = status
                continue
            if status == "skip-live-session":
                continue
            return self._perform(num, email, trigger, left_snapshot)

        if systemic or transient_failure:
            self._emit(ErrorEvent(message="could not freshen: " + _SYSTEMIC_MESSAGES[systemic] if systemic
                                  else "could not freshen any candidate (network?)", transient=True))
            return TickOutcome.ERROR
        self._emit(NoSwitchEvent(reason="no-viable-target"))
        return TickOutcome.BLOCKED

    def _slot_label(self, num: str) -> str:
        slot = self.source.account_slot(num)
        return str(slot) if slot is not None else "?"

    def _no_return_account(self, trigger: str, state: dict, headroom: dict[str, float | None],
                           active_headroom: float | None, recovered: bool, settings: AutoSwitchSettings,
                           current: str | None = None, *, usage: Mapping[str, object],
                           thresholds: Mapping[str, float] | None = None) -> str | None:
        """The account this engine most recently left, while it is still barred.

        NEVER UNDO THE PREVIOUS MOVE: each anti-flap margin is measured against the ACTIVE, and burn
        changes the active, so a burning pair can clear the margin in both directions. Scoped like
        every sibling gate (at-limit and failover skip it) and to the engine's own landing
        (``lastSwitchTo == current``): once the user switches by hand the move is already undone.
        Released when the account we left now beats us by the all-above margin, but only if it has
        actually recovered (`_left_account_recovered`). The leaves-nothing release lives in `_rank`.
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        came_from = state.get("lastSwitchFrom")
        if trigger not in ("proactive", "consume-first") or came_from is None:
            return None
        landed_on = state.get("lastSwitchTo")
        if landed_on is not None and current is not None and str(landed_on) != str(current):
            return None
        barred = str(came_from)
        if not recovered:
            return barred
        left_headroom = headroom.get(barred)
        if left_headroom is not None:
            if active_headroom is not None:
                if _all_above_margin_met(left_headroom, active_headroom):
                    return None  # beats us outright; not a flip
            elif settings is not None:
                # An unreadable active: would the ranking accept the peer as a landing spot?
                left = self._binding(usage.get(barred), settings, thresholds[barred])
                if left is not None and not left.over:
                    return None
        return barred

    def _left_account_recovered(self, state: dict, usage: Mapping[str, object], headroom: dict[str, float | None],
                                active_headroom: float | None, settings: AutoSwitchSettings, now: float,
                                current: str | None = None, *,
                                thresholds: Mapping[str, float] | None = None) -> bool:
        """Is the account we left a better proposition than when we left it?

        The distinction is between the present and the moment of departure, which is why `_perform`
        records it (``leftHeadroom`` / ``leftRecoveryAt`` / ``leftTrigger``). A failover departure
        (severity unmeasured) asks two read-only questions: would the peer be a healthy landing
        spot now, or does its binding reset come meaningfully sooner than the active's (with the
        active's reset known, or the peer within ``RECOVERY_HORIZON_S``). An ordinary departure has
        three legs: dominance over the active (``> active x ratio + SPENT``), headroom gained since
        departure (``+SPENT``), or a binding reset ``RECOVERY_HYSTERESIS_S`` sooner. No snapshot at
        all means release: a permanent, persisted lockout is the worse failure.
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        came_from = state.get("lastSwitchFrom")
        if came_from is None:
            return True
        barred = str(came_from)
        if "leftHeadroom" not in state:
            return True  # no departure record: no evidence either way
        h = headroom.get(barred)
        left_headroom = state.get("leftHeadroom")
        left_recovery = state.get("leftRecoveryAt")
        left_trigger = state.get("leftTrigger")
        is_failover_snapshot = (left_trigger == "failover" if left_trigger is not None
                                else (left_headroom is None and left_recovery is None))
        if is_failover_snapshot:
            peer = self._binding(usage.get(barred), settings, thresholds[barred])
            if peer is not None and not peer.over:
                return True
            peer_recovery_ts = _binding_recovery_ts(usage.get(barred), now, threshold=thresholds[barred],
                                                    weekly_threshold=settings.weekly_threshold, scale=settings.threshold)
            active_recovery_ts = _binding_recovery_ts(usage.get(current), now,  # type: ignore[arg-type]
                                                      threshold=thresholds[current],  # type: ignore[index]
                                                      weekly_threshold=settings.weekly_threshold,
                                                      scale=settings.threshold)
            return ((math.isfinite(active_recovery_ts) or peer_recovery_ts - now <= RECOVERY_HORIZON_S)
                    and peer_recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S)
        if h is not None:
            if active_headroom is not None:
                if h > active_headroom * HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT:
                    return True
            else:
                peer = self._binding(usage.get(barred), settings, thresholds[barred])
                if peer is not None and not peer.over:
                    return True
        if (isinstance(left_headroom, (int, float)) and h is not None
                and h >= min(left_headroom + SPENT_HEADROOM_PCT, 100.0)):
            return True
        # None is the JSON spelling of "unknown or already past" (inf): moving off it onto a real
        # reset IS the improvement.
        was = left_recovery if isinstance(left_recovery, (int, float)) else float("inf")
        return _binding_recovery_ts(usage.get(barred), now, threshold=thresholds[barred],
                                    weekly_threshold=settings.weekly_threshold,
                                    scale=settings.threshold) < was - RECOVERY_HYSTERESIS_S

    def _priority_ready(self, value: object, headroom: float | None, settings: AutoSwitchSettings,
                        threshold: float) -> bool:
        """Priority rotation never lands at or above any configured line."""
        binding = self._binding(value, settings, threshold)
        return headroom is not None and headroom > 0 and binding is not None and not binding.over

    def _rank_priority_candidates(self, *, candidates: list[str], usage: Mapping[str, object],
                                  headroom: dict[str, float | None], current: str, active_enabled: bool,
                                  settings: AutoSwitchSettings, now: float, thresholds: Mapping[str, float],
                                  policies: Mapping[str, AccountPolicy]) -> tuple[list[str], bool, float | None]:
        """Highest usable tier, then earliest weekly reset, with stable ties. An eligible active
        account wins equal keys, so changing usage alone cannot cause ping-pong. Even at-limit and
        failover never select an account at its switch line."""

        def key(num: str) -> tuple[int, float]:
            reset = _seven_day_reset_ts(usage.get(num), now)
            return (-policies.get(num, AccountPolicy()).priority, reset if reset is not None else float("inf"))

        active_key = (key(current) if active_enabled and self._priority_ready(
            usage.get(current), headroom.get(current), settings, thresholds[current]) else None)
        ordered = [num for num in candidates
                   if self._priority_ready(usage.get(num), headroom.get(num), settings, thresholds[num])
                   and (active_key is None or key(num) < active_key)]
        ordered.sort(key=key)  # Pool order breaks candidate ties.
        return (ordered, any(headroom.get(num) is not None for num in candidates),
                _seven_day_reset_ts(usage.get(current), now))

    def _rank_candidates(self, *, trigger: str, consume_first: bool, candidates: list[str], no_return: str | None,
                         usage: Mapping[str, object], headroom: dict[str, float | None], current: str,
                         active_headroom: float | None, settings: AutoSwitchSettings, now: float,
                         thresholds: Mapping[str, float] | None = None) -> tuple[list[str], bool, float | None]:
        """Filter and rank candidates for this tick's trigger. Returns ``(ordered, any_known,
        active_reset_ts)``. Pure (no emits, no state writes), so the consume-first two-phase commit
        can run it twice per tick."""
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        # weekly-first is `best` with consume-first's ranking for a proactive move.
        weekly_first = settings.strategy == "weekly-first"
        active_reset_ts = _seven_day_reset_ts(usage.get(current), now) if consume_first else None
        bindings = {num: self._binding(usage.get(num), settings, thresholds[num]) for num in (*candidates, current)}
        active_binding = bindings[current]
        active_lh = active_binding.line_headroom if active_binding is not None else active_headroom
        # When NOTHING is under its lines, "land somewhere healthy" has no answer: rank by the most
        # RAW room left before a limit (not by soonest reset, not by line headroom). Engages only
        # when every measured candidate is at/over its own lines; a proactive move also needs the
        # active over its lines.
        over_by_account = {num: (b.over if b is not None else None) for num, b in bindings.items()}
        if trigger in ("at-limit", "failover"):
            all_above = _every_candidate_above_threshold(candidates, over_by_account)
        else:
            all_above = _every_account_above_threshold(candidates, over_by_account,
                                                       active_binding.over if active_binding is not None else None)

        def most_room(num: str, h: float) -> tuple:
            return (-h, _binding_recovery_ts(usage.get(num), now))

        qualifying: list[tuple[tuple, str]] = []
        any_known = False
        for num in candidates:
            h = headroom.get(num)
            if h is None:
                continue
            any_known = True
            if h <= 0:
                continue  # itself at its limit: never a target
            if num == no_return:
                continue  # the account we just left; see _no_return_account
            binding = bindings[num]
            lh = binding.line_headroom if binding is not None else h
            room = self._room(usage.get(num), settings, thresholds[num])
            if room is None:
                room = thresholds[num] - (100.0 - h)
            over = binding.over if binding is not None else (100.0 - h) >= thresholds[num]
            reset_ts = _seven_day_reset_ts(usage.get(num), now) if consume_first or weekly_first else None
            if trigger in ("proactive", "consume-first"):
                # Landing must be healthy; at-limit and failover are escapes that skip this block.
                if over and not all_above:
                    continue
                if all_above:
                    if not _all_above_margin_met(h, active_headroom or 0.0):
                        continue
                elif consume_first:
                    # Below the threshold, only move to accounts whose weekly window resets sooner.
                    if trigger == "consume-first" and (reset_ts is None or active_reset_ts is None
                                                       or reset_ts >= active_reset_ts):
                        continue
                    # ...and only with room to spend it: the hysteresis margin under every line.
                    if trigger == "consume-first" and room < settings.hysteresis_pct:
                        continue
                elif active_headroom is not None:
                    # best: beat the active by the full hysteresis margin, in policy headroom.
                    if lh - active_lh < settings.hysteresis_pct:  # type: ignore[operator]
                        continue
            if all_above:
                key: tuple = most_room(num, h)
            elif consume_first or (weekly_first and trigger == "proactive"):
                # Soonest weekly reset first (unknown last), most policy headroom breaks ties; a
                # forced move first prefers targets with the hysteresis margin of room.
                tight = trigger == "proactive" and room < settings.hysteresis_pct
                key = (tight, reset_ts if reset_ts is not None else float("inf"), -lh)
            else:
                key = (-lh,)
            if trigger in ("at-limit", "failover") and not all_above:
                # Escapes skip the landing gate but still prefer a target that can keep working,
                # one below its lines first.
                if not consume_first:
                    key = (over, *key)
                elif not over and room >= settings.hysteresis_pct:
                    key = (0, *key)
                else:
                    key = (1, over, *most_room(num, h))
            qualifying.append((key, num))
        # Ascending by the strategy's key; pool order breaks ties.
        qualifying.sort(key=lambda t: t[0])
        return [num for _, num in qualifying], any_known, active_reset_ts

    # -- adaptive usage scheduling ---------------------------------------------

    def _collect_scheduled_usage(self, current: str, quarantined: set[str] | None = None, *,
                                 threshold: float | None = None, weekly_threshold: float | None = None,
                                 refresh: bool = False,
                                 ) -> tuple[dict[str, UsageEntry], dict[str, Any], dict[str, float | None]]:
        """Two-phase usage collection with an O(1) baseline.

        Phase A fetches the active account (when its stored plan says it is due) plus ONE due
        candidate (stalest first); everyone else is served from the usage store. Phase B refetches
        ALL candidates before any decision when a switch could be near: one of the active's windows
        within ``ESCALATION_MARGIN_PCT`` of its own line, or its usage unknown (failover must not run
        on stale candidate data). During an idle-hold no candidate is polled.

        With ``refresh`` (a tick that may write the pool) each phase first refreshes the expired
        accounts it is about to fetch (`_refresh_expired`); one quarantined there joins
        ``quarantined``, the tick's own set.
        """
        quarantined = quarantined if quarantined is not None else set()
        now = self.clock()
        candidates = [n for n in self.source.switchable_accounts() if n != current and n not in quarantined]
        pre = self.source.usage_entries_by_account(set(), cancel=self._stop)
        plan: set[str] = set()
        active_pre = pre.get(current)
        # A candidate-style plan left on the active slot (a role change the engine never saw) is
        # overridden past the active age cap.
        stale_candidate_plan = (
            active_pre is not None and active_pre.age_s is not None
            and active_pre.age_s >= poll_policy.ACTIVE_MAX_INTERVAL_S
            and (active_pre.poll_interval_s or 0.0) > poll_policy.ACTIVE_MAX_INTERVAL_S
            and (binding_pct(active_pre.last_good) or 0.0) < 100.0)
        overslept_plan = active_pre is not None and plan_oversleeps_interval(active_pre, now)
        if (active_pre is None or active_pre.age_s is None or stale_candidate_plan or overslept_plan
                or (active_pre.next_poll_at is not None and now >= active_pre.next_poll_at)
                or (active_pre.next_poll_at is None and active_pre.age_s >= poll_policy.MIN_INTERVAL_S)):
            plan.add(current)
        if self._idle_hold_since is None:
            # A refreshing tick reads an expired candidate after refreshing it, so its expiry is no
            # reason to skip its turn: its plan, backoff and last attempt decide, as in Claude Swap,
            # whose collection has no expiry sentinel. Otherwise nothing could read it, and the
            # sentinel keeps it from taking the one slot from the others.
            due = ({num: replace(entry, sentinel=None) if entry.sentinel == USAGE_TOKEN_EXPIRED else entry
                    for num, entry in pre.items()} if refresh else pre)
            pick = due_candidate(candidates, due, now)
            if pick is None:
                held = [n for n in self.source.held_accounts() if n != current and n not in quarantined]
                pick = due_candidate(held, due, now)
            if pick is not None:
                plan.add(pick)
        if refresh:
            self._refresh_expired(plan, current, quarantined, scheduled=not stale_candidate_plan)
        entries = self.source.usage_entries_by_account(plan, scheduled=not stale_candidate_plan, cancel=self._stop)
        usage = {num: entry.decision_value() for num, entry in entries.items()}

        active_value = usage.get(current)
        active_headroom = account_headroom(_quota(active_value))
        if threshold is None:
            threshold = self.settings.threshold
            weekly_threshold = self.settings.weekly_threshold
        near_a_line = any(pct >= window_line(label, threshold, weekly_threshold) - ESCALATION_MARGIN_PCT
                          for label, pct, _ in relevant_windows(_quota(active_value)))
        escalate = bool(candidates) and (
            (active_headroom is None and active_value != USAGE_TOKEN_EXPIRED)
            or (active_headroom is not None and near_a_line))
        if escalate:
            escalation_fetch = {current, *candidates}
            # A decision-trusted exhausted row cannot be a target: keep any wider post-429 plan
            # instead of refetching it at the all-exhausted wake cadence.
            for num in tuple(escalation_fetch):
                entry = entries.get(num)
                planned_headroom = account_headroom(_quota(usage.get(num)))
                if (entry is not None and entry.next_poll_at is not None and now < entry.next_poll_at
                        and (entry.poll_interval_s or 0.0) > poll_policy.EXHAUSTED_INTERVAL_S
                        and planned_headroom is not None and planned_headroom <= 0):
                    escalation_fetch.remove(num)
            if refresh:
                self._refresh_expired(escalation_fetch, current, quarantined, scheduled=False)
            entries = self.source.usage_entries_by_account(escalation_fetch, cancel=self._stop)
            usage = {num: entry.decision_value() for num, entry in entries.items()}

        return entries, usage, _headroom_by_account(usage)

    def _refresh_expired(self, fetch: Collection[str], current: str, quarantined: set[str], *,
                         scheduled: bool) -> None:
        """Refresh the expired accounts in a fetch set before their usage is read (Claude Swap's
        collection refresh), so a pin held for days does not leave every other account's token
        expired and out of the running. Never the active account: as Claude Swap defers its refresh
        to the CLI that owns it, the router refreshes it when it uses it (the idle-hold).

        A dead refresh token, one an interrupted refresh's lease locks for good, or one that is also
        Codex's own login quarantines the account, as at a switch, and it leaves this tick's candidates. A held lease or any other
        failure leaves it token-expired, and the usage store's backoff spaces out the retries
        (``PoolSource.refresh_expired``).
        """
        statuses = self.source.refresh_expired([num for num in fetch if num != current and num not in quarantined],
                                               scheduled=scheduled, cancel=self._stop)
        for num, status in statuses.items():
            if status in _QUARANTINE_STATUSES:
                self._quarantine(num, self.source.account_email(num), status)
                quarantined.add(num)
            elif status in ("lease-busy", "transient"):
                # Claude Swap's levels: a held lock is routine, any other failure is worth a warning.
                _logger.log(logging.INFO if status == "lease-busy" else logging.WARNING,
                            "Could not refresh account #%s before reading its usage (%s); retrying after its backoff",
                            self._slot_label(num), status)

    def _perform(self, num: str, email: str, trigger: str, left: tuple[float | None, float]) -> TickOutcome:
        if self._tick_dry:
            current = self.source.current_account()
            self._emit(SwitchEvent(trigger=trigger, from_ref=self.source.account_ref(current) if current else None,
                                   to_ref=self.source.account_ref(num), dry_run=True))
            return TickOutcome.SWITCHED

        # Hold the state lock across the whole recheck -> switch -> record sequence, so two engines
        # make one serialized decision: the loser re-reads the winner's lastSwitchAt and backs off.
        # Lock order: the state lock, then the pool's (the switch never takes the state lock).
        with self._state_lock():
            state = self._read_state()
            if trigger in ("proactive", "consume-first", "priority") and self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION
            conflict = self._live_conflict(state)
            if conflict is not None:
                self._emit(NoSwitchEvent(reason="another-engine-live", detail=conflict))
                return TickOutcome.NO_ACTION
            prepare: Callable[[str | None], None] | None = None
            if self._claimed:
                if not self._is_ours(state.get("owner")):
                    self._take_over(state)
                owner = state["owner"]

                def record_pending(pin_before: str | None) -> None:
                    # Inside the pool transaction, after the op validated: record the intended pin
                    # (pending) BEFORE the pool write. "before" is read from the pool in this same
                    # transaction, at the engine's first pin (or after the user changed its pin).
                    if not (owner.get("account") and pin_before == owner.get("account")):
                        owner["before"] = ({"mode": "pinned", "account": pin_before} if pin_before is not None
                                           else {"mode": "automatic"})
                        owner["account"] = None
                    owner["pending"] = num
                    owner["heartbeatAt"] = self.clock()
                    self._write_state(state)

                prepare = record_pending

            # A failed write leaves the pending mark as it is: restoring acts only on a pin that
            # names a recorded account, and the next heartbeat settles it either way.
            result = self.source.switch_to(num, prepare)
            if result is None:
                self._emit(NoSwitchEvent(reason="already-active", detail="the pin already names that account"))
                return TickOutcome.NO_ACTION

            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = num
            # WHERE we came from, so the next tick can refuse to undo this, and WHAT IT LOOKED LIKE,
            # so that refusal has a release that burn cannot fake. `inf` is stored as null.
            state["lastSwitchFrom"] = result.from_key
            state["leftHeadroom"], recovery = left
            state["leftRecoveryAt"] = None if recovery == float("inf") else recovery
            state["leftTrigger"] = trigger
            if self._claimed and isinstance(state.get("owner"), dict):
                state["owner"].update(account=num, pending=None)
            self._write_state(state)

        self.source.replan_new_active(num)
        self._emit(SwitchEvent(trigger=trigger, from_ref=result.from_ref, to_ref=result.to_ref))
        return TickOutcome.SWITCHED

    # -- helpers --------------------------------------------------------------

    def _binding(self, value: object, settings: AutoSwitchSettings, line: float) -> BindingWindow | None:
        """The window binding this account under the tick's lines, or None when it reports no
        window. ``line`` is the account's effective threshold from the tick's map."""
        return binding_window(relevant_windows(_quota(value)), line, settings.weekly_threshold,
                              scale=settings.threshold)

    def _room(self, value: object, settings: AutoSwitchSettings, line: float) -> float | None:
        """Points left before this account's nearest line (``lines.line_room``)."""
        return line_room(relevant_windows(_quota(value)), line, settings.weekly_threshold)

    def _in_cooldown(self, state: dict) -> bool:
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            return False
        return (self.clock() - last) < self.settings.cooldown_seconds

    def _earliest_recovery(self, usage: Mapping[str, object]) -> datetime | None:
        """Earliest moment any account becomes usable again (UTC), or None when it can't be proven:
        per account the latest reset among its windows at 100%, then the minimum across accounts.
        A blocked account with no reset makes the whole answer unprovable."""
        earliest: float | None = None
        now = self.clock()
        for value in usage.values():
            quota = _quota(value)
            if quota is None:
                continue
            if not [reset for _, pct, reset in relevant_windows(quota) if pct >= 100.0]:
                continue  # not exhausted
            usable_at = _limiting_reset_ts(quota)
            if usable_at is None or usable_at <= now:
                return None  # blocked with unprovable recovery: don't oversleep
            if earliest is None or usable_at < earliest:
                earliest = usable_at
        return datetime.fromtimestamp(earliest, tz=timezone.utc) if earliest is not None else None

    def _emit(self, event: AutoSwitchEvent) -> None:
        self.on_event(event)

    # -- loop and thread API ----------------------------------------------------

    def stop(self, *, wait: bool = False, timeout: float | None = None) -> bool:
        """Ask ``run_loop`` to exit; wakes it from any sleep, and the loop hands its pin back on the
        way out. Safe from a signal handler and before the loop starts (engines are single-use).
        With ``wait`` it blocks until the pin is handed back (or ``timeout``); if no loop is
        running it hands the pin back itself. Returns whether the engine has finished."""
        self._stop.set()
        self._wake.set()
        if not wait or threading.current_thread() is self._loop_thread:
            # From the loop's own thread (an event callback) the loop hands back on its way out.
            return self._finished.is_set()
        if self._loop_running or (self._thread is not None and self._thread.is_alive()):
            return self._finished.wait(timeout)
        self._release()
        self._finished.set()
        return True

    def wake(self) -> None:
        """Cut the current inter-tick sleep short and tick now."""
        self._wake.set()

    def set_live(self, live: bool) -> None:
        """Switch between dry-run and live at runtime. Going live claims the pins at once (raises
        EngineBusy while another live loop owns them); "before" is captured at the first live pin,
        not here. Going back to dry-run hands an engine-owned pin back after the current tick."""
        if live:
            self.claim()
            self.dry_run = False
        else:
            self.dry_run = True
            if not self._loop_running:
                self._release()
        self._wake.set()

    def apply_threshold(self, threshold: float) -> None:
        """Session-only threshold override (the dashboard's Auto screen): retarget the trigger and
        poll cadence mid-run. Each tick snapshots ``self.settings`` once, so no locking."""
        self.settings = replace(self.settings, threshold=threshold)
        self.source.set_poll_policy_inputs(self._min_effective_threshold(), self.settings.weekly_threshold)
        self._wake.set()

    def start(self, name: str = "auto-switch-engine") -> threading.Thread:
        """Run ``run_loop`` in a background thread."""
        thread = threading.Thread(target=self.run_loop, name=name, daemon=True)
        self._thread = thread
        thread.start()
        return thread

    @property
    def owns_pins(self) -> bool:
        """Whether this engine is the live owner (it may write pins and hand them back)."""
        return self._claimed

    def _next_delay(self, outcome: TickOutcome) -> float:
        interval = self.settings.interval_seconds
        if outcome is TickOutcome.BLOCKED:
            if self._sleep_until_ts is not None:
                delay = self._sleep_until_ts - self.clock()
                return min(max(delay, interval), MAX_SLEEP_S)
            if self._blocked_wait_long:
                return max(interval, NO_RESET_FALLBACK_S)
            # Blocked on something that can resolve any tick: keep the normal cadence so the
            # at-limit escape isn't missed.
        elif outcome is TickOutcome.NO_ACTION and self._idle_hold_slow:
            return max(interval, NO_RESET_FALLBACK_S)
        # +-10% jitter so multiple machines don't synchronize their requests.
        return self._respect_poll_plan(interval * (0.9 + 0.2 * random.random()))

    def _respect_poll_plan(self, delay: float) -> float:
        """Shorten a normal-cadence sleep to the store's own next-poll time for the active account,
        never below the planner's urgent floor. Best-effort: the unshortened delay is always safe."""
        try:
            current = self.source.current_account()
            if current is None:
                return delay
            entry = self.source.usage_entries_by_account(set()).get(current)
            if entry is None or entry.next_poll_at is None:
                return delay
            due_in = entry.next_poll_at - self.clock()
            return min(delay, max(due_in, poll_policy.URGENT_INTERVAL_S))
        except Exception:  # noqa: BLE001
            return delay

    def run_loop(self) -> int:
        """Tick until :meth:`stop`; a failing tick never kills it. A live loop owns its pins and
        hands them back however it ends (stop, a signal, an exception). Returns 0, or 1 when it
        could not go live because another live loop owns the pins."""
        self._loop_running = True
        self._loop_thread = threading.current_thread()
        try:
            if not self.dry_run and not self._claimed and not self._stop.is_set():
                try:
                    self.claim()
                except EngineBusy as error:
                    self._emit(ErrorEvent(message=str(error), transient=False))
                    return 1
            log_unrecognized_keys()
            while True:
                # Clear at the top, not after the wait: a wake() racing a wait timeout is then never lost.
                self._wake.clear()
                if self._stop.is_set():
                    return 0
                if self.dry_run and self._claimed:
                    self._release()  # went back to dry-run
                elif not self.dry_run and not self._claimed:
                    try:
                        self.claim()
                    except EngineBusy as error:
                        self._emit(ErrorEvent(message=str(error), transient=False))
                        self.dry_run = True
                try:
                    outcome = self.tick()
                except Exception as e:  # noqa: BLE001 - tick() already guards; on_event may raise
                    self._emit(ErrorEvent(message=f"unexpected {type(e).__name__}", transient=True))
                    outcome = TickOutcome.ERROR
                if self._stop.is_set():
                    return 0
                delay = self._next_delay(outcome)
                if delay > self.settings.interval_seconds * 1.5:
                    until = datetime.now(timezone.utc) + timedelta(seconds=delay)
                    self._emit(SleepEvent(seconds=delay,
                                          until=until.isoformat(timespec="seconds").replace("+00:00", "Z")))
                self._wake.wait(delay)
        finally:
            try:
                self._release()
            finally:
                self._loop_running = False
                self._finished.set()


# ---------------------------------------------------------------------------
# Crash recovery and status (every command start; `coswap auto status`)
# ---------------------------------------------------------------------------


def recover_dead_owner(*, state_path: Path | None = None, source: PoolSource | None = None,
                       clock: Callable[[], float] = time.time,
                       alive: Callable[[int], bool] = sessions.pid_alive) -> Restored | None:
    """Hand back the pin of a live loop that died without stopping (killed, crashed, power cut).

    A quick, lock-free read first: with no state file, no ownership record, or a live owner, nothing
    is locked, created or written. For a dead owner, under the state lock: if its "before" was
    automatic and the pool's pin still names its account (confirmed or pending), restore automatic
    selection as its own stop would have; then clear the record. A failed restore keeps the record
    for the next command. Returns what was restored, if anything.
    """
    path = _state_path(state_path)
    if not path.exists():
        return None
    owner = _read_state_file(path).get("owner")
    if owner is None or owner_alive(owner, clock(), alive=alive):
        return None
    source = source or PoolSource(clock=clock)
    restored: Restored | None = None
    with _StateLock(path):
        state = _read_state_file(path)
        owner = state.get("owner")
        if owner is None or owner_alive(owner, clock(), alive=alive):
            return None
        if isinstance(owner, dict):
            before = owner.get("before")
            candidates = _owner_candidates(owner)
            if isinstance(before, dict) and before.get("mode") == "automatic" and candidates:
                restored = source.restore_automatic(candidates)
        state.pop("owner", None)
        state["schemaVersion"] = STATE_SCHEMA_VERSION
        atomic_write_json(path, state)
    if restored is not None:
        _logger.info("Restored automatic selection after a stopped auto-switch engine")
    return restored


@dataclass(frozen=True)
class EngineStatus:
    """What `coswap auto status` reports about the live loop."""

    running: bool
    pid: int | None = None
    pinned_account: str | None = None  # the identity it pinned, while the pool's pin still names it
    restores_automatic: bool = False


def engine_status(*, state_path: Path | None = None, pool: Mapping[str, Any] | None = None,
                  clock: Callable[[], float] = time.time,
                  alive: Callable[[int], bool] = sessions.pid_alive) -> EngineStatus:
    """The live loop's state, read without a lock or a write."""
    owner = _read_state_file(_state_path(state_path)).get("owner")
    if not owner_alive(owner, clock(), alive=alive):
        return EngineStatus(running=False)
    assert isinstance(owner, dict)
    account = owner.get("account")
    pinned = account if isinstance(account, str) and account and pin_key_of(pool) == account else None
    before = owner.get("before")
    return EngineStatus(running=True, pid=owner.get("pid"), pinned_account=pinned,
                        restores_automatic=bool(pinned) and isinstance(before, dict)
                        and before.get("mode") == "automatic")


# The quarantine as other commands see it (`coswap import`'s auto-heal, Claude Swap's
# `_slot_token_dead` and `clear_dead_token`).


def quarantined_logins(*, state_path: Path | None = None, dead_only: bool = False) -> dict[str, str]:
    """Account identity -> the fingerprint (``PoolSource.refresh_fingerprint``) of the refresh token
    the engine quarantined. Read without a lock or a write; an entry is only a verdict on that token,
    so a caller compares the fingerprint with the account's current token. With ``dead_only``, only
    the verdicts that the token is dead: a login quarantined because it is also Codex's own still
    works (Codex refreshes it)."""
    quarantine = _read_state_file(_state_path(state_path)).get("quarantine")
    if not isinstance(quarantine, dict):
        return {}
    return {account_key: entry["refreshTokenFingerprint"] for account_key, entry in quarantine.items()
            if isinstance(entry, dict) and isinstance(entry.get("refreshTokenFingerprint"), str)
            and not (dead_only and entry.get("reason") == CODEX_LOGIN_STATUS)}


def release_quarantines(keys: Collection[str], *, state_path: Path | None = None) -> None:
    """Drop these accounts' quarantine entries (their saved login was just replaced), under the state
    file's lock. Never called while the pool's lock is held; with nothing to drop, nothing is
    locked, created or written."""
    path = _state_path(state_path)
    wanted = set(keys)
    if not wanted or not wanted & set(quarantined_logins(state_path=path)):
        return
    with _StateLock(path):
        state = _read_state_file(path)
        quarantine = state.get("quarantine")
        if not isinstance(quarantine, dict) or not wanted & set(quarantine):
            return
        for account_key in wanted:
            quarantine.pop(account_key, None)
        state["schemaVersion"] = STATE_SCHEMA_VERSION
        atomic_write_json(path, state)
