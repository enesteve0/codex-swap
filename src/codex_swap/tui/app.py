"""The Textual dashboard: Claude Swap-style screens over the shared Codex account pool.

The layout, keys and feedback follow Claude Swap 1.2.0's TUI (tui/app.py and tui/dashboard.py,
realiti4/claude-swap, MIT): an accounts panel over a nested menu, full-card Switch and Watch screens,
the Auto-switch view (autoview.py), the remove confirmation (modals.ConfirmModal), toasts for
results, an output modal for a failed action, the status text and the row flash. Backend calls
block, so they run in Textual thread workers and hand results back with `call_from_thread`. Only the
newest snapshot read is applied, one edit runs at a time (another one asked for meanwhile says
"Another action is still running"), and every list highlight follows its account rather than its
position.

Like Claude Swap's app, a 3-second tick re-reads the snapshot and asks the shared usage store for
usage; the store decides whether anything is actually fetched, so the tick rate never sets the
request rate. While the Auto-switch view is up its engine is the only fetcher, and the tick reads the
store without fetching.

The app keeps every auto-switch engine an Auto-switch view started until it has finished. A live
engine owns the pins it writes and hands them back when it stops, so the app's later pool writes and
every way out of the app (Quit, Ctrl+C, sign-in, SIGHUP when the terminal closes, SIGTERM) wait for
that hand-back first, off the UI thread.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import threading
import time
from dataclasses import replace
from functools import partial
from typing import Any, Callable, Literal

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.reactive import reactive
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Footer, ListView, Static

from .. import settings, switcher
from ..accounts_meta import org_tag_shown
from ..backend import THEMES, Backend, BackendError, LoginRequest, Snapshot, Theme
from ..format import duration_text
from ..model import Operation, Quota, Row, key, workspace_tag
from .appearance import Background
from .autoview import AutoScreen
from .base import CodexScreen, Polling
from .modals import ConfirmModal, OutputModal
from .widgets import (DARK_THEME, EMPTY_HINT, LIGHT_THEME, LOADING_TEXT, AccountItem, AccountList, AccountsPanel,
                      MenuItem, ModeRow, Plan, display_name, row_name, shown_quota)

View = Literal["home", "switch", "watch", "auto", "add", "toggle", "remove", "theme"]
VIEWS: tuple[View, ...] = ("home", "switch", "watch", "auto", "add", "toggle", "remove", "theme")
MENU_VIEWS = ("home", "add", "toggle", "remove", "theme")
ACCOUNT_MENUS = ("add", "toggle", "remove")

# The eight actions; "…" marks the ones that ask more.
ROOT_MENU: tuple[tuple[str, str], ...] = (
    ("Switch account…", "switch"), ("Watch accounts", "watch"), ("Auto-switch view", "auto"),
    ("Add account…", "add"), ("Disable / enable account…", "toggle"), ("Remove account…", "remove"),
    ("Theme…", "theme"), ("Quit", "quit"),
)
ADD_INDEX = 3
CRUMBS = {"home": "menu", "add": "add account", "toggle": "disable / enable", "remove": "remove account",
          "theme": "theme"}
BACK = "← back"
# Claude Swap's POLL_INTERVAL_S. The usage store paces requests (at most one per account per three
# minutes, slower when idle), so a tick usually reads the store without a request.
TICK_SECONDS = 3.0
# Claude Swap's status text: the snapshot's age stays hidden while polling is healthy and shows as
# "snapshot 2m ago" from SNAPSHOT_AGE_NOTE_S; a usage pass that has run a whole tick
# (REFRESHING_NOTE_S, its POLL_INTERVAL_S) shows as "refreshing 4s". Recomputed every STATUS_SECONDS.
SNAPSHOT_AGE_NOTE_S = 60.0
REFRESHING_NOTE_S = TICK_SECONDS
STATUS_SECONDS = 1.0
# Rows the dashboard keeps beside the accounts panel so the whole main menu stays on screen: the badge
# row with its margin (2), the menu title with its margin (2), the menu's top padding (1), the eight
# entries and the footer (1). The panel keeps at least its padding, border, the card and a count line.
MENU_ROWS = 2 + 2 + 1 + len(ROOT_MENU) + 1
PANEL_MIN_ROWS = 3 + 3 + 1
CHANGE_NOTICES = {"auto": "Automatic selection is on.", "remove": "Saved account removed. Its chats are still in Codex.",
                  "enable": "Account enabled.", "disable": "Account disabled."}
CHANGE_FAILED = "Could not save the account change."
# Claude Swap's _start_action refusal while another action runs.
BUSY = "Another action is still running"
# Claude Swap's action labels, which title a failure's output modal ("<label> — failed").
BEST_LABEL = "Switch (best)"
REMOVE_TEXT = "Remove account {slot} ({email} {tag})?\n\nIts saved login is deleted. Its chats stay in Codex."
UNREADABLE = "Saved accounts could not be read. Check the Codex account store."
USAGE_FAILED = "Usage refresh unavailable. Cached readings are still shown."
THEME_FAILED = "Could not save the theme."
# The longest an exit or a later pool write waits for an auto-switch engine to hand its pin back. A
# stopping engine finishes its current tick first: a usage request (5 s timeout) or a token refresh.
HANDBACK_TIMEOUT_S = 30.0
# After a SIGHUP or SIGTERM, the hand-back done, the process ends this long after the graceful exit
# was asked for even if that exit cannot finish (a closed terminal can stall the output thread).
SIGNAL_EXIT_GRACE_S = 5.0
TERMINATE_SIGNALS = ("SIGHUP", "SIGTERM")

_logger = logging.getLogger("codex-swap")


def _clock() -> float:
    """Wall-clock seconds for the status text (a seam for tests)."""
    return time.time()


class DashboardScreen(CodexScreen):
    """The accounts panel over the menu. The arrows drive the menu; submenus nest with breadcrumbs."""

    POLL = "usage"
    # Claude Swap 1.2.0's dashboard keys: q quits from anywhere on the dashboard, submenus included
    # (through the app's quit, which waits for an auto-switch engine's hand-back); Escape and ← go
    # back a level without a footer hint.
    BINDINGS = [
        Binding("s", "app.open('switch')", "Switch accounts"),
        Binding("w", "app.open('watch')", "Watch"),
        Binding("escape,left", "menu_back", "Back", show=False),
        Binding("q", "app.quit", "Quit"),
        Binding("g", "app.open('auto')", "Auto view", show=False),
        Binding("f", "app.refresh_usage", "Refresh usage", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    def __init__(self, menu: str = "home") -> None:
        super().__init__()
        self._stack: list[str] = ["home"] if menu == "home" else ["home", menu]
        self._shown: list[tuple[str, str, object]] = []
        self._first_load_seen = False
        self._lock = asyncio.Lock()

    @property  # type: ignore[override]
    def view(self) -> str:
        return self._stack[-1]

    def compose(self) -> ComposeResult:
        yield ModeRow()
        yield AccountsPanel(id="accounts-panel")
        yield Static("", id="menu-title", markup=False)
        yield ListView(id="menu")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#menu", ListView).focus()
        self.watch(self.app, "revision", self._redraw)

    def on_resize(self, event: events.Resize) -> None:
        # The panel takes what the main menu leaves; rows that do not fit are counted instead.
        panel = self.query_one(AccountsPanel)
        panel.styles.max_height = max(PANEL_MIN_ROWS, event.size.height - MENU_ROWS)

    async def _redraw(self, _revision: int = 0) -> None:
        app = self.codex
        self.query_one(ModeRow).show(app.snapshot)
        self.query_one(AccountsPanel).refresh(layout=True)
        self._update_title()
        await self._render_menu()
        if not self._first_load_seen and not app.loading:
            self._first_load_seen = True
            # An empty pool starts on Add account, the only action that can help.
            if app.snapshot is not None and not app.snapshot.accounts and self.view == "home":
                self.query_one("#menu", ListView).index = ADD_INDEX

    def _update_title(self) -> None:
        self.query_one("#menu-title", Static).update(" › ".join(CRUMBS[view] for view in self._stack))

    def _entries(self) -> list[tuple[str | tuple[str, str], str, object]]:
        """The current menu's rows. An account row is (name, tail): a narrow terminal shortens the
        name and keeps the tail, such as "   → disable", whole."""
        app, view = self.codex, self.view
        if view == "home":
            return [(label, "menu", target) for label, target in ROOT_MENU]
        rows = app.accounts
        if view in ACCOUNT_MENUS and app.loading:
            # Built once the accounts are read: a placeholder "← back" would otherwise keep the cursor
            # when the real entries arrive, instead of starting on the first account.
            return []
        entries: list[tuple[str | tuple[str, str], str, object]]
        if view == "add":
            entries = [("Add new account", "add", None)]
            # Codex-only (browser sign-in), with the workspace tag under ui.orgTag like every account view.
            entries += [(f"Sign in again · #{row.slot} {display_name(row)}"
                         + (f" {workspace_tag(row.workspace)}" if app.tag_shown(row) else ""), "add", row) for row in rows]
        elif view == "toggle":
            # Claude Swap's disable entries, which carry no workspace tag.
            entries = [((row_name(row, show_tag=False),
                         f"{'' if row.enabled else '  (disabled)'}   → {'disable' if row.enabled else 'enable'}"),
                        "toggle", row) for row in rows]
        elif view == "remove":
            # Claude Swap's remove entries, with the workspace tag under ui.orgTag.
            entries = [(row_name(row, app.tag_shown(row)), "remove", row) for row in rows]
        else:
            # Claude Swap's theme entries: dark, light and auto, the saved one marked.
            entries = [(f"{'●' if theme == app.theme_choice else ' '} {theme}", "theme", theme) for theme in THEMES]
        return [*entries, (BACK, "back", None)]

    async def _render_menu(self, index: int | None = None) -> None:
        """Rebuild the menu when its entries change, keeping the cursor on the same entry (or `index`)."""
        async with self._lock:
            entries = self._entries()
            menu = self.query_one("#menu", ListView)
            if index is None and entries == self._shown:
                return
            current = menu.highlighted_child
            kept = current.ident if isinstance(current, MenuItem) else None
            previous = menu.index
            await menu.clear()
            items = [MenuItem(label, kind, target, muted=kind == "back") for label, kind, target in entries]
            await menu.extend(items)
            self._shown = entries
            if not items:
                return
            idents = [item.ident for item in items]
            if index is not None:
                menu.index = index
            elif kept in idents:
                menu.index = idents.index(kept)
            else:
                menu.index = min(previous or 0, len(items) - 1)

    async def _open(self, view: str) -> None:
        self._stack.append(view)
        self.refresh_bindings()
        self._update_title()
        if view in ACCOUNT_MENUS:
            self.codex.reload()  # Pickers act on the current pool, which may have changed.
        await self._render_menu(index=0)

    async def _back(self) -> None:
        if len(self._stack) > 1:
            self._stack.pop()
            self.refresh_bindings()
            self._update_title()
            await self._render_menu(index=0)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        item, app = event.item, self.codex
        if not isinstance(item, MenuItem):
            return
        target: Any = item.target
        if item.kind == "back":
            await self._back()
        elif item.kind == "menu":
            if target == "quit":
                app.quit_app()
            elif target in SCREEN_TYPES:
                app.action_open(target)
            else:
                await self._open(target)
        elif item.kind == "add":
            app.sign_in(target)
        elif item.kind == "toggle":
            # Claude Swap's toggle: the change starts and the menu goes back at once; a failure opens
            # the output modal there.
            app.change("disable" if target.enabled else "enable", target)
            await self._back()
        elif item.kind == "remove":
            app.push_screen(remove_confirmation(target), partial(self._confirmed, target))
        elif item.kind == "theme":
            app.choose_theme(target)
            await self._back()

    def _confirmed(self, row: Row, confirmed: bool | None) -> None:
        # Claude Swap's removal starts and stays in this submenu; the removed account leaves the list
        # when the snapshot is re-read.
        if confirmed:
            self.codex.change("remove", row)

    async def action_menu_back(self) -> None:
        await self._back()

    def action_cursor_down(self) -> None:
        self.query_one("#menu", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#menu", ListView).action_cursor_up()


def _list_note(app: CodexSwapApp) -> str:
    return LOADING_TEXT if app.loading else "" if app.accounts else EMPTY_HINT


def action_label(action: Operation, row: Row | None) -> str:
    """Claude Swap's label for an account action ("Switch to account 2", "Disable account 3")."""
    slot = row.slot if row is not None else "?"
    return {"switch": f"Switch to account {slot}", "enable": f"Enable account {slot}",
            "disable": f"Disable account {slot}", "remove": f"Remove account {slot}"}.get(action, "Automatic selection")


