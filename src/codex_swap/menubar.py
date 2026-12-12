"""macOS menu bar app for Codex Swap (``coswap menubar``).

Ported from Claude Swap's menubar.py and snapshot_source.py (realiti4/claude-swap, MIT). A thin GUI
shell over the CLI's own paths: the menu reads what ``coswap list`` and the dashboard read
(``LocalBackend.snapshot``, the shared usage store through ``LocalBackend.account_usage``), every
account action goes through ``switcher`` exactly as the command does (its guards, its pool writes),
and auto-switching, when it is on, runs the same ``AutoSwitchEngine`` as ``coswap auto``, sharing
``autoswitch_state.json`` and the ``autoswitch.*`` settings. The menu bar keeps only its display
preferences (``menubar_settings.json``).

Layers, so that only the last needs AppKit:

- pure display helpers (Claude Swap's, on Codex's ``Quota``: the five-hour and weekly windows);
- ``SnapshotSource``, the paced read path, and the menu's view of one snapshot (``MenuSnapshot``);
- ``MenuBar``, the app without rumps: its state, the menu model it builds (``Menu``/``Item``: labels,
  check marks, tooltips, and what each click does), its actions, the engine it hosts and the events
  it turns into notifications. It talks to the screen through a small UI interface;
- ``run()``, which binds that to rumps (an optional extra, macOS only, imported lazily).

The menu bar with auto-switch on is a LIVE engine (AGENTS.md): it owns the pins it writes and hands
them back on every stop path. Quit and a SIGTERM, SIGHUP or SIGINT stop it and wait, bounded, for the
hand-back before the process ends; turning auto-switch off, or a restart for a new threshold, stops it
and waits for the hand-back off the main thread before anything else is started; every account action
the menu writes waits for a pending hand-back first, so a hand-back can never undo it. A killed
process leaves its ownership record with a dead pid, which the next ``coswap`` command recovers.

Codex differences (docs/PYTHON-PORT.md, P8b): no spend row, per-model windows, setup-token or
"Refresh current credentials" items; Add account opens Terminal on ``coswap add`` (browser
sign-in); the log names slots, never emails; a click re-checks that its slot still holds the account
the menu showed.
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import math
import os
import platform
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, ClassVar, Protocol

from . import data_paths
from .backend import BackendError
from .format import clock_text, countdown_text, whole_percent
from .fsutil import atomic_write_bytes, atomic_write_json, read_text_with_retry
from .locking import LockError
from .model import AccountRef, Quota, SelectionError, Window, key
from .pace import WEEKLY_PERIOD_S, compute_pace
from .printer import warning

ICON = "\u21c4"
REFRESH_CHOICES: tuple[int, ...] = (30, 60, 300)
AUTO_THRESHOLD_CHOICES: tuple[int, ...] = (80, 90, 95, 98)
TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")
SWITCH_HISTORY_LIMIT = 10
# How long an identical engine error stays quiet after being surfaced. The engine retries every
# tick, so an unconditional notification is a storm; an unconditional drop is how a broken
# auto-switch looked healthy for two days (Claude Swap's note).
ENGINE_ERROR_REPEAT_S = 3600.0
NOTIFICATION_BUNDLE_ID = "com.codex-swap.menubar"
NOTIFICATION_BUNDLE_NAME = "codex-swap"
# The title of every notification and alert, as Claude Swap's say "claude-swap".
APP_NAME = NOTIFICATION_BUNDLE_NAME

# The longest Quit, a restart and an account action wait for an auto-switch engine to hand its pin
# back (the dashboard's HANDBACK_TIMEOUT_S): a stopping engine finishes its current tick first.
HANDBACK_TIMEOUT_S = 30.0
# After a SIGTERM, SIGHUP or SIGINT. launchd sends SIGKILL a system-defined time after SIGTERM
# (ExitTimeOut; 20 seconds is the usual default), so the wait ends before that. A process killed
# anyway leaves a dead owner that the next `coswap` command hands back.
SIGNAL_HANDBACK_TIMEOUT_S = 15.0
TERMINATE_SIGNALS = ("SIGTERM", "SIGHUP", "SIGINT")
# How long `osascript` (Add account) and `open` (Open full log) may take.
COMMAND_TIMEOUT_S = 15.0

MENU_STALE = "The selected account or workspace has changed. Open the menu again."
# Errors whose messages are written for the user (the engine's tick shows the same ones); any other
# exception is named by its type only, since raw messages can carry paths or response text.
_SAFE_ERRORS = (BackendError, SelectionError, LockError)

_logger = logging.getLogger("codex-swap")


def ensure_notification_identity(executable: Path | None = None, *, platform: str = sys.platform) -> Path | None:
    """Ensure rumps can resolve a bundle identifier for notifications.

    Fallback for runs outside the wrapper bundle (``codex_swap.app_bundle``), whose Info.plist
    already carries the identifier: a bare command-line interpreter has no app bundle, so rumps
    looks for an ``Info.plist`` beside it. uv/pipx reinstalls can recreate that environment; repair
    the tiny plist on every launch when needed. ``executable`` defaults to this interpreter, so
    tests always pass one.
    """
    if platform != "darwin":
        return None
    path = (executable or Path(sys.executable)).parent / "Info.plist"
    data: dict = {}
    try:
        if path.exists():
            try:
                loaded = plistlib.loads(path.read_bytes())
            except Exception:  # noqa: BLE001 - unreadable/corrupt: rebuild from scratch
                loaded = None
            if isinstance(loaded, dict):
                data = loaded
        changed = False
        if not data.get("CFBundleIdentifier"):
            data["CFBundleIdentifier"] = NOTIFICATION_BUNDLE_ID
            changed = True
        if not data.get("CFBundleName"):
            data["CFBundleName"] = NOTIFICATION_BUNDLE_NAME
            changed = True
        if changed or not path.exists():
            # Atomic: an interrupted write must not leave a half-written plist.
            atomic_write_bytes(path, plistlib.dumps(data), mode=0o644)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        _logger.warning("Could not prepare menu-bar notification identity: %s", type(exc).__name__)
        return None
    return path


@dataclass
class MenuBarSettings:
    """User-configurable menu bar display behavior, persisted as JSON (``menubar_settings.json``).

    Only display preferences and the auto-switch on/off toggle live here. Auto-switch *policy*
    (threshold, cooldown, hysteresis, ...) is core config, read and written through
    ``codex_swap.settings`` (the ``autoswitch.*`` keys), so the CLI and the menu bar share one
    source of truth. Claude Swap's ``title_scoped`` is left out: Codex's usage endpoint reports no
    per-model windows.
    """

    show_account_name: bool = True
    title_pct: str = "both"  # one of TITLE_PCT_CHOICES
    refresh_interval: int = 60
    auto_switch_enabled: bool = False

    @classmethod
    def load(cls, path: Path) -> "MenuBarSettings":
        """Load settings, falling back to defaults on any problem.

        Unknown keys are ignored; a value whose type doesn't match the field default is dropped
        (that field keeps its default). A missing or unparseable file yields all-defaults. As in
        Claude Swap, nothing else is checked: a value outside the menu's choices is kept.
        """
        defaults = cls()
        try:
            raw = json.loads(read_text_with_retry(path))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in raw and isinstance(raw[f.name], type(getattr(defaults, f.name))):
                kwargs[f.name] = raw[f.name]
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write settings as pretty JSON (0600, in 0700 directories).

        Atomic, because the CLI and the running menu bar both write this file and :meth:`load` reads
        a torn write as all-defaults, which would turn auto-switch off without anyone touching the
        menu.
        """
        atomic_write_json(path, asdict(self))


# ---------------------------------------------------------------------------
# Pure display helpers (Claude Swap's, on Codex's Quota: ``five_hour`` and ``weekly`` windows)
# ---------------------------------------------------------------------------

Usage = Quota | str | None  # a reading, a sentinel's note, or nothing
_WINDOWS = (("five_hour", "5h"), ("weekly", "7d"))


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def tightest_pct(usage: Usage) -> float | None:
    """Highest 5h/7d utilization percentage, or None if unknown: the binding window, for display."""
    if not isinstance(usage, Quota):
        return None
    pcts = [window.used_percent for window in (usage.five_hour, usage.weekly)
            if window is not None and _finite(window.used_percent)]
    return max(pcts) if pcts else None


def _window_pct(usage: Usage, name: str) -> float | None:
    """Utilization pct for a usage window (``five_hour``/``weekly``), or None."""
    if isinstance(usage, Quota):
        window = getattr(usage, name)
        if window is not None and _finite(window.used_percent):
            return float(window.used_percent)
    return None


def _resets_at_ts(window: Window | None) -> float:
    """POSIX timestamp of a window's reset; inf if missing or unusable."""
    if window is not None and _finite(window.reset_at_ms):
        return float(window.reset_at_ms) / 1000  # type: ignore[arg-type]
    return float("inf")


