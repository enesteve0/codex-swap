"""Live auto-switch screen: the real engine, visualized.

Ported from Claude Swap's tui/autoview.py (realiti4/claude-swap, MIT). Runs the auto-switch engine
(``autoswitch.AutoSwitchEngine``) in a thread worker and renders its typed events. Opens in
**dry-run**: opening a view never starts switching accounts on its own; going live is an explicit,
confirmed action. The engine's own state file (shared cooldown, quarantine list, ownership record,
state lock) makes it safe to run alongside a `coswap auto` loop.

The selected account's full card sits on top (the dashboard's panel widget, with the threshold
tick); this screen adds the engine badge and summary line, the ranked switch candidates and the
decision log. While it is up, the app's poller reads the usage store without fetching: the engine
is the only fetcher. The engine runs only while this screen is up, as in Claude Swap.

Codex differences (docs/ARCHITECTURE.md, "Dashboard"):

- One engine per screen: ``l`` switches it between dry-run and live (``set_live``) instead of
  starting a new one, because a live engine owns the pins it writes.
- Leaving the screen stops the engine at once and hands an engine-owned pin back to automatic
  selection when the pool was automatic before (``CodexSwapApp.release_engine``). That wait runs
  off the UI thread, and the app's later pool writes and every exit wait for it.
- Engine events reach the screen by ``post_message``, which never waits for the UI thread: the UI
  thread itself may be waiting for this engine's hand-back (a SIGHUP or SIGTERM handler).
- The PINNED/AUTOMATIC line, the router's reason and ``a`` (back to automatic selection) are
  Codex-only: Claude Swap has no automatic mode.
"""
from __future__ import annotations

from dataclasses import replace
from functools import partial
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Footer, RichLog, Static
from textual.worker import Worker, WorkerState

from ..autoswitch import AutoSwitchEvent, pct_label
from ..backend import BackendError
from ..lines import binding_window
from ..model import Row, key
from ..poll_policy import relevant_windows
from ..settings import SETTING_SPECS
from .base import CodexScreen
from .modals import ConfirmModal
from .widgets import DARK, AccountsPanel, ModeRow, Palette, state_note

_EVENT_ROLES = {
    "switch": "accent",
    # Codex-only: a stopping live engine handed its pin back (the CLI loop styles it like a switch).
    "automatic-restored": "accent",
    "error": "sev_warn",
    "account-quarantined": "sev_warn",
    "all-exhausted": "sev_crit",
}
_QUIET_KINDS = {"poll", "no-switch", "sleep", "account-unquarantined"}

GO_LIVE_TEXT = ("Go live? Codex Swap will pin another account automatically when the threshold is "
                "reached. Leaving this screen returns the pool to automatic selection if it was "
                "automatic.\n\n(Same behavior as running `coswap auto` in a terminal.)")
NOT_STARTED = "Auto-switch could not start."


def clock_stamp() -> str:
    """HH:MM:SS local-time stamp for the event log, as the CLI loop prints it."""
    import time
    return time.strftime("%H:%M:%S")


def event_text(event: AutoSwitchEvent, *, palette: Palette = DARK) -> Text:
    """Log line for one engine event, styled like the CLI's human renderer."""
    role = _EVENT_ROLES.get(event.kind)
    if role is not None:
        style = getattr(palette, role)
    else:
        style = palette.muted if event.kind in _QUIET_KINDS else palette.foreground
    text = Text()
    text.append(f"{clock_stamp()}  ", style=palette.muted)
    text.append(event.human(), style=style)
    return text


class EngineEvent(Message):
    """One engine event, handed from the engine's thread to the screen."""

    bubble = False

    def __init__(self, event: AutoSwitchEvent) -> None:
        super().__init__()
        self.event = event