def remove_confirmation(row: Row) -> ConfirmModal:
    """Claude Swap's remove confirmation (Remove first and focused, y confirms, n or Escape cancels),
    naming the exact account and workspace, with Codex's wording: the saved login goes, the chats stay."""
    return ConfirmModal(REMOVE_TEXT.format(slot=row.slot, email=row.email, tag=workspace_tag(row.workspace)),
                        title="Remove account", yes_label="Remove")


class SwitchScreen(CodexScreen):
    """Every account full-size; Enter (or a click) pins the highlighted one and leaves at once, as in
    Claude Swap: the result arrives as a toast on the dashboard."""

    POLL = "usage"
    view = "switch"
    BINDINGS = [
        # Priority, so the footer shows it; the list's own Enter would otherwise take it. It delegates
        # back to the list's cursor, so Enter and a click take the same path.
        Binding("enter", "select_highlighted", "Switch", priority=True),
        # Claude Swap's Best pick: the best strategy's choice, pinned as a manual switch.
        Binding("b", "app.switch_best", "Best pick"),
        Binding("escape,q,s", "back", "Back"),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Static("", id="list-title", markup=False)
        yield Static("", id="list-note", markup=False)
        yield AccountList(id="accounts")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(AccountList).focus()
        self.watch(self.app, "revision", self._redraw)
        self.codex.reload()  # Pickers act on the current pool, which may have changed.

    async def _redraw(self, _revision: int = 0) -> None:
        app = self.codex
        self.query_one("#list-title", Static).update("switch to which account?")
        note = self.query_one("#list-note", Static)
        note.update(_list_note(app))
        note.display = bool(_list_note(app))
        await self.query_one(AccountList).show(app.accounts, armed=True, home=app.selected_key,
                                               stamps=app.reading_stamps())

    def action_select_highlighted(self) -> None:
        self.query_one(AccountList).action_select_cursor()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, AccountItem) and self.app.screen is self:
            self.codex.change("switch", event.item.row)
            self.app.pop_screen()

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_cursor_down(self) -> None:
        self.query_one(AccountList).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one(AccountList).action_cursor_up()