def _live_countdown(window: Window | None, now: float) -> str | None:
    """Time until a window resets, computed live from its reset time.

    A stored reading is shown long after it was taken, so the countdown is derived from the absolute
    reset rather than fixed at fetch time. None when there is no reset or it has already passed.
    """
    ts = _resets_at_ts(window)
    if ts == float("inf"):
        return None
    remaining = int(ts - now)
    if remaining <= 0:
        return None
    return countdown_text(remaining)


def _rolled_weekly_window(window: Window | None, now: float) -> Window | None:
    """A weekly window with a passed reset advanced to its next boundary.

    Weekly limits reset on a fixed cadence, so once the stored reset is in the past the stored pct
    belongs to a window that no longer exists. Return a copy reflecting the reset state (0%, the
    reset advanced past now) so the menu shows the reset from the schedule alone, without waiting
    for a fetch. The cadence is the length the workspace reported, else seven days (Claude Swap's
    fixed week). Missing, future and unusable windows are returned unchanged.
    """
    if window is None:
        return window
    ts = _resets_at_ts(window)
    if ts == float("inf") or ts > now:
        return window
    period = window.length_seconds or WEEKLY_PERIOD_S
    missed = int((now - ts) // period) + 1
    return replace(window, used_percent=0.0, reset_at_ms=(ts + missed * period) * 1000)


MENU_NOTE_LIMIT = 40

# A reading older than this many display intervals is called stale in the health row, but never
# sooner than STALE_USAGE_FLOOR_S: while the engine runs, the display reads store-only and the engine
# polls the active account on its own cadence, so three short display intervals would be too strict.
STALE_REFRESH_INTERVALS = 3
STALE_USAGE_FLOOR_S = 15 * 60


@dataclass(frozen=True)
class EngineStoppedEvent:
    """Queued by the engine thread when its ``run_loop`` ends.

    Carries the engine object, not just a flag: a restart starts the replacement after the old
    thread was told to stop, so the old thread's exit must be matched against the engine the app
    hosts *now* before anything is cleared (:func:`engine_exit_applies`). ``error`` says what ended
    the loop, or None when it returned on its own.
    """

    kind: ClassVar[str] = "engine-stopped"
    engine: object
    error: str | None = None

    def human(self) -> str:
        return self.error or "the engine loop ended on its own"


@dataclass(frozen=True)
class EngineStartFailedEvent:
    """Codex: queued when the live engine could not start (another live engine owns the pins, the
    run-session guard, or the previous engine never handed its pin back), so the notification and
    the health row's tooltip say why on the main thread, as Claude Swap's failed start does."""

    kind: ClassVar[str] = "engine-start-failed"
    message: str

    def human(self) -> str:
        return self.message


def engine_exit_applies(current: object, stopped: object) -> bool:
    """Whether a stopped engine is the one the menu bar currently hosts.

    False for a predecessor that finished after a restart, and for an engine the app already let go
    of through its own stop.
    """
    return current is not None and current is stopped


def _age_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if hours < 1:
        return f"{minutes}m ago"
    if days < 1:
        return f"{hours}h {minutes % 60}m ago"
    return f"{days}d {hours % 24}h ago"


def health_label(*, auto_enabled: bool, engine_running: bool, usage_age: float | None,
                 refresh_interval: int) -> tuple[str, bool]:
    """The menu's first row: ``(label, attention)``.

    Four states hide behind "the icon is there": auto-switch off in settings, enabled with the engine
    running, enabled with no engine (it failed to start or its thread died), and usage that stopped
    being read. The row names the first three and dates the fourth from the active account's last
    reading (:func:`active_usage_age`); ``attention`` is True for the state that needs a click, so
    the caller can wire a restart to the row and flag the title.
    """
    if not auto_enabled:
        status, attention = "Auto-switch off", False
    elif engine_running:
        status, attention = "Auto-switch running", False
    else:
        status, attention = "\u26a0 Auto-switch stopped, click to restart", True
    stale_after = max(STALE_REFRESH_INTERVALS * refresh_interval, STALE_USAGE_FLOOR_S)
    if usage_age is None:
        usage = "no usage reading yet"
    elif usage_age > stale_after:
        usage = f"usage stale, read {_age_text(usage_age)}"
    else:
        usage = f"usage read {_age_text(usage_age)}"
    return f"{status} \u00b7 {usage}", attention


def menu_note(note: str, limit: int = MENU_NOTE_LIMIT) -> str:
    """The state half of a sentinel note, sized for a menu row.

    ``switcher.SENTINEL_NOTES`` carry a remedy after an em dash ("re-login needed \u2014 sign in
    again: coswap add 3"), which ``coswap list`` has the width for. A menu is as wide as its widest
    row, so one such account would otherwise double the menu. The row keeps the state; the full note
    travels as the row's tooltip.
    """
    state = note.split(" \u2014 ", 1)[0].strip()
    if len(state) > limit:
        state = state[: limit - 1].rstrip() + "\u2026"
    return state


def usage_summary(usage: Usage, now: float | None = None, fetched_at: float | None = None) -> str:
    """One-line usage summary for an account row (reset countdowns computed live).

    ``fetched_at`` is the shown reading's own time (older than ``now`` when serving a stored
    reading), used only to flag a weekly window that is ahead of pace, never the five-hour one.
    """
    if isinstance(usage, str):
        return menu_note(usage)
    if not isinstance(usage, Quota):
        return "usage unavailable"
    if now is None:
        now = time.time()
    parts: list[str] = []
    for name, label in _WINDOWS:
        window = getattr(usage, name)
        pace_result = None
        if name == "weekly":
            window = _rolled_weekly_window(window, now)  # reflect a passed weekly reset
            # Pace against the rolled window: a window rolled to 0% has no current-cycle data, so it
            # never reads as "ahead" with last cycle's high pct.
            pace_result = compute_pace(window, fetched_at=fetched_at)
        if window is not None and _finite(window.used_percent):
            segment = f"{label} {whole_percent(window.used_percent)}%"
            if name == "weekly" and pace_result is not None and pace_result.ahead:
                segment += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                segment += f" ({countdown})"  # time until this window resets
            parts.append(segment)
    return " \u00b7 ".join(parts) if parts else "usage unavailable"


def format_account_label(num: int | str, email: str, usage: Usage, now: float | None = None,
                         alias: str | None = None, disabled: bool = False, fetched_at: float | None = None) -> str:
    """One account row's menu label (Claude Swap's, without its re-login expiry note: Codex exposes
    no refresh-token expiry)."""
    label = f"{alias}  ({email})" if alias else email
    marker = "  (disabled)" if disabled else ""
    return f"{num}  {label}{marker}  {usage_summary(usage, now, fetched_at)}"


def _local_part(email: str, limit: int = 12) -> str:
    """Email text before '@', truncated with a trailing '*' marker."""
    local = email.split("@", 1)[0]
    if len(local) > limit:
        return local[: limit - 1] + "*"
    return local


def format_title(active_email: str | None, active_usage: Usage, settings: MenuBarSettings,
                 now: float | None = None, alias: str | None = None, *, attention: bool = False) -> str:
    """The menu bar title from the active (selected) account and the settings.

    ``attention`` prefixes a warning sign: auto-switch is enabled but not running, which the closed
    menu would otherwise never show.
    """
    icon = f"\u26a0 {ICON}" if attention else ICON
    if active_email is None:
        return icon
    if now is None:
        now = time.time()
    segments: list[str] = []
    if settings.show_account_name:
        segments.append(alias if alias else _local_part(active_email))
    if settings.title_pct in ("5h", "both"):
        pct = _window_pct(active_usage, "five_hour")
        if pct is not None:
            segments.append(f"{whole_percent(pct)}%")
    if settings.title_pct in ("7d", "both"):
        weekly = active_usage.weekly if isinstance(active_usage, Quota) else None
        weekly = _rolled_weekly_window(weekly, now)  # reflect a passed weekly reset
        if weekly is not None and _finite(weekly.used_percent):
            segments.append(f"{whole_percent(weekly.used_percent)}%")
    if not segments:
        return icon
    return f"{icon} " + " \u00b7 ".join(segments)


def format_usage_log(slot: int, usage: Usage, now: float | None = None) -> str | None:
    """A log line of an account's five-hour and weekly limits, with each window's reset clock (log
    lines are already timestamped). It names the slot, never the email: Codex Swap's log holds no
    email. None when no numeric window is available, so callers skip logging nothing."""
    now_ms = (time.time() if now is None else now) * 1000
    parts: list[str] = []
    for name, label in _WINDOWS:
        pct = _window_pct(usage, name)
        if pct is None:
            continue
        window = getattr(usage, name)
        clock = clock_text(window.reset_at_ms, now_ms) if _finite(window.reset_at_ms) else None
        segment = f"{label} {whole_percent(pct)}%"
        if clock:
            segment += f" (resets {clock})"
        parts.append(segment)
    if not parts:
        return None
    return f"usage account #{slot}: " + " \u00b7 ".join(parts)


def _usage_log_key(usage: Usage) -> tuple[float | None, float | None]:
    """De-dupe key for usage logging: the (5h, 7d) percentages only, so an idle account isn't
    re-logged every cycle."""
    return (_window_pct(usage, "five_hour"), _window_pct(usage, "weekly"))


_SWITCH_LOG_RE = re.compile(r"Switched from account (\d+) to (\d+)")


def should_surface_engine_error(event: object, surfaced: dict[str, float], now: float) -> bool:
    """Whether a hosted engine's error event should reach the log and the user.

    ``surfaced`` maps each message to when it was last surfaced (monotonic seconds) and is updated
    when this returns True. A message not seen within ``ENGINE_ERROR_REPEAT_S`` is surfaced;
    otherwise it stays quiet, per message, so two errors alternating tick by tick can't defeat the
    limit.
    """
    message = getattr(event, "message", None)
    if not message:
        return False
    # Digits stripped so a message carrying a changing id, count or time is still one error, and
    # stale entries pruned so the table stays bounded.
    found = re.sub(r"\d+", "#", message)
    for stale in [k for k, t in surfaced.items() if now - t >= ENGINE_ERROR_REPEAT_S]:
        del surfaced[stale]
    if found in surfaced:
        return False
    surfaced[found] = now
    return True


def parse_switch_history(log_text: str, limit: int = SWITCH_HISTORY_LIMIT) -> list[str]:
    """Recent account switches from the log, most recent first.

    Reads the ``Switched from account X to Y`` lines a switch logs (``logging_config.log_switch``:
    every manual switch and every engine switch) and pairs each with its timestamp, trimmed to the
    minute. Returns at most ``limit`` entries like ``"3 \u2192 1   2026-06-27 02:06"``. Any
    unparseable line is skipped.
    """
    out: list[str] = []
    for line in log_text.splitlines():
        match = _SWITCH_LOG_RE.search(line)
        if not match:
            continue
        stamp = line.split(" - ", 1)[0].strip()[:16]  # "YYYY-MM-DD HH:MM"
        out.append(f"{match.group(1)} \u2192 {match.group(2)}   {stamp}")
    return out[-limit:][::-1]


# ---------------------------------------------------------------------------
# The snapshot the menu shows (Claude Swap's _adapt_snapshot and SnapshotSource)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MenuAccount:
    """One account row: Claude Swap's render tuple, plus the account reference a click re-checks."""

    slot: int
    email: str
    active: bool
    display: Usage  # the sentinel's note, the shown reading, or None
    last_good: Quota | None  # the usage store's last good reading (logged when it changes)
    alias: str
    disabled: bool
    fetched_at: float | None  # when the shown reading was taken (pace, the health row's age)
    ref: AccountRef

    @property
    def key(self) -> str:
        return key(self.ref)


@dataclass(frozen=True)
class MenuSnapshot:
    accounts: tuple[MenuAccount, ...] = ()

    @property
    def active(self) -> MenuAccount | None:
        return next((account for account in self.accounts if account.active), None)

    @property
    def active_email(self) -> str | None:
        return self.active.email if self.active else None

    @property
    def active_usage(self) -> Usage:
        return self.active.display if self.active else None

    @property
    def active_alias(self) -> str | None:
        return (self.active.alias or None) if self.active else None

    @property
    def active_key(self) -> str | None:
        return self.active.key if self.active else None


EMPTY_SNAPSHOT = MenuSnapshot()


def active_usage_age(snapshot: MenuSnapshot, now: float | None = None) -> float | None:
    """Seconds since the active account's usage was last read, or None.

    The health row dates the measurement, not the display's last look at the store: a store-only
    refresh (the engine paces all fetching while it runs) would otherwise call a two-hour-old reading
    "just now".
    """
    now = time.time() if now is None else now
    for account in snapshot.accounts:
        if account.active:
            return max(0.0, now - account.fetched_at) if account.fetched_at else None
    return None


def _account_display_usage(row: Any, account_usage: Any, now: float) -> Usage:
    """What a row shows (Claude Swap's _account_display_usage): the note for a sentinel state (an
    expired token, a disabled account, a login to sign in again, or one the usage endpoint refused),
    else the reading ``coswap list`` shows (the stored one or codex-multi-auth's newer cached quota),
    else None. The row shows the state; the note with its fix is the row's tooltip."""
    from .switcher import account_note
    note = account_note(account_usage.entry, row.slot)
    if note is not None:
        return note
    shown = account_usage.display(now)
    if shown is None or (shown.five_hour is None and shown.weekly is None):
        return None
    return shown


def adapt_snapshot(snapshot: Any, usage: Mapping[str, Any], now: float) -> MenuSnapshot:
    """The menu's view of one ``Backend.snapshot`` and one usage pass: a pure transform, no I/O.

    A row's ``fetched_at`` is the shown reading's time; for a sentinel row it is the stored reading's,
    so an account whose token merely expired still dates its last reading. An unavailable reading
    with no windows has none (it carries only the failed attempt's time).
    """
    from .local import AccountUsage
    from .usage_store import UsageEntry
    selected = snapshot.selected.ref if snapshot.selected is not None else None
    accounts = []
    for row in snapshot.accounts:
        found = usage.get(key(row.ref)) or AccountUsage(UsageEntry())
        display = _account_display_usage(row, found, now)
        fetched_at = display.observed_at / 1000 if isinstance(display, Quota) else found.entry.fetched_at
        accounts.append(MenuAccount(slot=row.slot, email=row.email, active=row.ref == selected, display=display,
                                    last_good=found.entry.last_good, alias=row.alias, disabled=not row.enabled,
                                    fetched_at=fetched_at, ref=row.ref))
    return MenuSnapshot(tuple(accounts))


class SnapshotSource:
    """Takes one coherent snapshot per call; the usage store paces the network.

    Claude Swap's snapshot_source: each take runs the same pass as ``coswap list``, and the store's
    serve TTL, poll plans, backoff and claims decide which accounts, if any, are fetched, so a menu
    refreshing every 30 seconds makes the same requests as one ``coswap list``. ``full`` (Refresh
    now) is accepted as in Claude Swap and is no faster than a normal pass. ``store_only`` reads the
    store without any fetch, for while the hosted engine paces fetching itself. Blocking (file
    locks, network): call it from a worker thread, never the UI thread.

    Not ported: Claude Swap's reconciliation with the previous take (the store here never serves a
    reading older than one it served, and sentinels are re-derived from the pool on every pass) and
    ``refresh_plans`` (the plan comes with each usage reading).
    """

    def __init__(self, backend: Any, clock: Callable[[], float] = time.time) -> None:
        self.backend = backend
        self.clock = clock

    def take(self, *, full: bool = False, store_only: bool = False) -> MenuSnapshot:
        snapshot = self.backend.snapshot()
        usage = self.backend.account_usage(only=() if store_only else None)
        return adapt_snapshot(snapshot, usage, self.clock())


def _take_worker_snapshot(snapshot_source: SnapshotSource, *, full: bool, has_engine: bool) -> tuple[MenuSnapshot, bool]:
    """Take one display snapshot; returns ``(snapshot, store_only)``. Routine ticks read store-only
    while the hosted engine runs; an explicit Refresh now (``full``) still runs a store-governed
    pass."""
    store_only = has_engine and not full
    return snapshot_source.take(full=full, store_only=store_only), store_only


# ---------------------------------------------------------------------------
# The framework-build warning and the steps before AppKit (P8a)
# ---------------------------------------------------------------------------

# macOS 26 stopped drawing status items for processes launched through an exec trampoline, and a
# CPython *framework* build is exactly that: its ``bin/python3.x`` is a stub that posix_spawns into
# ``Python.app`` (Mac/Tools/pythonw.c). Homebrew and python.org ship framework builds; uv-managed
# and most other interpreters do not. Claude Swap measured this on macOS 26.6.2 with rumps 0.4.0:
# Homebrew 3.14.6 and 3.10.21 (framework) drew no status item, uv 3.14.7 and 3.13.15 did. The
# interpreter version is not the variable; the build is.
MIN_AFFECTED_MACOS = 26


def _macos_major(mac_ver: str | None = None) -> int | None:
    """Major version of the running macOS, or None if it cannot be read."""
    raw = platform.mac_ver()[0] if mac_ver is None else mac_ver
    head = raw.split(".")[0]
    return int(head) if head.isdigit() else None


def framework_build_warning(framework: str | None = None, install_method: str | None = None,
                            mac_ver: str | None = None) -> str | None:
    """Text to show when this interpreter cannot draw a status item.

    Returns None wherever the menu bar is known to work. Both halves of the condition matter: the
    evidence is a framework build *on macOS 26*, and framework builds draw fine on earlier releases;
    gating on the build alone would nag every Homebrew user on macOS 14 or 15, on every launch and
    in the service log on every restart.

    Nothing here can fix the incompatibility. The point is that it fails silently, with a healthy
    process and empty logs, so it is worth one line. The remedies reinstall the way this copy was
    installed: from GitHub, a package index or the codex-swap checkout (``upgrade.install_command``).
    """
    fw = getattr(sys, "_framework", "") if framework is None else framework
    if not fw:
        return None

    major = _macos_major(mac_ver)
    if major is None or major < MIN_AFFECTED_MACOS:
        return None

    if install_method is None:
        from .upgrade import _detect_install_method

        install_method = _detect_install_method()

    from .upgrade import install_command
    if install_method == "uv":
        command, from_checkout = install_command("[menubar]", method="uv", options="--managed-python")
        remedy = f"  From your codex-swap checkout: {command}" if from_checkout else f"  {command}"
    elif install_method == "pipx":
        command, from_checkout = install_command("[menubar]", method="pipx", options="--python <that python>")
        where = ", from your codex-swap checkout" if from_checkout else ""
        remedy = ("  Reinstall against a non-framework interpreter, e.g. one from `uv python install 3.13`"
                  f"{where}:\n  {command}")
    else:
        remedy = "  Reinstall against a non-framework interpreter (uv-managed ones are; Homebrew and python.org are not)."

    return ("This is a framework build of Python, which on macOS 26 has been observed not to draw the menu bar "
            "icon: the process runs and logs nothing, but no status item appears.\n" + remedy)


def missing_extra_message() -> str:
    """What to install when rumps is missing, for the way this copy was installed: from GitHub, a
    package index, or a checkout (the CLI says it before launchd is asked anything; ``run()`` says
    it when the import fails anyway)."""
    from .upgrade import install_command
    command, from_checkout = install_command("[menubar]")
    where = "from your codex-swap checkout " if from_checkout else ""
    return f"The menu bar needs the 'menubar' extra. Install it {where}with: {command}"


def prepare_process(data_dir: Path, *, applications: Path | None = None, current: Path | None = None,
                    execv: Any = None) -> str | None:
    """What ``run()`` does before AppKit is set up (Claude Swap's run, after the rumps import).

    Hop into the wrapper .app, so the status item's owner has a bundle identifier that menu bar
    managers can key on (returns only when staying in this interpreter: already bundled, opted out,
    a framework build, or the bundle could not be built, with that reason). Outside the bundle,
    make sure notifications can resolve an identity. Write this worker's pid and build, so a later
    ``coswap menubar`` or ``coswap upgrade`` can tell an instance of an old build from the installed
    one (never worth failing the start over). Then warn on stderr when this interpreter is known not
    to draw a status item: launchd sends stdout to the .log file, where it would sit in a block
    buffer, and the install output points the user at the .err file.
    """
    from . import app_bundle, launch_agent

    options: dict[str, Any] = {"applications": applications, "current": current}
    if execv is not None:
        options["execv"] = execv
    stayed = app_bundle.maybe_reexec(data_dir, **options)
    if not app_bundle.in_bundle(current):
        ensure_notification_identity(current)
    try:
        launch_agent.write_worker_stamp(data_dir)
    except OSError:
        _logger.debug("could not write the menu bar worker stamp", exc_info=True)
    text = framework_build_warning()
    if text:
        warning(text, file=sys.stderr)
    return stayed


# ---------------------------------------------------------------------------
# Add account (Terminal on `coswap add`) and Open full log
# ---------------------------------------------------------------------------

Runner = Callable[[Sequence[str], "float | None"], subprocess.CompletedProcess]


def _subprocess_runner(argv: Sequence[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=timeout)


# The one function that starts `osascript` (Add account) and `open` (Open full log). Tests replace it:
# both act on the user's real desktop whatever HOME says.
RUNNER: Runner = _subprocess_runner


def add_account_command(program: Sequence[str], environ: Mapping[str, str]) -> str:
    """The shell command Add account runs in a new Terminal window: ``coswap add`` (browser
    sign-in), with this process's profile.

    A Terminal window starts a login shell, which does not inherit the menu bar's environment, so
    the profile variables launchd forwards (``CODEX_HOME``, ``CODEX_MULTI_AUTH_DIR``,
    ``XDG_DATA_HOME``) are set again through ``env``, and those this process lacks are unset, so the
    sign-in lands in the pool the menu shows. Every word is quoted for the shell.
    """
    from .launch_agent import _PROFILE_ENV_KEYS
    unset = [word for name in _PROFILE_ENV_KEYS if name not in environ for word in ("-u", name)]
    assigned = [f"{name}={environ[name]}" for name in _PROFILE_ENV_KEYS if name in environ]
    return " ".join(shlex.quote(word) for word in ("/usr/bin/env", *unset, *assigned, *program, "add"))


def applescript_string(text: str) -> str:
    """``text`` as an AppleScript string literal."""
    escaped = (text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
               .replace("\t", "\\t"))
    return f'"{escaped}"'


def terminal_argv(command: str) -> list[str]:
    """``osascript`` arguments that open a Terminal window running ``command`` and bring it forward."""
    return ["osascript", "-e", 'tell application "Terminal"', "-e", f"do script {applescript_string(command)}",
            "-e", "activate", "-e", "end tell"]


def open_log_argv(log_path: Path) -> list[str]:
    """Reveal the log in Finder (``open -R``); its folder while there is no log yet (Claude Swap's)."""
    target = log_path if log_path.exists() else log_path.parent
    return ["open", "-R", str(target)]


# ---------------------------------------------------------------------------
# The menu model
# ---------------------------------------------------------------------------


@dataclass
class Item:
    """One menu row. No ``action`` greys it out (rumps draws an item without a callback disabled);
    ``children`` makes it a submenu, where None entries are separators; ``role`` "health" marks the
    first row, whose title the app updates in place between rebuilds."""

    title: str
    action: Callable[[], None] | None = None
    checked: bool = False
    tooltip: str | None = None
    children: list[Item | None] | None = None
    role: str = ""


@dataclass
class Menu:
    """The status item's title and its menu (None entries are separators)."""

    title: str
    items: list[Item | None] = field(default_factory=list)


class MenuUI(Protocol):
    """What the app asks of the screen; the rumps binding in :func:`run` implements it."""

    def rebuild(self) -> None: ...

    def set_health_title(self, text: str) -> None: ...

    def set_refresh_interval(self, seconds: int) -> None: ...

    def notify(self, subtitle: str, message: str) -> None: ...

    def alert(self, message: str, *, title: str = APP_NAME, ok: str | None = None,
              cancel: str | None = None) -> int: ...

    def quit(self) -> None: ...


class _Detached:
    """The UI before one is attached: nothing is drawn, every alert is dismissed."""

    def rebuild(self) -> None:
        pass

    def set_health_title(self, text: str) -> None:
        pass

    def set_refresh_interval(self, seconds: int) -> None:
        pass

    def notify(self, subtitle: str, message: str) -> None:
        pass

    def alert(self, message: str, *, title: str = APP_NAME, ok: str | None = None, cancel: str | None = None) -> int:
        return 0

    def quit(self) -> None:
        pass


_TITLE_PCT_LABELS = {"off": "None", "5h": "Session (5h)", "7d": "Weekly (7d)", "both": "Both (5h \u00b7 7d)"}
_INTERVAL_LABELS = {30: "30 seconds", 60: "60 seconds", 300: "5 minutes"}


def _thread_spawn(target: Callable[[], None], name: str) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


def _default_engine(on_event: Callable[[Any], None]) -> Any:
    """The same live engine ``coswap auto`` runs, with the saved ``autoswitch.*`` settings."""
    from .autoswitch import AutoSwitchEngine
    from .settings import load_settings
    return AutoSwitchEngine(None, load_settings(), on_event, dry_run=False)


# What the refresh worker, the engine and a delayed start import lazily. ``MenuBar`` imports them on
# the constructing (main) thread before any of those threads exists: two threads making first imports
# into packages whose __init__ and submodules import each other (``codex_swap.auth``,
# ``codex_swap.proxy``) can deadlock in importlib, which raises _DeadlockError in one of them (seen as
# "auto-switch engine failed to start: unexpected _DeadlockError").
_THREAD_IMPORTS = ("codex_swap.autoswitch", "codex_swap.autoswitch_pool", "codex_swap.auth.refresh",
                   "codex_swap.launch_agent", "codex_swap.local", "codex_swap.mappings", "codex_swap.poll_policy",
                   "codex_swap.pool.store", "codex_swap.runtime_state", "codex_swap.settings", "codex_swap.switcher",
                   "codex_swap.usage", "codex_swap.usage_store")


def _preload_thread_imports() -> None:
    import importlib
    for name in _THREAD_IMPORTS:
        importlib.import_module(name)


def _flush_output() -> None:
    for handler in logging.getLogger("codex-swap").handlers:
        with contextlib.suppress(Exception):
            handler.flush()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


class MenuBar:
    """Claude Swap's MenuBarApp without AppKit: the menu bar's state, the menu it shows, what each
    click does, and the live auto-switch engine it hosts.

    The main thread (rumps' timers and clicks) calls :meth:`on_refresh_tick`, :meth:`on_sync_tick`,
    :meth:`build` and the actions. Snapshots are taken on a worker thread and handed over by
    rebinding plain attributes (``snapshot``, ``_dirty``); engine events are queued under a lock and
    drained on the main thread, which is the only one that calls the UI.

    Every injected part has the production default: ``engine_factory`` builds ``coswap auto``'s
    live engine, ``runner`` starts ``osascript``/``open`` (``menubar.RUNNER``), ``spawn`` starts a
    daemon thread for a refresh or a delayed engine start, ``exit_process`` ends the process after a
    signal.
    """

    def __init__(self, backend: Any, *, data_dir: Path | None = None, settings_path: Path | None = None,
                 log_path: Path | None = None, pool_path: Path | str | None = None,
                 engine_factory: Callable[[Callable[[Any], None]], Any] | None = None, runner: Runner | None = None,
                 spawn: Callable[[Callable[[], None], str], None] | None = None,
                 environ: Mapping[str, str] | None = None, program: Sequence[str] | None = None,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 exit_process: Callable[[int], Any] = os._exit) -> None:
        from .pool import paths
        _preload_thread_imports()
        self.backend = backend
        self.data_dir = data_paths.data_root() if data_dir is None else Path(data_dir)
        self.settings_path = settings_path or data_paths.menubar_settings_path()
        self.log_path = log_path or data_paths.log_path()
        self.pool_path = Path(pool_path if pool_path is not None else paths.pool_path())
        self.settings = MenuBarSettings.load(self.settings_path)
        self.ui: MenuUI = _Detached()
        self.clock = clock
        self._monotonic = monotonic
        self._engine_factory = engine_factory or _default_engine
        self._runner = runner
        self._spawn = spawn or _thread_spawn
        self._environ = os.environ if environ is None else environ
        self._program = list(program) if program is not None else None
        self._exit = exit_process
        # The paced read path, reused across refreshes (Claude Swap's: one SnapshotSource).
        self.snapshot_source = SnapshotSource(backend, clock)
        self.snapshot = EMPTY_SNAPSHOT
        self._dirty = False
        self._snapshot_at = 0.0
        self._refreshing = False
        # Active-change detection: the pool file's mtime, and what was read from it then.
        self._pool_mtime: int | None = None
        self._last_usage_log: dict[str, tuple[float | None, float | None]] = {}
        # The live engine (the one `coswap auto` runs), hosted in a thread while auto-switch is on.
        self._engine: Any = None
        # Engines told to stop whose pin may not be handed back yet.
        self._stopping: list[Any] = []
        # Whether an engine should run (a delayed start checks it), and a start waiting for a
        # predecessor's hand-back.
        self._want_engine = False
        self._starting = False
        self._engine_lock = threading.RLock()
        # Why the engine is not running although auto-switch is on: a failed start or a thread that
        # ended. Shown as the health row's tooltip.
        self._engine_failure: str | None = None
        self._engine_events: list[Any] = []
        self._event_lock = threading.Lock()
        self._engine_errors_surfaced: dict[str, float] = {}
        self._health_attention = False
        self._quitting = False

    # -- lifecycle ------------------------------------------------------------

    def attach(self, ui: MenuUI) -> None:
        self.ui = ui

    def begin(self) -> None:
        """After the first menu is drawn: the first display fetch, and the engine when it is on."""
        self.refresh_async()
        if self.settings.auto_switch_enabled:
            self.start_engine()

    def shutdown(self) -> None:
        """Stop the engine and wait (bounded) for its hand-back. Idempotent; for every way out."""
        self._quitting = True
        self.stop_engine()
        self._await_handbacks(HANDBACK_TIMEOUT_S)

    # -- display refresh -------------------------------------------------------

    def refresh_async(self, full: bool = False) -> None:
        if self._refreshing:
            return  # one worker at a time
        self._refreshing = True
        self._spawn(lambda: self._worker(full), "codex-swap-menubar-refresh")

    def _worker(self, full: bool) -> None:
        # While the engine runs it paces all fetching, so routine display ticks read store-only; an
        # explicit Refresh now (full) still runs a store-governed pass.
        try:
            try:
                snapshot, _store_only = _take_worker_snapshot(self.snapshot_source, full=full,
                                                              has_engine=self._engine is not None)
            except Exception:  # noqa: BLE001 - keep the last good snapshot rather than blanking the menu
                _logger.debug("menubar snapshot failed", exc_info=True)
                return
            self._log_usage(snapshot)
            self.snapshot = snapshot
            self._snapshot_at = self.clock()
            self._dirty = True  # picked up by on_sync_tick on the main thread
        finally:
            self._refreshing = False

    def _log_usage(self, snapshot: MenuSnapshot) -> None:
        """Log each account's limits when they change, de-duped per account on the (5h, 7d)
        percentages so an idle machine doesn't churn the rotating log."""
        now = self.clock()
        for account in snapshot.accounts:
            found = _usage_log_key(account.last_good)
            if found == (None, None) or self._last_usage_log.get(account.key) == found:
                continue
            line = format_usage_log(account.slot, account.last_good, now)
            if line:
                _logger.info(line)
                self._last_usage_log[account.key] = found

    def on_refresh_tick(self) -> None:
        self.refresh_async()

    def on_sync_tick(self) -> None:
        if self._quitting:
            return
        if self._dirty:
            self._dirty = False
            self.ui.rebuild()
        self._detect_active_change()
        self.drain_engine_events()
        self._refresh_health_row()

    def health(self) -> tuple[str, bool]:
        return health_label(auto_enabled=self.settings.auto_switch_enabled,
                            engine_running=self._engine is not None or self._starting,
                            usage_age=active_usage_age(self.snapshot, self.clock()),
                            refresh_interval=self.settings.refresh_interval)

    def _refresh_health_row(self) -> None:
        """Keep the first row current between rebuilds: a refresh that keeps failing never
        rebuilds, so the row would say "read 2m ago" for hours. Text changes go in place; a change
        of state (attention on or off) rebuilds, since the row's action and the title change too."""
        label, attention = self.health()
        if attention != self._health_attention:
            self.ui.rebuild()
        else:
            self.ui.set_health_title(label)

    def _pool_state(self) -> tuple[str | None, tuple[str, ...]] | None:
        """The selected account and the accounts, read from the pool file (no lock, no write)."""
        from .model import identity, selected_index
        from .pool import store
        try:
            pool = store.read_pool(str(self.pool_path))
        except (store.PoolUnreadable, OSError, ValueError):
            return None
        accounts = pool["accounts"] if pool else []
        keys = tuple(identity(account) for account in accounts)
        index = selected_index(pool)
        return (keys[index] if index is not None and 0 <= index < len(keys) else None), keys

    def _detect_active_change(self) -> None:
        """Reflect a switch from any source (the menu, the CLI, an engine, the router) within about a
        second. Claude Swap watches ``~/.claude.json``; here the selection lives in the pool file, so
        its mtime is checked every tick (a stat) and the file is read only when it changed. A
        refresh runs when the selected account, or the set of accounts (an Add from Terminal, a
        remove from the CLI), differs from the menu's."""
        if self._refreshing:
            return  # a worker is in flight; it refreshes the marker
        try:
            mtime = os.stat(self.pool_path).st_mtime_ns
        except OSError:
            return
        if mtime == self._pool_mtime:
            return
        self._pool_mtime = mtime
        seen = self._pool_state()
        shown = (self.snapshot.active_key, tuple(account.key for account in self.snapshot.accounts))
        if seen is not None and seen != shown:
            self.refresh_async()

    # -- the auto-switch engine --------------------------------------------------

    @property
    def engine(self) -> Any:
        """The engine the menu bar hosts now, or None."""
        return self._engine

    def start_engine(self) -> None:
        """Run the live engine (Claude Swap's _start_engine).

        It claims the pins here, before its thread starts, as ``coswap auto`` does, so another live
        engine (``coswap auto``, the dashboard's Auto-switch view going live) or the run-session
        guard is a failed start: a notification and the health row's tooltip, and the pins are never
        taken. A predecessor still handing its pin back (a restart, the toggle off and on again) is
        waited for first, off the main thread: claiming beside it would be refused, since its record
        names this very process.
        """
        with self._engine_lock:
            if self._quitting:
                return
            self._want_engine = True
            if self._engine is not None or self._starting:
                return
            if self._pending_handbacks():
                self._starting = True
                self._spawn(self._start_after_handback, "codex-swap-menubar-engine-start")
                return
            self._start_now()

    def _start_after_handback(self) -> None:
        try:
            if not self._await_handbacks(HANDBACK_TIMEOUT_S):
                with self._engine_lock:
                    if self._want_engine and not self._quitting:
                        self._start_failed("the previous auto-switch engine did not hand its pin back in time")
                return
            with self._engine_lock:
                if self._want_engine and not self._quitting and self._engine is None:
                    self._start_now()
        finally:
            self._starting = False
            self._dirty = True

    def _start_now(self) -> None:
        """Build, claim and start an engine (the engine lock is held)."""
        try:
            engine = self._engine_factory(self._on_engine_event)
            engine.claim()
        except _SAFE_ERRORS as error:
            self._start_failed(str(error))
            return
        except Exception as error:  # noqa: BLE001 - a bad start must never take the menu bar down
            self._start_failed(f"unexpected {type(error).__name__}")
            return
        self._engine = engine
        self._engine_failure = None
        threading.Thread(target=self._run_engine, args=(engine,), name="codex-swap-menubar-auto-switch",
                         daemon=True).start()

    def _start_failed(self, message: str) -> None:
        self._engine_failure = message
        self._dirty = True  # the health row picks it up on the next tick
        self._on_engine_event(EngineStartFailedEvent(message))

    def _run_engine(self, engine: Any) -> None:
        """The engine thread. Whatever ends the loop, tell the main thread which engine ended; it
        decides whether that is still the hosted one. ``run_loop`` hands an owned pin back in its
        own ``finally`` before this returns."""
        error = None
        try:
            engine.run_loop()
        except _SAFE_ERRORS as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - raw messages can carry paths or bodies: the type only
            error = f"unexpected {type(exc).__name__}"
            _logger.debug("auto-switch engine crashed", exc_info=True)
        finally:
            self._on_engine_event(EngineStoppedEvent(engine, error))

    def stop_engine(self) -> None:
        """Stop the hosted engine (Claude Swap's _stop_engine). It stops switching at once and hands
        its pin back on its own thread; :meth:`_await_handbacks` waits for that."""
        with self._engine_lock:
            self._want_engine = False
            engine, self._engine = self._engine, None
            self._engine_failure = None
            if engine is not None:
                engine.stop()
                self._stopping.append(engine)

    def restart_engine(self) -> None:
        """Apply changed core settings (a new threshold) by restarting a running engine. The new one
        starts once the old one has handed its pin back."""
        if self._engine is not None:
            self.stop_engine()
            self.start_engine()

    def _pending_handbacks(self) -> list[Any]:
        """The stopping engines that have not finished (each check is ``stop(wait=True, timeout=0)``)."""
        with self._engine_lock:
            self._stopping = [engine for engine in self._stopping if not engine.stop(wait=True, timeout=0)]
            return list(self._stopping)

    def _await_handbacks(self, timeout: float = HANDBACK_TIMEOUT_S) -> bool:
        """Wait, within ``timeout`` in all, until every stopping engine has handed its pin back.
        Returns whether all did."""
        deadline = self._monotonic() + timeout
        for engine in self._pending_handbacks():
            if not engine.stop(wait=True, timeout=max(0.0, deadline - self._monotonic())):
                _logger.warning("The auto-switch engine did not hand its pin back within %.0f s", timeout)
                return False
        return not self._pending_handbacks()

    def _on_engine_event(self, event: Any) -> None:
        # Runs on the engine thread; must not raise. Queued for the main thread, which surfaces
        # notifications and reacts on the sync tick.
        with self._event_lock:
            self._engine_events.append(event)

    def drain_engine_events(self) -> None:
        with self._event_lock:
            events, self._engine_events = self._engine_events, []
        for event in events:
            kind = event.kind
            if kind == "switch" and not getattr(event, "dry_run", False):
                self.ui.notify("Auto-switched account", event.human())
                self.refresh_async()  # reflect the switch promptly
            elif kind == "account-quarantined":
                self.ui.notify("Account quarantined", event.human())
            elif kind == "all-exhausted":
                self.ui.notify("All accounts exhausted", event.human())
            elif kind == "config-warning":
                # Claude Swap's engine warns once per run about a filter nothing matches; Codex
                # Swap's engine emits none today, and one would be shown the same way.
                self.ui.notify("Configuration warning", event.human())
            elif kind == "error":
                # A failed tick. The engine retries by itself, so say it once per distinct message,
                # then stay quiet for a while.
                if should_surface_engine_error(event, self._engine_errors_surfaced, self._monotonic()):
                    _logger.warning("auto-switch %s", event.human())
                    self.ui.notify("Auto-switch error", event.human())
            elif kind == "engine-start-failed":
                _logger.warning("auto-switch engine failed to start: %s", event.human())
                self.ui.notify("Auto-switch failed to start", event.human())
            elif kind == "engine-stopped":
                # The thread behind the hosted engine ended without the app stopping it.
                if engine_exit_applies(self._engine, event.engine):
                    with self._engine_lock:
                        self._engine = None
                        self._engine_failure = event.human()
                    _logger.warning("auto-switch stopped (%s); the menu bar keeps showing usage but will not "
                                    "switch until it is restarted", self._engine_failure)
                    self.ui.notify("Auto-switch stopped", f"{self._engine_failure}. Open the menu to restart it.")
                    self.ui.rebuild()
                    self.refresh_async()  # display fetching resumes on its own

    def _threshold(self) -> int:
        """The current auto-switch threshold from core settings (for the menu)."""
        try:
            from .settings import load_settings
            return int(load_settings().threshold)
        except Exception:  # noqa: BLE001
            return 0

    # -- the menu ---------------------------------------------------------------------

    def build(self) -> Menu:
        """The title and the menu, from the current state (Claude Swap's rebuild_menu)."""
        label, attention = self.health()
        self._health_attention = attention
        snapshot, now = self.snapshot, self.clock()
        title = format_title(snapshot.active_email, snapshot.active_usage, self.settings, now,
                             alias=snapshot.active_alias, attention=attention)
        account_items: list[Item | None] = []
        for account in snapshot.accounts:
            item = Item(format_account_label(account.slot, account.email, account.display, now,
                                             alias=account.alias or None, disabled=account.disabled,
                                             fetched_at=account.fetched_at),
                        action=self._make_switch_to(account), checked=account.active)
            if isinstance(account.display, str) and account.display != menu_note(account.display):
                item.tooltip = account.display  # the row shows the state; the remedy is a hover away
            account_items.append(item)
        if not account_items:
            account_items.append(Item("No managed accounts"))
        health = Item(label, action=self.on_restart_engine if attention else None, role="health",
                      tooltip=self._engine_failure if attention and self._engine_failure else None)
        return Menu(title, [
            health,
            None,
            *account_items,
            None,
            Item("Rotate to next", self._switch(None)),
            Item("Switch to best", self._switch("best")),
            Item("Next available", self._switch("next-available")),
            None,
            Item("Add account\u2026", self.on_add_account),
            self._disable_menu(),
            self._remove_menu(),
            self._history_menu(),
            None,
            self._settings_menu(),
            Item("Refresh now", self.on_refresh_now),
            Item("Quit", self.on_quit),
        ])

    def _no_accounts(self) -> list[Item | None]:
        return [Item("No managed accounts")]

    def _remove_menu(self) -> Item:
        children: list[Item | None] = [] if self.snapshot.accounts else self._no_accounts()
        for account in self.snapshot.accounts:
            label = (f"{account.slot}  {account.alias}  ({account.email})" if account.alias
                     else f"{account.slot}  {account.email}")
            children.append(Item(label, self._make_remove(account)))
        return Item("Remove account", children=children)

    def _disable_menu(self) -> Item:
        children: list[Item | None] = [] if self.snapshot.accounts else self._no_accounts()
        for account in self.snapshot.accounts:
            name = f"{account.alias}  ({account.email})" if account.alias else account.email
            # A check mark reads as "held out of rotation": the same glyph the active row uses, but
            # here it means disabled, not selected.
            children.append(Item(f"{account.slot}  {name}", self._make_toggle_disabled(account),
                                 checked=account.disabled))
        return Item("Disable / enable account", children=children)

    def _history_menu(self) -> Item:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        entries = parse_switch_history(text)
        children: list[Item | None] = ([Item(line) for line in entries] if entries
                                       else [Item("No switches logged yet")])
        children += [None, Item("Open full log\u2026", self.on_open_log)]
        return Item("Switch history", children=children)

    def _settings_menu(self) -> Item:
        settings = self.settings
        title_pct = Item("Title percentage", children=[
            Item(_TITLE_PCT_LABELS[mode], self._make_title_pct(mode), checked=settings.title_pct == mode)
            for mode in TITLE_PCT_CHOICES])
        interval = Item("Refresh interval", children=[
            Item(_INTERVAL_LABELS[secs], self._make_interval(secs), checked=settings.refresh_interval == secs)
            for secs in REFRESH_CHOICES])
        current = self._threshold()
        threshold = Item("Auto-switch threshold", children=[
            Item(f"{pct}%", self._make_threshold(pct), checked=current == pct) for pct in AUTO_THRESHOLD_CHOICES])
        from . import launch_agent
        # Checked = the plist sits in ~/Library/LaunchAgents, where launchd scans at login. Read from
        # disk on every rebuild, so a change made from the CLI shows here too.
        login = Item("Start at login", self.on_toggle_login, checked=launch_agent.start_at_login_enabled())
        return Item("Settings", children=[
            Item("Show account name in menu bar", self.on_toggle_name, checked=settings.show_account_name),
            title_pct,
            interval,
            Item("Auto-switch accounts", self.on_toggle_autoswitch, checked=settings.auto_switch_enabled),
            threshold,
            None,
            login,
        ])

    # -- actions ------------------------------------------------------------------

    def _guard(self, action: Callable[[], Any]) -> bool:
        """Run an account action, surfacing its refusal in an alert (Claude Swap's _guard). A
        ``BackendError``'s message is the command's own; anything else gets a generic one, since raw
        messages can carry paths or response text."""
        try:
            action()
            return True
        except (BackendError, SelectionError) as error:
            self.ui.alert(str(error))
        except Exception as error:  # noqa: BLE001
            from .cli import GENERIC_ERROR
            _logger.warning("Menu bar action failed: %s", type(error).__name__)
            self.ui.alert(GENERIC_ERROR)
        return False

    def _slot_of(self, account: MenuAccount) -> int:
        """The slot to act on, re-checked against the pool: slots are positions here, so a reorder or
        a removal since the menu was built must not redirect the click to another account."""
        rows = self.backend.snapshot().accounts
        if 1 <= account.slot <= len(rows) and rows[account.slot - 1].ref == account.ref:
            return account.slot
        self.refresh_async()
        raise BackendError(MENU_STALE)

    @staticmethod
    def _quietly(action: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a command's function without its terminal output (which names accounts by email)."""
        with contextlib.redirect_stdout(io.StringIO()):
            return action(*args, **kwargs)

    def _notify_switched(self) -> None:
        from .switcher import FOLLOWUP
        self.ui.notify("Account switched", FOLLOWUP)

    def _run_switch(self, command: Callable[[], dict | None]) -> None:
        """A switch through the command's own path (``--json``, so nothing is printed or prompted),
        after any pending hand-back. A switch, or a pin of the selected account, says "Account
        switched"; a command that switched nothing says why."""
        self._await_handbacks()
        result: dict = {}
        if self._guard(lambda: result.update(command() or {})):
            if result.get("switched") or result.get("reason") in ("pinned", "activated"):
                self._notify_switched()
            else:
                self.ui.notify("No switch", str(result.get("message", "")))
            self.refresh_async()

    def _make_switch_to(self, account: MenuAccount) -> Callable[[], None]:
        def action() -> None:
            from . import switcher
            self._run_switch(lambda: switcher.switch_to(self.backend, str(self._slot_of(account)), as_json=True))
        return action

    def _switch(self, strategy: str | None) -> Callable[[], None]:
        def action() -> None:
            from . import switcher
            self._run_switch(lambda: switcher.switch(self.backend, strategy=strategy, as_json=True))
        return action

    def _make_remove(self, account: MenuAccount) -> Callable[[], None]:
        def action() -> None:
            from . import switcher
            if self.ui.alert(f"Remove account {account.slot}?", title="Remove account", ok="Remove",
                             cancel="Cancel") != 1:  # 1 == OK
                return
            self._await_handbacks()
            if self._guard(lambda: self._quietly(switcher.remove_account, self.backend, str(self._slot_of(account)),
                                                 assume_yes=True)):
                self.refresh_async()
        return action

    def _make_toggle_disabled(self, account: MenuAccount) -> Callable[[], None]:
        target = not account.disabled  # this row's current state; selecting it flips it

        def action() -> None:
            from . import switcher
            self._await_handbacks()
            if self._guard(lambda: self._quietly(switcher.set_disabled, self.backend, str(self._slot_of(account)),
                                                 target)):
                self.refresh_async()
        return action

    def _run(self, argv: Sequence[str]) -> subprocess.CompletedProcess | None:
        runner = self._runner or RUNNER
        try:
            return runner(list(argv), COMMAND_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as error:
            _logger.warning("Could not run %s: %s", argv[0], type(error).__name__)
            return None

    def on_add_account(self) -> None:
        """Add account: browser sign-in through ``coswap add`` in a new Terminal window (Claude Swap
        reads the current Claude Code login instead). The menu shows the account once the pool
        changes."""
        from . import launch_agent
        program = self._program or launch_agent.resolve_program()
        command = add_account_command(program, self._environ)
        done = self._run(terminal_argv(command))
        if done is None or done.returncode != 0:
            self.ui.alert(f"Couldn't open Terminal. To add an account, run this in a terminal:\n\n{command}")

    def on_open_log(self) -> None:
        self._run(open_log_argv(self.log_path))

    def on_refresh_now(self) -> None:
        self.refresh_async(full=True)  # an explicit user refresh: a store-governed pass

    def on_quit(self) -> None:
        """Quit: stop the engine, wait (bounded) for its hand-back, then leave. launchd keeps a
        cleanly quit menu bar down until the next login."""
        self.shutdown()
        self.ui.quit()

    def terminate(self, signum: int) -> None:
        """SIGTERM (launchd stopping the job), SIGHUP or SIGINT: stop the engine, wait (bounded) for
        its hand-back, then end the process with status 128 + signal. That exit is unsuccessful, as
        dying by the signal is, so launchd's ``KeepAlive: {SuccessfulExit: false}`` restarts a menu
        bar a stray ``kill`` ended, while a bootout stays down. (A ``kickstart -k`` restart that kills
        harder leaves a dead owner, which the new worker's start recovers.)"""
        self._quitting = True
        self.stop_engine()
        if not self._await_handbacks(SIGNAL_HANDBACK_TIMEOUT_S):
            _logger.warning("Quitting on a signal before the auto-switch engine handed its pin back; the next "
                            "coswap command hands it back")
        _flush_output()
        self._exit(128 + signum)

    def _save_and_rebuild(self) -> None:
        self.settings.save(self.settings_path)
        self.ui.rebuild()

    def on_toggle_name(self) -> None:
        self.settings.show_account_name = not self.settings.show_account_name
        self._save_and_rebuild()

    def _make_title_pct(self, mode: str) -> Callable[[], None]:
        def action() -> None:
            self.settings.title_pct = mode
            self._save_and_rebuild()
        return action

    def _make_interval(self, seconds: int) -> Callable[[], None]:
        def action() -> None:
            # The display refresh only, as in Claude Swap: the engine keeps autoswitch.intervalSeconds.
            self.settings.refresh_interval = seconds
            self.ui.set_refresh_interval(seconds)
            self._save_and_rebuild()
        return action

    def on_toggle_login(self) -> None:
        """Move the plist between its two homes; launchd is not touched, so the app whose menu was
        just clicked keeps running either way."""
        from . import launch_agent
        enabled = not launch_agent.start_at_login_enabled()
        try:
            launch_agent.set_start_at_login(enabled, data_dir=self.data_dir)
        except (BackendError, OSError) as error:
            self.ui.alert(f"Couldn't change Start at login: {error}")
            return
        self.ui.rebuild()

    def on_toggle_autoswitch(self) -> None:
        self.settings.auto_switch_enabled = not self.settings.auto_switch_enabled
        self.settings.save(self.settings_path)
        if self.settings.auto_switch_enabled:
            self.start_engine()
        else:
            self.stop_engine()
        self.ui.rebuild()

    def on_restart_engine(self) -> None:
        """The health row's click while auto-switch is on but not running."""
        self._engine_failure = None
        self.start_engine()
        self.ui.rebuild()

    def _make_threshold(self, pct: int) -> Callable[[], None]:
        def action() -> None:
            from .settings import set_setting
            try:
                set_setting("autoswitch.threshold", str(pct))
            except (BackendError, OSError, ValueError) as error:
                self.ui.alert(f"Couldn't set threshold: {error}")
                return
            self.restart_engine()  # apply immediately if running
            self.ui.rebuild()
        return action


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------


class TerminationWatch:
    """Turns SIGTERM, SIGHUP and SIGINT into one call of ``on_signal(signum)`` on a watcher thread.

    A Python signal handler runs only when the main thread next executes Python, and the menu bar's
    main thread lives in Cocoa's run loop, returning to Python only for a timer or a click (and not
    at all while a modal alert is up). So the handlers here do nothing themselves: the signal's
    number reaches a pipe (``signal.set_wakeup_fd``) the moment it arrives, and a daemon thread
    reading that pipe makes the call. The handlers' job is to keep the default action (death on the
    spot, which would leave the pin in place) away. Install and uninstall on the main thread.
    """

    def __init__(self, on_signal: Callable[[int], None], signals: Sequence[str] = TERMINATE_SIGNALS) -> None:
        self._on_signal = on_signal
        self._names = tuple(signals)
        self._previous: dict[int, Any] = {}
        self._previous_fd: int | None = None
        self._fds: tuple[int, int] | None = None
        self._fired = False
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def install(self) -> bool:
        if self._fds is not None or threading.current_thread() is not threading.main_thread():
            return False
        read_fd, write_fd = os.pipe()
        os.set_blocking(write_fd, False)
        try:
            self._previous_fd = signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
        except (ValueError, OSError):
            os.close(read_fd)
            os.close(write_fd)
            return False
        self._fds = (read_fd, write_fd)
        for name in self._names:
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            with contextlib.suppress(OSError, ValueError):
                self._previous[signum] = signal.signal(signum, self._handler)
        self.thread = threading.Thread(target=self._watch, args=(read_fd,), name="codex-swap-menubar-signals",
                                       daemon=True)
        self.thread.start()
        return True

    def retake(self) -> None:
        """Put this watch's handlers back (main thread). rumps' ``App.run`` calls PyObjC's
        ``AppHelper.installMachInterrupt()``, which hands SIGINT to ``NSApp.terminate_``; the app runs
        this from rumps' ``before_start`` event, right after that, so SIGINT keeps the hand-back."""
        if self._fds is None or threading.current_thread() is not threading.main_thread():
            return
        for signum in self._previous:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signum, self._handler)

    def uninstall(self) -> None:
        if self._fds is None or threading.current_thread() is not threading.main_thread():
            return
        for signum, handler in self._previous.items():
            with contextlib.suppress(OSError, ValueError, TypeError):
                signal.signal(signum, handler if handler is not None else signal.SIG_DFL)
        self._previous = {}
        with contextlib.suppress(ValueError, OSError):
            signal.set_wakeup_fd(self._previous_fd if self._previous_fd is not None else -1)
        _read_fd, write_fd = self._fds
        self._fds = None
        os.close(write_fd)  # the watcher reads EOF, closes its end and ends

    def _handler(self, signum: int, _frame: object) -> None:
        self._fire(signum)  # usually the watcher thread got there first

    def _watch(self, read_fd: int) -> None:
        try:
            while True:
                try:
                    data = os.read(read_fd, 64)
                except OSError:
                    return
                if not data:
                    return
                for signum in data:
                    if signum in self._previous:
                        self._fire(signum)
        finally:
            with contextlib.suppress(OSError):
                os.close(read_fd)

    def _fire(self, signum: int) -> None:
        with self._lock:
            if self._fired:
                return
            self._fired = True
        self._on_signal(signum)


# ---------------------------------------------------------------------------
# The rumps binding
# ---------------------------------------------------------------------------


def _set_tooltip(item: Any, text: str) -> None:
    """Attach ``text`` as the row's hover tooltip; NSMenuItem carries one natively."""
    ns_item = getattr(item, "_menuitem", None)
    if ns_item is not None and hasattr(ns_item, "setToolTip_"):
        ns_item.setToolTip_(text)


def _purge_callbacks(rumps: Any, menu: Any) -> None:
    """Stop a rumps memory leak (Claude Swap's): rumps registers each item's callback in the
    process-global ``NSApp._ns_to_py_and_callback``, but ``Menu.clear()`` never removes them, so
    rebuilding the whole menu on every refresh would leak every item forever. Walk the native NSMenu
    tree (the Python dict is keyed by title and drops same-title items). A future rumps that renames
    the private attribute degrades to leaking again, never to a crash."""
    registry = getattr(getattr(getattr(rumps, "rumps", None), "NSApp", None), "_ns_to_py_and_callback", None)
    native = getattr(menu, "_menu", None)
    if registry is None or native is None:
        return

    def purge(nsmenu: Any) -> None:
        for ns_item in nsmenu.itemArray():
            registry.pop(ns_item, None)
            submenu = ns_item.submenu()
            if submenu is not None:
                purge(submenu)

    purge(native)


def _materialize(rumps: Any, entry: Item) -> Any:
    callback = None
    if entry.action is not None:
        action = entry.action

        def callback(_sender: Any) -> None:
            action()
    item = rumps.MenuItem(entry.title, callback=callback)
    item.state = 1 if entry.checked else 0
    for child in entry.children or ():
        item.add(None if child is None else _materialize(rumps, child))
    if entry.tooltip:
        _set_tooltip(item, entry.tooltip)
    return item


def _build_app(rumps: Any, controller: MenuBar) -> Any:
    """The rumps App over ``controller``: it draws what :meth:`MenuBar.build` returns and forwards
    the timers and clicks. Nothing else lives here."""

    class MenuBarApp(rumps.App):  # type: ignore[misc, name-defined]
        def __init__(self) -> None:
            super().__init__(ICON, quit_button=None)
            self.controller = controller
            self._health_item: Any = None
            controller.attach(self)
            self.rebuild()
            # The display refresh on the user's interval, plus a fast UI-sync tick that applies
            # snapshots and engine events on the main thread.
            self.refresh_timer = rumps.Timer(self._on_refresh_timer, controller.settings.refresh_interval)
            self.refresh_timer.start()
            self.sync_timer = rumps.Timer(self._on_sync_timer, 1)
            self.sync_timer.start()
            controller.begin()

        def _on_refresh_timer(self, _timer: Any) -> None:
            controller.on_refresh_tick()

        def _on_sync_timer(self, _timer: Any) -> None:
            controller.on_sync_tick()

        # The controller's UI

        def rebuild(self) -> None:
            model = controller.build()
            self.title = model.title
            _purge_callbacks(rumps, self.menu)
            self.menu.clear()
            self._health_item = None
            items: list[Any] = []
            for entry in model.items:
                if entry is None:
                    items.append(None)
                    continue
                item = _materialize(rumps, entry)
                if entry.role == "health":
                    self._health_item = item
                items.append(item)
            self.menu = items

        def set_health_title(self, text: str) -> None:
            if self._health_item is not None and self._health_item.title != text:
                self._health_item.title = text

        def set_refresh_interval(self, seconds: int) -> None:
            # rumps 0.4.0's Timer.interval setter is a no-op while running unless a full interval has
            # elapsed; stop/start forces the new cadence at once.
            self.refresh_timer.stop()
            self.refresh_timer.interval = seconds
            self.refresh_timer.start()

        def notify(self, subtitle: str, message: str) -> None:
            rumps.notification(APP_NAME, subtitle, message)

        def alert(self, message: str, *, title: str = APP_NAME, ok: str | None = None,
                  cancel: str | None = None) -> int:
            return rumps.alert(title=title, message=message, ok=ok, cancel=cancel)

        def quit(self) -> None:
            rumps.quit_application()

    return MenuBarApp()


def run(backend: Any = None) -> int:
    """Entry point for ``coswap menubar --foreground`` and launchd's worker. Blocks until Quit."""
    try:
        import rumps  # lazy: an optional dependency, imported only when launching
        import AppKit  # ships with rumps (pyobjc-framework-Cocoa)
    except ImportError as error:
        # This module is import-safe without rumps by design, so the CLI's checks can never see a
        # missing extra that slipped past them; the failure lands here, as the error the CLI renders.
        raise BackendError(missing_extra_message()) from error

    if backend is None:
        from .local import LocalBackend
        backend = LocalBackend()
    data_dir = data_paths.data_root()
    # The bundle hop first (it may exec), then the notification identity, the worker stamp and the
    # framework warning.
    prepare_process(data_dir)
    # rumps never sets an activation policy, so under a framework Python the process launches as a
    # regular app with a "Python" icon in the Dock. Accessory keeps the status item and dialogs but
    # stays out of the Dock and the Cmd-Tab switcher.
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    controller = MenuBar(backend, data_dir=data_dir)
    watch = TerminationWatch(controller.terminate)
    watch.install()  # before the engine can start
    events = getattr(rumps, "events", None)
    if events is not None:
        # rumps' App.run hands SIGINT to Cocoa (installMachInterrupt) and then emits before_start:
        # take it back. Every termination of the app (Quit, a logout, anything that ends the run loop
        # through NSApp.terminate_) emits before_quit first: hand the pin back there too.
        events.before_start.register(watch.retake)
        events.before_quit.register(controller.shutdown)
    try:
        _build_app(rumps, controller).run()
    finally:
        # Quit already waited; an exit that bypassed it (an exception out of the run loop) waits here.
        controller.shutdown()
        watch.uninstall()
    return 0