class AutoScreen(CodexScreen):
    POLL = "store"
    view = "auto"
    BINDINGS = [
        Binding("l", "toggle_live", "Go live / dry-run"),
        Binding("t", "adjust_threshold", "Threshold"),
        Binding("left", "threshold_step(-1)", "-1%"),
        Binding("right", "threshold_step(1)", "+1%"),
        Binding("enter", "adjust_done", "Done"),
        # Codex-only, shown while the pool is pinned.
        Binding("a", "automatic", "Automatic"),
        Binding("escape,q", "back", "Back"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._engine: Any = None
        self._settings: Any = None
        # Session-only threshold adjustment (t, then arrows). Never written to settings.json.
        # ``_configured_threshold`` is the mount-time file value the screen reverts to on exit;
        # ``_entry_threshold`` the value when adjust mode was entered (applied and logged only on a
        # net change).
        self._adjusting = False
        self._configured_threshold: float | None = None
        self._entry_threshold: float | None = None
        self._pinned = False
        self._left = False

    def compose(self) -> ComposeResult:
        yield AccountsPanel(compact=False, id="auto-active-panel")
        with Vertical(id="auto-top"):
            with Horizontal(id="auto-title-row"):
                yield Static(" DRY-RUN ", id="engine-badge", classes="dry", markup=False)
                yield Static("", id="auto-summary", markup=False)
            yield ModeRow()
            yield Static("", id="auto-reason", markup=False)
            yield Static("", id="candidates", markup=False)
        yield RichLog(id="event-log", highlight=False, markup=False, wrap=True)
        yield Footer()

    # -- lifecycle ----------------------------------------------------------

    def on_mount(self) -> None:
        app = self.codex
        try:
            self._engine = app.backend.auto_engine(self._emit_from_thread)
        except Exception:  # noqa: BLE001 - the view still shows the pool without an engine
            self._engine = None
            app.notify(NOT_STARTED, severity="error", markup=False)
        if self._engine is not None:
            self._settings = self._engine.settings
            # The bar tick reads app.threshold_pct, loaded once at app start: sync it to the fresh
            # file value so bars and engine agree, and remember that value for leaving.
            self._configured_threshold = self._settings.threshold
            app.threshold_pct = self._settings.threshold
            app.weekly_threshold_pct = self._settings.weekly_threshold
        self.watch(app, "revision", self._redraw)
        if self._engine is not None:
            self._start_engine()

    def on_unmount(self) -> None:
        # Popped by any path, or the app closing: the engine stops and hands its pin back.
        self._leave()

    def _leave(self) -> None:
        if self._left:
            return
        self._left = True
        if self._engine is not None:
            self.codex.release_engine(self._engine)
        # A session threshold must not outlive the engine it steered.
        if self._configured_threshold is not None:
            self.codex.threshold_pct = self._configured_threshold

    def action_back(self) -> None:
        if self._adjusting:
            self._end_adjust()
            return
        self._leave()
        self.app.pop_screen()

    def _redraw(self, _revision: int = 0) -> None:
        app = self.codex
        snapshot = app.snapshot
        self.query_one(AccountsPanel).refresh(layout=True)
        self.query_one(ModeRow).show(snapshot)
        reason = self.query_one("#auto-reason", Static)
        reason.update(snapshot.reason if snapshot is not None else "")
        reason.display = bool(snapshot is not None and snapshot.reason)
        self._update_summary()
        self._update_badge()
        self._update_candidates()
        pinned = snapshot is not None and snapshot.mode == "pinned"
        if pinned != self._pinned:
            self._pinned = pinned
            self.refresh_bindings()

    # -- keys -----------------------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("threshold_step", "adjust_done") and not self._adjusting:
            return False  # Hidden and inert until adjust mode is armed.
        if action == "automatic":
            return self._pinned
        if action in ("toggle_live", "adjust_threshold") and self._engine is None:
            return False
        return True

    def action_automatic(self) -> None:
        """Codex-only: clear the pin (the dashboard's change). A live engine that owned that pin
        sees a user change, so its stop leaves the pool alone."""
        snapshot = self.codex.snapshot
        if snapshot is not None and snapshot.mode == "pinned":
            self.codex.change("auto", None)

    # -- threshold adjust mode ------------------------------------------------

    def action_adjust_threshold(self) -> None:
        if self._adjusting:
            self._end_adjust()
            return
        self._adjusting = True
        self._entry_threshold = self._settings.threshold
        self._update_summary()
        self.refresh_bindings()

    def action_adjust_done(self) -> None:
        if self._adjusting:
            self._end_adjust()

    def action_threshold_step(self, delta: float) -> None:
        if not self._adjusting:
            return
        spec = SETTING_SPECS["autoswitch.threshold"]
        assert spec.lo is not None and spec.hi is not None
        self._set_threshold(min(spec.hi, max(spec.lo, self._settings.threshold + delta)))

    def _end_adjust(self) -> None:
        self._adjusting = False
        self._update_summary()
        self.refresh_bindings()
        if self._settings.threshold == self._entry_threshold:
            return  # No net change: nothing to announce, no tick to force.
        if self._engine is not None:
            # Applied once, here: the engine's apply_threshold also wakes it, so a decision at the
            # new value shows now (Claude Swap applies each step and wakes at the end).
            self._engine.apply_threshold(self._settings.threshold)
        self.query_one("#event-log", RichLog).write(Text(
            f"— threshold set to {pct_label(self._settings.threshold)}% for this session —",
            style=self._palette().muted))

    def _set_threshold(self, value: float) -> None:
        if value == self._settings.threshold:
            return
        self._settings = replace(self._settings, threshold=value)
        self.codex.threshold_pct = value
        self.query_one(AccountsPanel).refresh(layout=True)
        self._update_summary()
        # The Next best list ranks by the lines in force, so it follows the session value now.
        self._update_candidates()

    def _palette(self) -> Palette:
        return Palette.from_theme(self.app.current_theme)

    def _update_summary(self) -> None:
        settings = self._settings
        if settings is None:
            self.query_one("#auto-summary", Static).update("auto-switch unavailable")
            return
        palette = self._palette()
        text = Text()
        text.append("auto-switch · ")
        text.append(f"threshold {pct_label(settings.threshold)}%", style=palette.accent if self._adjusting else "")
        if settings.threshold != self._configured_threshold:
            text.append(" (session)", style=palette.muted)
        if settings.weekly_threshold is not None:
            text.append(f" · weekly {pct_label(settings.weekly_threshold)}%")
        text.append(f" · poll every {settings.interval_seconds:.0f}s")
        if self._adjusting:
            text.append("   ← → adjust · enter done", style=palette.muted)
        self.query_one("#auto-summary", Static).update(text)

    # -- engine -------------------------------------------------------------

    def _start_engine(self) -> None:
        engine = self._engine
        self.codex.adopt_engine(engine)
        self.run_worker(engine.run_loop, thread=True, group="engine", exit_on_error=False, name="auto-engine")
        self._update_badge()
        self._log_mode(live=False)

    def _log_mode(self, *, live: bool) -> None:
        mode = "LIVE (will switch accounts)" if live else "DRY-RUN (watching only)"
        self.query_one("#event-log", RichLog).write(Text(f"— engine started: {mode} —", style=self._palette().muted))

    def _emit_from_thread(self, event: AutoSwitchEvent) -> None:
        """The engine's ``on_event``, on the engine's thread. ``post_message`` only queues, so the
        engine never waits for the UI thread."""
        try:
            self.post_message(EngineEvent(event))
        except Exception:  # noqa: BLE001 - the screen or app is tearing down; the event has nowhere to go
            pass

    def on_engine_event(self, message: EngineEvent) -> None:
        if not self.is_attached:
            return
        event = message.event
        self.query_one("#event-log", RichLog).write(event_text(event, palette=self._palette()))
        if event.kind in ("switch", "automatic-restored"):
            self.codex.reload()

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.worker.group == "engine" and event.state is WorkerState.ERROR:
            # Only the type: a raw message can carry paths or response text.
            self.notify(f"Auto-switch engine stopped: {type(event.worker.error).__name__}", severity="error",
                        markup=False)

    def action_toggle_live(self) -> None:
        engine = self._engine
        if engine is None or self._left:
            return
        if engine.dry_run:
            self.app.push_screen(ConfirmModal(GO_LIVE_TEXT, title="Go live", yes_label="Go live"),
                                 self._on_live_confirm)
        else:
            self._set_live(False)

    def _on_live_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._set_live(True)

    def _set_live(self, live: bool) -> None:
        # Claiming the pins reads and writes the engine's state file under its lock: off the UI thread.
        self.run_worker(partial(self._set_live_blocking, live), thread=True, group="engine-control")

    def _set_live_blocking(self, live: bool) -> None:
        engine = self._engine
        app = self.codex
        try:
            if live:
                app.wait_for_handbacks()  # An earlier Auto screen's engine still handing its pin back.
            engine.set_live(live)
        except BackendError as error:  # EngineBusy: another live loop owns the pins. Stay in dry-run.
            app.call_in_app(self._live_refused, str(error))
            return
        except Exception:  # noqa: BLE001 - raw system details never reach the screen
            app.call_in_app(self._live_refused, NOT_STARTED)
            return
        if live and self._left:
            # The screen left while the pins were being claimed: hand back what was just claimed.
            engine.stop(wait=True)
        app.call_in_app(self._live_changed, live)

    def _live_refused(self, message: str) -> None:
        self.notify(message, severity="warning", markup=False)
        self._update_badge()

    def _live_changed(self, live: bool) -> None:
        if not self.is_attached:
            return
        self._update_badge()
        self._log_mode(live=live)

    def _update_badge(self) -> None:
        badge = self.query_one("#engine-badge", Static)
        if self._engine is not None and not self._engine.dry_run:
            badge.update(" LIVE ")
            badge.set_classes("live")
        else:
            badge.update(" DRY-RUN ")
            badge.set_classes("dry")

    # -- candidates -----------------------------------------------------------

    def _update_candidates(self) -> None:
        self.query_one("#candidates", Static).update(self._candidates_text())

    def _candidates_text(self) -> Text:
        """Switch targets ranked by headroom against their own switch lines (best first): the
        engine's own ordering, so the list never disagrees with the account it picks.

        The same windows and lines as the engine: each account's own line (``coswap threshold``, else
        the session threshold), the weekly line, and the session threshold as the ruler every
        account is scored on. Candidates are the accounts a pin could route to (Claude Swap's
        switchable accounts). A login the usage endpoint refused, which the engine never picks, comes
        last with its state ("needs sign-in"), whatever its last reading said. A row names the email
        without a workspace tag, as Claude Swap's does, and a row too wide for the box shortens the
        name so its figure stays whole."""
        app = self.codex
        palette = self._palette()
        settings = self._settings
        threshold = settings.threshold if settings else 90.0
        weekly = settings.weekly_threshold if settings else None
        snapshot = app.snapshot
        selected = snapshot.selected if snapshot is not None else None
        candidates = [row for row in app.accounts if row.routable
                      and (selected is None or key(row.ref) != key(selected.ref))]
        # The box has no width before its first layout; its CSS padding is 2 a side (Claude Swap's budget).
        budget = self.query_one("#candidates", Static).size.width or self.app.size.width - 4
        ranked: list[tuple[float, int, Row, Text]] = []
        for row in candidates:
            line = row.threshold if row.threshold is not None else threshold
            binding = binding_window(relevant_windows(app.quota(row)), line, weekly, scale=threshold)
            head = Text(f"  {row.slot:>2}  ", style=palette.foreground)
            name = Text(row.email, style=palette.foreground)
            tail = Text()
            refused = state_note(row, app.last_error(row))
            if refused is not None:
                tail.append(f"  {refused[1]}", style=palette.sev_warn)
                rank = 1000.0
            elif binding is None:
                tail.append("  usage unknown", style=palette.muted)
                rank = 999.0
            else:
                # The raw pct of the window that binds and, once the lines differ (globally or for
                # this account), the line it is judged against.
                tail.append(f"  {binding.label} {binding.pct:3.0f}% used", style=palette.severity(binding.pct))
                if weekly is not None or row.threshold is not None:
                    tail.append(f" (line {pct_label(binding.line)}%)", style=palette.muted)
                rank = -binding.line_headroom
            if head.cell_len + name.cell_len + tail.cell_len > budget:
                # Too wide: shorten the name, as the dashboard's rows do, so the figure stays whole.
                name.truncate(max(8, budget - head.cell_len - tail.cell_len), overflow="ellipsis")
            entry = Text.assemble(head, name, tail, no_wrap=True, overflow="ellipsis")
            ranked.append((rank, row.slot, row, entry))
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("Next best", style=palette.muted)
        if not ranked:
            text.append("\n  no other switchable accounts", style=palette.muted)
            return text
        for _rank, _slot, _row, entry in sorted(ranked, key=lambda item: (item[0], item[1])):
            text.append("\n")
            text.append(entry)
        return text