class WatchScreen(CodexScreen):
    """A live monitor of every account, hands-off by default.

    `s` arms selection (the cursor appears on the selected account); Enter then pins the highlighted
    account and stays here. Escape first disarms, then leaves.
    """

    POLL = "usage"
    AUTO_FOCUS = ""  # Monitor mode has no cursor, so nothing takes focus.
    WATCH_TITLE = "watching all accounts"
    SELECT_TITLE = "switch to which account? · enter confirm · esc cancel"
    BINDINGS = [
        Binding("s", "toggle_select", "Switch"),
        Binding("enter", "select_highlighted", "Confirm", priority=True),
        Binding("f", "app.refresh_usage", "Refresh", show=False),
        Binding("escape,q", "back", "Back"),
        Binding("down,j", "nav_down", show=False),
        Binding("up,k", "nav_up", show=False),
    ]

    view = "watch"

    def __init__(self) -> None:
        super().__init__()
        self.selecting = False

    def compose(self) -> ComposeResult:
        yield Static("", id="list-title", markup=False)
        yield Static("", id="list-note", markup=False)
        yield AccountList(id="accounts")
        yield Footer()

    def on_mount(self) -> None:
        self.watch(self.app, "revision", self._redraw)
        self.codex.reload()

    async def _redraw(self, _revision: int = 0) -> None:
        app = self.codex
        self._update_title()
        note = self.query_one("#list-note", Static)
        note.update(_list_note(app))
        note.display = bool(_list_note(app))
        await self.query_one(AccountList).show(app.accounts, armed=self.selecting, home=app.selected_key,
                                               stamps=app.reading_stamps())

    def _update_title(self) -> None:
        """Claude Swap's title: "watching all accounts", then the app's status text when there is any
        ("snapshot 2m ago", "refreshing 4s")."""
        app = self.codex
        if self.selecting:
            title = self.SELECT_TITLE
        else:
            title = f"{self.WATCH_TITLE} · {app.refresh_status}" if app.refresh_status else self.WATCH_TITLE
        self.query_one("#list-title", Static).update(title)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "select_highlighted" and not self.selecting:
            return False  # Hidden and inert until selection is armed.
        return True

    def _set_selecting(self, on: bool) -> None:
        self.selecting = on
        listview = self.query_one(AccountList)
        if on:
            keys = [key(row.ref) for row in self.codex.accounts]
            home = self.codex.selected_key
            listview.index = keys.index(home) if home in keys else 0 if keys else None
            listview.focus()
        else:
            listview.index = None
            self.set_focus(None)
        self._update_title()
        self.refresh_bindings()

    def action_toggle_select(self) -> None:
        self._set_selecting(not self.selecting)

    def action_select_highlighted(self) -> None:
        if self.selecting:
            self.query_one(AccountList).action_select_cursor()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if not self.selecting:
            return  # A stray click while only watching.
        if isinstance(event.item, AccountItem):
            self._set_selecting(False)  # Stay here and keep watching.
            self.codex.change("switch", event.item.row)

    def action_back(self) -> None:
        if self.selecting:
            self._set_selecting(False)
        else:
            self.app.pop_screen()

    def action_nav_down(self) -> None:
        listview = self.query_one(AccountList)
        if self.selecting:
            listview.action_cursor_down()
        else:
            listview.scroll_down(animate=False)

    def action_nav_up(self) -> None:
        listview = self.query_one(AccountList)
        if self.selecting:
            listview.action_cursor_up()
        else:
            listview.scroll_up(animate=False)


SCREEN_TYPES: dict[str, type[CodexScreen]] = {"switch": SwitchScreen, "watch": WatchScreen, "auto": AutoScreen}


def _wait_for(engines: Any) -> None:
    """Wait, within HANDBACK_TIMEOUT_S in all, until each engine has stopped and handed its pin back."""
    deadline = time.monotonic() + HANDBACK_TIMEOUT_S
    for engine in engines:
        if not engine.stop(wait=True, timeout=max(0.0, deadline - time.monotonic())):
            _logger.warning("An auto-switch engine did not hand its pin back within %.0f s", HANDBACK_TIMEOUT_S)


class CodexSwapApp(App[LoginRequest]):
    """Runs until Quit (returns None) or a sign-in choice (returns the LoginRequest)."""

    CSS_PATH = "codex_swap.tcss"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        # Ctrl+C quits from any view, as in the Ink dashboard.
        Binding("ctrl+c", "quit", show=False, priority=True),
        # Priority, so it also reaches the confirmation modal, which hides the app's other bindings.
        Binding("ctrl+t", "cycle_theme", "Theme", priority=True),
    ]
    # Bumped whenever something on screen may change; every screen redraws from the app's state.
    revision: reactive[int] = reactive(0)

    def __init__(self, backend: Backend, initial_view: View = "home", notice: str = "", *,
                 theme: Theme | None = None, background: Background | None = None) -> None:
        super().__init__()
        if initial_view not in VIEWS:
            raise ValueError(f"Unknown dashboard view: {initial_view}")
        self.backend = backend
        self.initial_view: View = initial_view
        self.notice = notice
        self.background = background
        self.theme_choice: Theme = theme if theme in THEMES else "auto"
        self._theme_settled = theme in THEMES
        self.snapshot: Snapshot | None = None
        self.live_quotas: dict[str, Quota] = {}
        self.loading = True
        self.busy = False
        # Claude Swap's status text (Watch's title): when the last snapshot was read, and when the
        # running usage pass started.
        self.refresh_status = ""
        self._snapshot_at: float | None = None
        self._pass_started_at: float | None = None
        # Whether a usage pass has been applied yet: the first readings to arrive are the list's
        # starting point, not an update, so they never flash.
        self._usage_seen = False
        self._generation = 0
        self._read_failing = False
        self._usage_failing = False
        self._mounted = False
        self._poll_mode: Polling | None = None
        self._cancel: threading.Event | None = None
        self._poll_timer: Timer | None = None
        self._querying = False  # A usage pass (snapshot plus the store) is running.
        self._reading = False  # A tick's snapshot-only read is running.
        self._force_next = False
        self._theme_lock = threading.Lock()
        self._theme_generation = 0
        # The auto-switch lines, drawn as ticks on the selected card's bars (Claude Swap loads them
        # once at startup too; the Auto-switch view re-syncs them). Unreadable settings: defaults.
        try:
            loaded = settings.load_settings()
            self.threshold_pct: float | None = loaded.threshold
            self.weekly_threshold_pct: float | None = loaded.weekly_threshold
        except Exception:  # noqa: BLE001 - the tick is cosmetic
            self.threshold_pct, self.weekly_threshold_pct = None, None
        # ui.orgTag, read once at startup as Claude Swap's app does: when rows draw the workspace tag.
        try:
            self.org_tag = settings.load_ui_settings().org_tag
        except Exception:  # noqa: BLE001 - the tag is cosmetic
            self.org_tag = "auto"
        # Auto-switch engines started by an Auto-switch view and not finished yet, and those of
        # them already stopping (their hand-back running in a worker). Changed on the UI thread only.
        self._engines: list[Any] = []
        self._releasing: list[Any] = []
        self._quitting = False
        self._saved_handlers: dict[int, Any] | None = None
        self._signalled = False

    def get_default_screen(self) -> Screen:
        return DashboardScreen(self.initial_view if self.initial_view in MENU_VIEWS else "home")

    def on_mount(self) -> None:
        self.register_theme(DARK_THEME)
        self.register_theme(LIGHT_THEME)
        self.theme = self._resolved_theme()
        if self.notice:
            self.notify(self.notice, markup=False)
        if self.initial_view in SCREEN_TYPES:
            # Stacked over the dashboard, so Escape lands there rather than exiting.
            self.push_screen(SCREEN_TYPES[self.initial_view]())
        if not self._theme_settled:
            self.run_worker(self._load_theme, thread=True)
        self.reload()
        self.set_interval(STATUS_SECONDS, self._update_refresh_status)
        # Polling starts only now, from the screen on top, so `coswap auto` never begins a usage
        # cycle for the dashboard underneath it.
        self._mounted = True
        self.set_polling(getattr(self.screen, "POLL", None))

    def on_unmount(self) -> None:
        self._stop_polling()
        self._restore_signal_handlers()

    async def on_event(self, event: events.Event) -> None:
        # While a quit waits for an engine's hand-back, only Ctrl+C (leave at once) gets through: no
        # other key and no mouse event (a click on a row, a button or a footer key acts like a key).
        if self._quitting and ((isinstance(event, events.Key) and event.key != "ctrl+c")
                               or isinstance(event, events.MouseEvent)):
            return
        await super().on_event(event)

    # State the screens read

    @property
    def view(self) -> str:
        """The current screen or dashboard menu ("home", "add", …, "switch", "watch", "auto", "confirm",
        "output")."""
        return getattr(self.screen, "view", "") or "home"

    @property
    def accounts(self) -> list[Row]:
        return self.snapshot.accounts if self.snapshot is not None else []

    @property
    def selected_key(self) -> str | None:
        selected = self.snapshot.selected if self.snapshot is not None else None
        return key(selected.ref) if selected is not None else None

    def quota(self, row: Row) -> Quota | None:
        """The reading a card shows: live usage merged over the cached quota."""
        cached = self.snapshot.quotas.get(key(row.ref)) if self.snapshot is not None else None
        return shown_quota(self.live_quotas.get(key(row.ref)), cached)

    def plan(self, row: Row) -> Plan | None:
        """The plan the stored reading named and when that reading was fetched, as `coswap list` shows
        it (codex-multi-auth's cached quota names no plan; Backend.usage keeps the stored one)."""
        stored = self.live_quotas.get(key(row.ref))
        if stored is None or not stored.plan_type:
            return None
        return stored.plan_type, (stored.plan_at if stored.plan_at is not None else stored.observed_at) / 1000

    def last_error(self, row: Row) -> str | None:
        """Why the stored reading's last request failed (a usage_store failure kind), for the card's
        "usage unavailable · …" note. Read from the live reading, as the plan is: the merge with the
        cached quota keeps no display-only field."""
        stored = self.live_quotas.get(key(row.ref))
        return stored.last_error if stored is not None else None

    def error_code(self, row: Row) -> str | None:
        """The code the server named with that failure ("token_revoked", ...), read the same way."""
        stored = self.live_quotas.get(key(row.ref))
        return stored.error_code if stored is not None else None

    def reading_stamps(self) -> dict[str, float | None] | None:
        """Each account's shown reading time, by model.key: what the row flash compares. None until the
        first usage pass has been applied."""
        if not self._usage_seen:
            return None
        stamps: dict[str, float | None] = {}
        for row in self.accounts:
            quota = self.quota(row)
            stamps[key(row.ref)] = quota.observed_at if quota is not None else None
        return stamps

    def tag_shown(self, row: Row) -> bool:
        """Whether ``ui.orgTag`` draws ``row``'s workspace tag in any dashboard view (Claude Swap's
        app.tag_shown): on always, off never, auto only when another saved account has its email."""
        return org_tag_shown(self.org_tag, row.email, [other.email for other in self.accounts])

    def _touch(self) -> None:
        self.revision += 1

    # Navigation

    def action_open(self, view: str) -> None:
        screen_type = SCREEN_TYPES[view]
        if not isinstance(self.screen, screen_type):
            self.push_screen(screen_type())

    def quit_app(self, result: LoginRequest | None = None) -> None:
        """Every exit stops polling first, including the hand-off to sign-in.

        An auto-switch engine still running or stopping hands its pin back before the app exits: the
        engines stop at once and the wait runs in a worker, so the screen never freezes. A second
        quit (Ctrl+C) while it waits leaves at once; the process still ends only after the hand-back,
        whose thread the interpreter joins on the way out.
        """
        self._stop_polling()
        if self._quitting or not self._engines:
            self.exit(result)
            return
        self._quitting = True
        engines = list(self._engines)
        for engine in engines:
            engine.stop()
        self.run_worker(partial(self._exit_after_handback, engines, result), thread=True, group="handback")

    def _exit_after_handback(self, engines: list[Any], result: LoginRequest | None) -> None:
        _wait_for(engines)
        self._call(self.exit, result)

    async def action_quit(self) -> None:
        self.quit_app()

    def sign_in(self, row: Row | None) -> None:
        """Leave so the CLI can run browser sign-in in the plain terminal, then relaunch the dashboard.
        Like Claude Swap's add actions, refused while another action runs."""
        if self._refuse_while_busy():
            return
        self.quit_app(LoginRequest(row.ref if row is not None else None))

    # Auto-switch engines (the Auto-switch view's thread worker)

    def adopt_engine(self, engine: Any) -> None:
        """Keep an engine an Auto-switch view started until it has finished, and while any exists,
        hand its pin back on SIGHUP and SIGTERM too."""
        self._engines.append(engine)
        self._install_signal_handlers()

    def release_engine(self, engine: Any) -> None:
        """Stop an engine as its view goes away. It stops switching at once; the wait for its hand-back
        (``stop(wait=True)``) runs in a worker. Idempotent."""
        engine.stop()
        if engine in self._releasing or engine not in self._engines:
            return
        self._releasing.append(engine)
        if self.is_running:  # Else the app is closing: run_dashboard waits (stop_engines).
            self.run_worker(partial(self._await_release, engine), thread=True, group="handback")

    def _await_release(self, engine: Any) -> None:
        _wait_for([engine])
        self._call(self._engine_finished, engine)

    def _engine_finished(self, engine: Any) -> None:
        for registry in (self._releasing, self._engines):
            if engine in registry:
                registry.remove(engine)
        if not self._engines:
            self._restore_signal_handlers()
        self.reload()  # The pool may be back in automatic mode.

    def wait_for_handbacks(self) -> None:
        """From a worker: wait until every engine already stopping has handed its pin back, so a pool
        write the user asks for next lands after it."""
        _wait_for(tuple(self._releasing))

    def stop_engines(self) -> None:
        """Stop every engine and wait for its hand-back, blocking. For after the app has exited (an exit
        that did not go through quit_app), and for the signal handler."""
        engines = tuple(self._engines)
        for engine in engines:
            engine.stop()
        _wait_for(engines)

    def _install_signal_handlers(self) -> None:
        """SIGHUP (the terminal closed) and SIGTERM end the process at once by default, which would
        leave a live engine's pin in place: codex-multi-auth alone never restores it. Textual 8.2
        installs handlers only for SIGTSTP and SIGCONT, so these are free. Main thread only."""
        if self._saved_handlers is not None or threading.current_thread() is not threading.main_thread():
            return
        saved: dict[int, Any] = {}
        for name in TERMINATE_SIGNALS:
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                saved[signum] = signal.signal(signum, self._on_terminate_signal)
            except (OSError, ValueError):
                continue
        self._saved_handlers = saved

    def _restore_signal_handlers(self) -> None:
        saved, self._saved_handlers = self._saved_handlers, None
        if not saved or threading.current_thread() is not threading.main_thread():
            return
        for signum, handler in saved.items():
            try:
                signal.signal(signum, handler if handler is not None else signal.SIG_DFL)
            except (OSError, ValueError, TypeError):
                pass

    def _on_terminate_signal(self, signum: int, _frame: object) -> None:
        """SIGHUP or SIGTERM: stop every engine and wait (bounded) for its hand-back, then exit.

        This runs on the main thread between bytecodes, even while the event loop is stuck (a closed
        terminal can block the output queue), so the hand-back never depends on the loop: engine
        events reach the screen by post_message, which only queues. Then the app exits gracefully,
        which restores a terminal that is still there; a watchdog ends the process if that exit
        cannot finish.
        """
        if self._signalled:
            return
        self._signalled = True
        self.stop_engines()

        def watchdog() -> None:
            time.sleep(SIGNAL_EXIT_GRACE_S)
            os._exit(128 + signum)

        threading.Thread(target=watchdog, name="codex-swap-signal-exit", daemon=True).start()
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._signal_exit)
            except RuntimeError:  # The loop has already closed.
                pass

    def _signal_exit(self) -> None:
        self._stop_polling()
        self.exit()

    # Best pick (the Switch screen's b)

    def action_switch_best(self) -> None:
        """Claude Swap's Best pick: the best strategy's choice (raw headroom, strictly better than the
        current account, earliest slot on ties), applied as a manual switch with its notice."""
        if self._refuse_while_busy():
            return
        self.busy = True
        self.run_worker(partial(self._apply_best, tuple(self._releasing)), thread=True)

    def _apply_best(self, releasing: tuple[Any, ...]) -> None:
        _wait_for(releasing)
        try:
            target, message = switcher.best_pick(self.backend)
        except BackendError as error:
            self._call(self._change_failed, BEST_LABEL, str(error))
            return
        except Exception:  # noqa: BLE001 - raw system or upstream details never reach the screen
            self._call(self._change_failed, BEST_LABEL, CHANGE_FAILED)
            return
        if target is None:
            self._call(self._no_switch, message)
        else:
            self._apply_change("switch", target, (), label=BEST_LABEL)

    def _no_switch(self, message: str) -> None:
        self.busy = False
        self.notify(message, title="No switch", severity="warning", markup=False)

    # Worker plumbing: bodies run in threads, callbacks run on the event loop.

    def _call(self, callback: Callable[..., Any], *args: Any) -> Any:
        """From a worker thread, run `callback` on the event loop unless the app has stopped."""
        if not self.is_running:
            return None
        return self.call_from_thread(lambda: callback(*args) if self.is_running else None)

    call_in_app = _call

    def reload(self) -> None:
        """Re-read the snapshot in a worker."""
        self.run_worker(self._read_snapshot, thread=True)

    def _read_snapshot(self) -> None:
        generation = self._call(self._next_generation)
        if generation is None:
            return
        try:
            snapshot: Snapshot | None = self.backend.snapshot()
        except Exception:
            snapshot = None
        self._call(self._snapshot_read, generation, snapshot)

    def _next_generation(self) -> int:
        self._generation += 1
        return self._generation

    def _snapshot_read(self, generation: int, snapshot: Snapshot | None) -> None:
        # Only the newest read wins, so a slow older read cannot overwrite a fresher one.
        if generation != self._generation:
            return
        if snapshot is None:
            if not self._read_failing:
                self.notify(UNREADABLE, severity="error", markup=False)
            self._read_failing = True
        else:
            self._read_failing = False
            self.snapshot = snapshot
            self._snapshot_at = _clock()
        self.loading = False
        self._update_refresh_status()
        self._touch()

    # Edits

    def _refuse_while_busy(self) -> bool:
        """Claude Swap's single-flight rule: while one action runs, another says so and does nothing."""
        if self.busy:
            self.notify(BUSY, severity="warning", markup=False)
        return self.busy

    def change(self, action: Operation, row: Row | None) -> None:
        """Apply one edit in a worker. While one runs, another is refused with a toast (BUSY), as in
        Claude Swap. Nothing on screen marks a running edit."""
        if self._refuse_while_busy():
            return
        self.busy = True
        self.run_worker(partial(self._apply_change, action, row, tuple(self._releasing)), thread=True)

    def _apply_change(self, action: Operation, row: Row | None, releasing: tuple[Any, ...], *,
                      label: str | None = None) -> None:
        # An engine that is still handing its pin back goes first, so this edit is never undone by it.
        _wait_for(releasing)
        label = label or action_label(action, row)
        try:
            self.backend.change(action, row.ref if row is not None else None)
        except BackendError as error:  # Written for users.
            self._call(self._change_failed, label, str(error))
        except Exception:  # Raw system or upstream details never reach the screen.
            self._call(self._change_failed, label, CHANGE_FAILED)
        else:
            self._read_snapshot()
            self._call(self._changed, action, row)

    def _changed(self, action: Operation, row: Row | None) -> None:
        self.busy = False
        if action == "switch" and row is not None:
            # Claude Swap's switch toast, which names the email only.
            self.notify(f"Switched to {row.email}", title="Switch", markup=False)
        else:
            self.notify(CHANGE_NOTICES[action], markup=False)
        self._touch()

    def _change_failed(self, label: str, message: str) -> None:
        """Claude Swap's failed action: an output modal titled "<action> — failed" with the error, here
        the backend's message written for users or a generic one."""
        self.busy = False
        self.push_screen(OutputModal(f"{label} — failed", f"Error: {message}"))
        # Show the current entries so the user can choose again.
        self.reload()
        self._touch()

    # Themes: auto follows the terminal background probed before Textual started (dark when unknown).

    def _resolved_theme(self) -> str:
        """Claude Swap's _resolved_theme: dark or light as set; auto → the detected background → dark."""
        tone = (self.background or "dark") if self.theme_choice == "auto" else self.theme_choice
        return f"codex-swap-{tone}"

    def _load_theme(self) -> None:
        try:
            theme = self.backend.theme()
        except Exception:
            return
        if theme in THEMES:
            self._call(self._theme_loaded, theme)

    def _theme_loaded(self, theme: Theme) -> None:
        if not self._theme_settled:  # A choice made meanwhile wins.
            self.theme_choice = theme
            self.theme = self._resolved_theme()
            self._touch()

    def choose_theme(self, theme: Theme) -> None:
        """Apply a theme at once and save it in a worker (no preview: what is chosen is saved)."""
        self.theme_choice, self._theme_settled = theme, True
        self.theme = self._resolved_theme()
        self.notify(f"Theme: {theme}", markup=False)
        self._theme_generation += 1
        self.run_worker(partial(self._save_theme, theme, self._theme_generation), thread=True)
        self._touch()

    def _save_theme(self, theme: Theme, generation: int) -> None:
        # One save at a time; a newer choice supersedes a save that has not started, so the last choice is kept.
        with self._theme_lock:
            if generation != self._theme_generation:
                return
            try:
                self.backend.set_theme(theme)
            except Exception:  # The theme stays for this session; only the save failed.
                self._call(self._theme_save_failed)

    def _theme_save_failed(self) -> None:
        self.notify(THEME_FAILED, severity="error", markup=False)

    def action_cycle_theme(self) -> None:
        """Ctrl+T: Claude Swap's cycle, dark → light → auto → dark, each step saved."""
        self.choose_theme(THEMES[(THEMES.index(self.theme_choice) + 1) % len(THEMES)])

    # Polling: every TICK_SECONDS, the snapshot plus the usage store while the dashboard, Switch or Watch
    # is shown; the snapshot plus the store without any fetch while the Auto-switch view is (its engine
    # is the only fetcher, Claude Swap's store-only lane); nothing once the app quits.

    def set_polling(self, mode: Polling | None) -> None:
        """Called as each screen becomes current; the same mode keeps the running cycle."""
        if not self._mounted or mode == self._poll_mode:
            return
        self._stop_polling()
        self._poll_mode = mode
        if mode is None:
            return
        self._cancel = threading.Event()
        self._querying = self._reading = False
        self._poll_timer = self.set_interval(TICK_SECONDS, self._observe)
        self._observe()

    def _stop_polling(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
        if self._poll_timer is not None:
            self._poll_timer.stop()
        self._cancel = None
        self._poll_timer = None
        self._poll_mode = None
        self._force_next = False
        if self._pass_started_at is not None:
            self._pass_started_at = None
            self._update_refresh_status()

    def action_refresh_usage(self) -> None:
        if self._poll_mode == "usage":
            self.notify("Refreshing usage…", timeout=2)
            self._observe(force=True)

    def _observe(self, force: bool = False) -> None:
        """One tick: a usage pass (store-only on the Auto-switch view) when none is running, else a
        snapshot-only read, so other processes' changes still show while a slow pass runs."""
        cancel = self._cancel
        if cancel is None:
            return
        if not self._querying:
            # One pass at a time, so usage requests never exceed the backend's own concurrency.
            store_only = self._poll_mode == "store"
            if store_only:
                force = False
            else:
                force, self._force_next = force or self._force_next, False
                self._pass_started_at = _clock()
            self._querying = True
            self.run_worker(partial(self._poll, cancel, force, store_only), thread=True)
            return
        if force:
            self._force_next = True  # The refresh key while a pass runs: the next pass forces.
        if not self._reading:
            self._reading = True
            self.run_worker(partial(self._read_only, cancel), thread=True)

    def _read_only(self, cancel: threading.Event) -> None:
        try:
            self._read_snapshot()
        finally:
            self._call(self._read_done, cancel)

    def _read_done(self, cancel: threading.Event) -> None:
        if cancel is self._cancel:
            self._reading = False

    def _poll(self, cancel: threading.Event, force: bool, store_only: bool = False) -> None:
        try:
            self._read_snapshot()
            if not cancel.is_set():
                found = self.backend.usage(cancel, force=force, store_only=store_only)
                if not cancel.is_set():
                    self._call(self._merge_quotas, cancel, found)
        except Exception:
            if not cancel.is_set():
                self._call(self._usage_failed, cancel)
        finally:
            self._call(self._polled, cancel)

    def _merge_quotas(self, cancel: threading.Event, found: dict[str, Quota]) -> None:
        # A miss without any reading keeps the prior one, marked stale, instead of blanking it. (The store
        # already keeps an account's last good reading through a failed request.)
        if cancel is not self._cancel:
            return
        old = self.live_quotas
        self.live_quotas = {id_: replace(old[id_], unavailable=True, last_error=quota.last_error,
                                         error_code=quota.error_code)
                            if quota.unavailable and not (quota.five_hour or quota.weekly) and id_ in old else quota
                            for id_, quota in found.items()}
        self._usage_seen = True
        self._usage_failing = False
        self._touch()

    def _usage_failed(self, cancel: threading.Event) -> None:
        # One toast per outage, not one per tick.
        if cancel is self._cancel and not self._usage_failing:
            self._usage_failing = True
            self.notify(USAGE_FAILED, severity="error", markup=False)

    def _polled(self, cancel: threading.Event) -> None:
        if cancel is self._cancel:
            self._querying = False
            self._pass_started_at = None
            self._update_refresh_status()
            self._touch()

    def _update_refresh_status(self) -> None:
        """Claude Swap's status text: "snapshot 2m ago" once the shown snapshot is SNAPSHOT_AGE_NOTE_S
        old (polling has stalled), "refreshing 4s" while a usage pass has run for a tick or more."""
        parts: list[str] = []
        now = _clock()
        if self._snapshot_at is not None:
            age = max(0.0, now - self._snapshot_at)
            if age >= SNAPSHOT_AGE_NOTE_S:
                parts.append(f"snapshot {duration_text(age)} ago")
        if self._pass_started_at is not None:
            elapsed = now - self._pass_started_at
            if elapsed >= REFRESHING_NOTE_S:
                parts.append(f"refreshing {duration_text(elapsed)}")
        status = " · ".join(parts)
        if status != self.refresh_status:
            self.refresh_status = status
            self._touch()
