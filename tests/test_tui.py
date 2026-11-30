"""Dashboard behavior through Textual's pilot (ports the TypeScript dashboard tests, plus Python-only checks)."""
from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import AsyncIterator

import pytest
from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import ListView, Static

from autoswitch_fixtures import STARTED, stop_all_engines
from codex_swap.autoswitch import AutoSwitchEngine, AutoSwitchEvent
from codex_swap.autoswitch_pool import PoolSource
from codex_swap.backend import BackendError, LoginRequest, Snapshot, Theme
from codex_swap.format import clock_text
from codex_swap.model import AccountRef, Operation, Quota, Row, Window, key
from codex_swap.settings import AutoSwitchSettings
from codex_swap.tui import CodexSwapApp
from codex_swap.tui.app import ROOT_MENU, UNREADABLE, USAGE_FAILED
from codex_swap.tui.widgets import AccountItem, AccountList, MenuItem

ROWS = [Row(ref=AccountRef(f"record-{i}", workspace), slot=i + 1, email="same@example.test", workspace=workspace,
            health="Ready", enabled=True) for i, workspace in enumerate(["Personal", "Business"])]
STATE = Snapshot(accounts=ROWS, selected=ROWS[0], last_routed=None, mode="pinned")
EMPTY = Snapshot(accounts=[], selected=None, last_routed=None, mode="automatic")
SWAPPED = replace(STATE, accounts=[replace(ROWS[1], slot=1), replace(ROWS[0], slot=2)])


class FixtureBackend:
    """Records every write; tests replace methods to script failures or slow calls."""

    def __init__(self, state: Snapshot = STATE, live: dict[str, Quota] | None = None, theme: Theme = "System") -> None:
        self.state = state
        self.live = live or {}
        self.saved_theme: Theme = theme
        self.actions: list[tuple[str, object]] = []
        self.cancels: list[threading.Event] = []  # One per usage pass.
        self.forced: list[bool] = []
        self.store_only: list[bool] = []  # Per usage pass: whether it was a store-only read.
        self.decided: list[list[Row]] = []
        self.snapshot_reads = 0

    def snapshot(self) -> Snapshot:
        self.snapshot_reads += 1
        return self.state

    def usage(self, cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict[str, Quota]:
        self.cancels.append(cancel)
        self.forced.append(force)
        self.store_only.append(store_only)
        return dict(self.live)

    def fetching_passes(self) -> int:
        """Usage passes that could have fetched (not store-only reads)."""
        return self.store_only.count(False)

    def switch_decisions(self, items: list[Row]) -> dict[str, Quota | str | None]:
        self.decided.append(items)
        return {key(row.ref): self.live.get(key(row.ref)) for row in items}

    def auto_engine(self, on_event: Callable[[AutoSwitchEvent], None]) -> AutoSwitchEngine:
        """A real dry-run engine over the test's empty fixture pool (no account, so no request)."""
        engine = AutoSwitchEngine(PoolSource(), AutoSwitchSettings(), on_event, dry_run=True)
        STARTED.append(engine)
        return engine

    def change(self, action: Operation, target: AccountRef | None) -> None:
        self.actions.append((action, target))

    def add(self, target: AccountRef | None) -> str:
        raise AssertionError("the dashboard never runs sign-in itself")

    def theme(self) -> Theme:
        return self.saved_theme

    def set_theme(self, theme: Theme) -> None:
        self.actions.append(("theme", theme))


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> object:
    yield
    stop_all_engines()


def screen(app: CodexSwapApp) -> str:
    """The text on screen, line by line. List rows' left-border glyph (drawn in the background color
    unless highlighted) is blanked so rows read as the user sees them."""
    return "\n".join(strip.text.replace("█", " ").rstrip() for strip in app.screen._compositor.render_strips())


def toasts(app: CodexSwapApp) -> list[tuple[str, str]]:
    return [(notification.message, notification.severity) for notification in app._notifications]


def messages(app: CodexSwapApp) -> list[str]:
    return [message for message, _ in toasts(app)]


def highlighted(app: CodexSwapApp) -> str:
    """The highlighted row of the focused list: a menu label, or the account label of a card."""
    listview = app.focused
    assert isinstance(listview, ListView), f"no list has focus ({listview!r})"
    item = listview.highlighted_child
    if isinstance(item, AccountItem):
        return item.row.label
    assert isinstance(item, MenuItem)
    return str(item.query_one(Static).content)


def rows_shown(app: CodexSwapApp) -> list[tuple[str, str]]:
    """(slot, workspace) of each account card on screen, top to bottom, matched as whole card headers."""
    return re.findall(r"^\s*(\d+)  same@example\.test  \[(\w+)\](?:   .*)?$", screen(app), re.M)


def slots(app: CodexSwapApp) -> list[str]:
    """Slot numbers of the accounts visible on screen, top to bottom."""
    return re.findall(r"(\d+)  same@example\.test", screen(app))


async def settle(pilot: Pilot) -> None:
    """Let worker threads finish and their callbacks redraw, until the screen stops changing.

    Some redraws land a moment later on a slow machine (the footer's key hints, a list rebuilt
    after a read), so one pause after the workers is not enough.
    """
    previous = None
    for _ in range(50):
        await pilot.pause()
        # An Auto-switch view's engine runs until the view goes away.
        running = [worker for worker in pilot.app.workers if not worker.is_finished and worker.group != "engine"]
        if running:
            await pilot.app.workers.wait_for_complete(running)
            continue
        current = screen(pilot.app)
        if current == previous:
            return
        previous = current


@asynccontextmanager
async def dashboard(backend: FixtureBackend, view: str = "home", notice: str = "",
                    size: tuple[int, int] = (100, 32)) -> AsyncIterator[tuple[CodexSwapApp, Pilot]]:
    app = CodexSwapApp(backend, view, notice)  # type: ignore[arg-type]
    async with app.run_test(size=size) as pilot:
        await settle(pilot)
        yield app, pilot


async def press(pilot: Pilot, *keys: str) -> None:
    for name in keys:
        await pilot.press(name)
        await settle(pilot)


async def wait_until(pilot: Pilot, condition: object, tries: int = 100) -> None:
    for _ in range(tries):
        await pilot.pause(0.02)
        if callable(condition) and condition():
            return
    raise AssertionError("condition never held")


# Ported from the TypeScript dashboard tests

async def test_main_menu_exposes_all_eight_actions_under_the_accounts_panel() -> None:
    async with dashboard(FixtureBackend()) as (app, _):
        text = screen(app)
        for title in ["Switch account…", "Watch accounts", "Auto-switch view", "Add account…",
                      "Disable / enable account…", "Remove account…", "Theme…", "Quit"]:
            assert title in text
        assert "PINNED   selected #1 · last routed — · 2 accounts" in text
        assert re.search(r" 1  same@example\.test  \[Personal\]   ● active\n\s+usage unavailable\n", text)
        assert " 2  same@example.test  [Business]   usage unknown" in text
        assert re.search(r"\n\s+menu\n", text)
        assert highlighted(app) == "Switch account…"
        assert re.search(r"s Switch accounts\s+w Watch\s+q Quit\s+\^t Theme", text)


async def test_remove_confirms_the_exact_workspace_with_cancel_focused_and_cancelling_writes_nothing() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "remove") as (app, pilot):
        assert "menu › remove account" in screen(app)
        await press(pilot, "down", "enter")
        assert app.view == "confirm"
        assert "Remove #2 same@example.test · Business?" in screen(app)
        assert "Its chats stay in Codex." in screen(app)
        assert app.focused is not None and app.focused.id == "cancel"
        await press(pilot, "enter")  # A bare Enter presses Cancel.
        assert (app.view, backend.actions) == ("remove", [])
        assert highlighted(app) == " 2  same@example.test  [Business]"
        for cancel in ("escape", "n", "q"):
            await press(pilot, "enter")
            assert app.view == "confirm"
            await press(pilot, cancel)
            assert app.view == "remove"
        assert backend.actions == []


@pytest.mark.parametrize(("view", "action"), [("remove", "remove"), ("switch", "switch"), ("toggle", "disable")])
async def test_remove_switch_and_disable_target_the_exact_selected_entry(view: str, action: str) -> None:
    backend = FixtureBackend()
    async with dashboard(backend, view) as (_, pilot):
        await press(pilot, "down", "enter")
        if view == "remove":
            await press(pilot, "y")
        assert backend.actions == [(action, ROWS[1].ref)]


async def test_theme_submenu_marks_the_saved_choice_and_moving_does_not_preview() -> None:
    backend = FixtureBackend(theme="Light")
    async with dashboard(backend, "theme") as (app, pilot):
        assert app.theme == "codex-swap-light"
        text = screen(app)
        assert "menu › theme" in text
        assert re.search(r"\n\s+system\n\s+dark\n\s+● light\n\s+← back\n", text)
        await press(pilot, "down", "down")
        assert (app.theme, backend.actions) == ("codex-swap-light", [])
        await press(pilot, "escape")
        assert (app.view, app.theme, backend.actions) == ("home", "codex-swap-light", [])


async def test_automatic_mode_clears_a_pin() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "auto") as (app, pilot):
        assert re.search(r"^\s*PINNED   selected #1 · last routed — · 2 accounts\s*$", screen(app), re.M)
        assert re.search(r"\ba Automatic\b", screen(app))
        await press(pilot, "a")
        assert backend.actions == [("auto", None)]
        assert ("Automatic selection is on.", "information") in toasts(app)
        assert app.view == "auto"
        # In automatic mode `a` is hidden and does nothing.
        backend.state = replace(STATE, mode="automatic")
        app.reload()
        await settle(pilot)
        assert not re.search(r"\ba Automatic\b", screen(app))
        await press(pilot, "a")
        app.screen.action_automatic()  # type: ignore[attr-defined]
        await settle(pilot)
        assert backend.actions == [("auto", None)]


async def test_watch_opens_in_monitor_mode_and_labels_missing_quota() -> None:
    async with dashboard(FixtureBackend(), "watch") as (app, _):
        text = screen(app)
        assert "watching 2 accounts · updated just now" in text
        assert re.search(r"2  same@example\.test  \[Business\]\n\s+usage unavailable", text)
        assert app.focused is None and app.screen.query_one(AccountList).index is None
        assert re.search(r"s Switch\s+esc Back", text)


async def test_add_new_account_returns_a_login_request_without_a_target() -> None:
    async with dashboard(FixtureBackend(), "add") as (app, pilot):
        await pilot.press("enter")
        await pilot.pause()
    assert app.return_value == LoginRequest(None)


async def test_sign_in_again_targets_the_selected_identity() -> None:
    async with dashboard(FixtureBackend(), "add") as (app, pilot):
        assert "menu › add account" in screen(app)
        assert "Sign in again · #2 same@example.test · Business" in screen(app)
        await pilot.press("down", "down", "enter")
        await pilot.pause()
    assert app.return_value == LoginRequest(ROWS[1].ref)


async def test_escape_from_add_account_leaves_browser_sign_in_untouched() -> None:
    async with dashboard(FixtureBackend(), "add") as (app, pilot):
        await press(pilot, "escape")
        assert app.is_running
        assert (app.view, highlighted(app)) == ("home", "Switch account…")
    assert app.return_value is None


async def test_an_empty_pool_points_to_add_account() -> None:
    async with dashboard(FixtureBackend(EMPTY), "home") as (app, pilot):
        assert "No saved accounts. Choose Add account." in screen(app)
        assert highlighted(app) == "Add account…"
        await press(pilot, "enter")
        assert highlighted(app) == "Add new account"
        await press(pilot, "escape", "enter")
        assert app.view == "switch"
        assert "No saved accounts. Choose Add account." in screen(app)


async def test_watch_marks_stale_readings_missing_windows_and_whole_percent() -> None:
    now = time.time() * 1000
    reset = now + 2 * 3600_000 + 60_000
    cached = {key(ROWS[0].ref): Quota(observed_at=now - 600_000, five_hour=Window(12.6, reset))}
    # "21:50" on the same day, "Nov 30 00:14" after midnight, so the test holds at any hour.
    clock = re.escape(clock_text(reset, now) or "")
    async with dashboard(FixtureBackend(replace(STATE, quotas=cached)), "watch") as (app, _):
        text = screen(app)
        assert re.search(r"● active   · 10m ago\n\s+5h ━━━╸─{26}  13%  resets 2h[^·\n]* · " + clock + r"\n"
                         r"\s+7d ─{30}  usage unknown\n", text)
        quota = app.quota(ROWS[0])
        assert quota is not None and now - quota.observed_at > 300_000  # dimmed as stale (see test_widgets)
        assert re.search(r"2  same@example\.test  \[Business\]\n\s+usage unavailable", text)


async def test_a_stale_selection_reloads_the_list_so_the_user_can_choose_again() -> None:
    moved = [replace(ROWS[0], ref=AccountRef("record-0", "Client"), workspace="Client"), ROWS[1]]
    backend = FixtureBackend()

    def change(action: Operation, target: AccountRef | None) -> None:
        backend.state = replace(STATE, accounts=moved)
        raise BackendError("The selected account or workspace has changed. Reopen the account list.")

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await press(pilot, "enter")
        assert ("The selected account or workspace has changed. Reopen the account list.", "error") in toasts(app)
        assert "[Client]" in screen(app)
        assert highlighted(app) == "#1 same@example.test · Client"
        assert app.view == "switch"


# Python-only checks

async def test_an_unexpected_failure_shows_a_generic_notice() -> None:
    backend = FixtureBackend()

    def change(action: Operation, target: AccountRef | None) -> None:
        raise OSError("/private/path/openai-codex-accounts.json: permission denied")

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "toggle") as (app, pilot):
        await press(pilot, "enter")
        assert ("Could not save the account change.", "error") in toasts(app)
        assert app.view == "toggle"  # A failure stays in the submenu to choose again.
        assert "/private/path" not in screen(app) + str(toasts(app))


async def test_successful_edits_show_their_notices_and_return_to_the_menu() -> None:
    backend = FixtureBackend(replace(STATE, accounts=[ROWS[0], replace(ROWS[1], enabled=False, health="Disabled")]))
    async with dashboard(backend, "toggle") as (app, pilot):
        assert highlighted(app) == " 1  same@example.test  [Personal]   → disable"
        assert " 2  same@example.test  [Business]  (disabled)   → enable" in screen(app)
        await press(pilot, "enter")
        assert messages(app)[-1] == "Account disabled."
        assert (app.view, highlighted(app)) == ("home", "Switch account…")  # As in Claude Swap.
        await press(pilot, *["down"] * 4, "enter", "down", "enter")
        assert messages(app)[-1] == "Account enabled."
        assert app.view == "home"
        await press(pilot, "enter", "down", "enter")
        assert app.view == "home"
        assert messages(app)[-1] == "Pinned #2 same@example.test · Business."
        await press(pilot, *["down"] * 5, "enter", "enter", "y")
        assert (app.view, highlighted(app)) == ("home", "Switch account…")
        assert messages(app)[-1] == "Saved account removed. Its chats are still in Codex."
    assert backend.actions == [("disable", ROWS[0].ref), ("enable", ROWS[1].ref), ("switch", ROWS[1].ref),
                               ("remove", ROWS[0].ref)]


async def test_input_is_ignored_while_saving() -> None:
    backend = FixtureBackend()
    release = threading.Event()

    def change(action: Operation, target: AccountRef | None) -> None:
        release.wait(5)
        backend.actions.append((action, target))

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await pilot.press("enter")
        await pilot.pause()
        assert "switch to which account? · saving…" in screen(app)
        await pilot.press("escape", "down", "enter")
        await pilot.pause()
        assert app.view == "switch"
        release.set()
        await settle(pilot)
        assert backend.actions == [("switch", ROWS[0].ref)]
        assert "Pinned #1 same@example.test · Personal." in messages(app)
        assert app.view == "home"


async def test_pickers_reread_the_snapshot_when_entered() -> None:
    backend = FixtureBackend()
    async with dashboard(backend) as (app, pilot):
        backend.state = replace(STATE, accounts=[ROWS[1]])
        reads = backend.snapshot_reads
        await press(pilot, "enter")
        assert backend.snapshot_reads == reads + 1
        assert highlighted(app) == "#2 same@example.test · Business"
        assert "Personal" not in screen(app)


async def test_q_quits_only_on_the_dashboard_root() -> None:
    async with dashboard(FixtureBackend(), "switch") as (app, pilot):
        for opened in ("switch", "watch", "auto"):
            if opened != "switch":
                await press(pilot, opened[0] if opened == "watch" else "g")
            assert app.view == opened
            await press(pilot, "q")
            assert app.is_running and app.view == "home"
        await press(pilot, "down", "down", "down", "enter")
        assert app.view == "add"
        await press(pilot, "q")
        assert app.is_running and app.view == "home"
        await pilot.press("q")
        await pilot.pause()
        assert not app.is_running
    assert app.return_value is None


async def test_quit_from_the_menu_returns_nothing() -> None:
    async with dashboard(FixtureBackend()) as (app, pilot):
        await pilot.press("up", "enter")  # The menu wraps from the first entry to Quit.
        await pilot.pause()
        assert not app.is_running
    assert app.return_value is None


async def test_theme_enter_applies_saves_and_returns_with_a_toast() -> None:
    backend = FixtureBackend(theme="Light")
    async with dashboard(backend) as (app, pilot):
        assert app.theme == "codex-swap-light"
        await press(pilot, "up", "up", "enter")
        assert (app.view, highlighted(app)) == ("theme", "  system")
        await press(pilot, "down", "enter")
        assert backend.actions == [("theme", "Dark")]
        assert (app.view, app.theme) == ("home", "codex-swap-dark")
        assert ("Theme: dark", "information") in toasts(app)
        await press(pilot, "up", "up", "enter")
        assert "● dark" in screen(app)


async def test_ctrl_t_cycles_system_dark_light_and_saves_on_every_screen() -> None:
    backend = FixtureBackend()
    async with dashboard(backend) as (app, pilot):
        assert app.theme == "codex-swap-dark"  # System with no detected background
        await press(pilot, "ctrl+t")
        # Each toast is checked as it appears: toasts expire, and a slow run can outlast the first.
        assert app.theme == "codex-swap-dark" and messages(app)[-1] == "Theme: dark"
        await press(pilot, "w", "ctrl+t")  # Nothing has focus on Watch.
        assert (app.view, app.theme) == ("watch", "codex-swap-light") and messages(app)[-1] == "Theme: light"
        await press(pilot, "escape", *["down"] * 5, "enter", "enter", "ctrl+t")
        assert (app.view, app.theme) == ("confirm", "codex-swap-dark") and messages(app)[-1] == "Theme: system"
        await press(pilot, "escape")
        assert backend.actions == [("theme", "Dark"), ("theme", "Light"), ("theme", "System")]


async def test_system_follows_the_detected_background_and_falls_back_to_dark() -> None:
    for background, expected in ((None, "codex-swap-dark"), ("dark", "codex-swap-dark"), ("light", "codex-swap-light")):
        app = CodexSwapApp(FixtureBackend(), background=background)  # type: ignore[arg-type]
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            assert app.theme == expected
            assert app.current_theme.background == ("#faf7f2" if expected.endswith("light") else "#141414")


async def test_auto_view_shows_the_mode_the_reason_and_only_routable_candidates() -> None:
    rows = [ROWS[0], replace(ROWS[1], health="Needs sign-in", routable=False),
            Row(ref=AccountRef("record-2", "Team"), slot=3, email="other@example.test", workspace="Team",
                health="Ready", enabled=True)]
    backend = FixtureBackend(Snapshot(accounts=rows, selected=ROWS[0], last_routed=ROWS[0], mode="automatic",
                                      reason="Routing to the account with the most quota left."))
    async with dashboard(backend, "auto") as (app, pilot):
        text = screen(app)
        assert re.search(r"^\s*AUTOMATIC   selected #1 · last routed #1 · 3 accounts\s*$", text, re.M)
        assert "● active   ↳ last routed" in text
        assert re.search(r"^\s*Routing to the account with the most quota left\.\s*$", text, re.M)
        candidates = app.screen.query_one("#candidates", Static).content
        assert isinstance(candidates, Text)
        assert candidates.plain == "Next best\n   3  other@example.test  [Team]  usage unknown"
        await press(pilot, "enter", "a")
        assert backend.actions == []


async def test_watch_keeps_prior_readings_marked_stale_when_live_usage_is_unavailable() -> None:
    now = time.time() * 1000
    backend = FixtureBackend(live={key(ROWS[0].ref): Quota(observed_at=now, five_hour=Window(41.6), weekly=Window(7))})
    async with dashboard(backend, "watch") as (app, pilot):
        assert re.search(r"5h ━+╸?─+  42%\n\s+7d ━*╸?─+   7%\n", screen(app))
        assert not app.quota(ROWS[0]).unavailable  # type: ignore[union-attr]
        backend.live = {key(ROWS[0].ref): Quota(observed_at=now, unavailable=True)}
        await press(pilot, "f")
        kept = app.quota(ROWS[0])
        assert kept is not None and kept.unavailable and kept.five_hour == Window(41.6)
        assert re.search(r"5h ━+╸?─+  42%\n\s+7d ━*╸?─+   7%\n", screen(app))
        assert app.view == "watch"


async def test_watch_arrows_scroll_without_a_cursor_or_wrapping() -> None:
    rows = [replace(ROWS[0], ref=AccountRef(f"record-{i}", "Personal"), slot=i + 1) for i in range(12)]
    async with dashboard(FixtureBackend(replace(STATE, accounts=rows)), "watch") as (app, pilot):
        listview = app.screen.query_one(AccountList)
        assert slots(app)[0] == "1" and "12" not in slots(app)
        await press(pilot, "up")
        assert slots(app)[0] == "1"
        await press(pilot, *["down"] * 60)
        assert slots(app)[-1] == "12" and "1" not in slots(app)
        assert listview.index is None


async def test_watch_shows_checking_while_usage_loads_and_one_notice_when_it_fails() -> None:
    backend = FixtureBackend()
    release = threading.Event()

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        assert on_fetch is not None
        on_fetch()  # The store won a claim: a request is going out.
        release.wait(5)
        raise OSError("network down")

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        # The first poll and the initial read race; wait for the accounts as well as the check.
        await wait_until(pilot, lambda: "watching 2 accounts · checking usage…" in screen(app))
        assert "watching 2 accounts · checking usage…" in screen(app)
        release.set()
        await settle(pilot)
        assert "checking usage…" not in screen(app)
        assert (USAGE_FAILED, "error") in toasts(app)
        await press(pilot, "f")  # The same outage does not add a second notice.
        assert messages(app).count(USAGE_FAILED) == 1
        assert "network down" not in str(toasts(app))


async def test_watch_says_checking_only_when_a_request_goes_out() -> None:
    backend = FixtureBackend()
    release = threading.Event()
    passes: list[int] = []

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        passes.append(1)
        release.wait(5)  # A slow pass that only reads the store: on_fetch is never called.
        return {}

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(pilot, lambda: bool(passes) and re.search(r"^\s*watching 2 accounts\s*$", screen(app), re.M))
        assert re.search(r"^\s*watching 2 accounts\s*$", screen(app), re.M)  # Still no "checking usage…".
        release.set()
        await settle(pilot)
        assert re.search(r"^\s*watching 2 accounts · updated just now\s*$", screen(app), re.M)


@pytest.mark.parametrize("leave", ["auto", "ctrl+c", "sign-in"])
async def test_live_usage_is_cancelled_by_the_auto_view_by_quitting_and_before_sign_in(leave: str) -> None:
    backend = FixtureBackend()
    returned = threading.Event()

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        backend.cancels.append(cancel)
        cancel.wait(5)
        returned.set()
        return {}

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(pilot, lambda: bool(backend.cancels))
        await pilot.press("escape")  # Watch to the dashboard keeps the same refresh running.
        await pilot.pause()
        assert app.view == "home" and not backend.cancels[0].is_set()
        if leave == "sign-in":
            await pilot.press("down", "down", "down", "enter", "enter")  # Add account… › Add new account
        else:
            await pilot.press("g" if leave == "auto" else leave)
        await pilot.pause()
        assert backend.cancels[0].is_set()
        assert returned.wait(1)
        assert app.is_running == (leave == "auto")
    assert app._poll_timer is None
    assert app.return_value == (LoginRequest(None) if leave == "sign-in" else None)


async def test_best_pick_uses_raw_headroom_needs_strictly_more_and_takes_the_earliest_slot_on_ties() -> None:
    now = time.time() * 1000

    def used(five: float, weekly: float = 0.0) -> Quota:
        return Quota(observed_at=now, five_hour=Window(five), weekly=Window(weekly))

    def row(slot: int, workspace: str, **fields: object) -> Row:
        return Row(ref=AccountRef(f"record-{slot}", workspace), slot=slot, email="same@example.test",
                   workspace=workspace, health=fields.pop("health", "Ready"), enabled=True, **fields)  # type: ignore[arg-type]

    # Raw headroom is 100 minus the fuller window, whatever the lines: #2 50 (over its own 45% line),
    # #3 30 (a 5h-only rule would rank it first at 90), #4 50 (ties #2: the earlier slot wins), and #5
    # (0% used) cannot be pinned. The current account has 20.
    rows = [ROWS[0], row(2, "Business", threshold=45.0), row(3, "Team"), row(4, "Spare"),
            row(5, "Lab", health="Needs sign-in", routable=False)]
    live = {key(rows[0].ref): used(80), key(rows[1].ref): used(50), key(rows[2].ref): used(10, 70),
            key(rows[3].ref): used(50, 10), key(rows[4].ref): used(0)}
    backend = FixtureBackend(replace(STATE, accounts=rows), live=live)
    async with dashboard(backend, "switch") as (app, pilot):
        assert re.search(r"^\s*⏎ Switch\s+b Best pick\s+esc Back\s+\^t Theme\s*$", screen(app), re.M)
        await press(pilot, "b")
        assert backend.actions == [("switch", rows[1].ref)]
        assert ("Pinned #2 same@example.test · Business.", "information") in toasts(app)
        assert app.view == "switch"  # Best pick stays on the list, as in Claude Swap.
        backend.live[key(rows[0].ref)] = used(50)  # Now nobody has strictly more than the current 50.
        await press(pilot, "b")
        assert backend.actions == [("switch", rows[1].ref)]
        assert ("Already on the account with the most remaining quota (Account-1).", "warning") in toasts(app)


async def test_best_pick_reports_why_it_stays_and_failures_like_a_switch() -> None:
    backend = FixtureBackend(replace(STATE, accounts=[ROWS[0]]))
    async with dashboard(backend, "switch") as (app, pilot):
        await press(pilot, "b")
        assert ("Only one account is managed. Add more accounts to switch between.", "warning") in toasts(app)
        backend.state = STATE  # Two accounts, no readings.
        await press(pilot, "b")
        assert ("Current account usage is unavailable — staying on Account-1.", "warning") in toasts(app)

        def broken(items: list[Row]) -> dict:
            raise BackendError("Saved account storage could not be validated.")

        backend.switch_decisions = broken  # type: ignore[method-assign]
        await press(pilot, "b")
        assert ("Saved account storage could not be validated.", "error") in toasts(app)
        assert backend.actions == [] and not app.busy


async def test_the_switch_list_scrolls_to_the_cursor_and_redraws_on_resize() -> None:
    rows = [replace(ROWS[0], ref=AccountRef(f"record-{i}", "Personal"), slot=i + 1) for i in range(12)]
    async with dashboard(FixtureBackend(replace(STATE, accounts=rows)), "switch", size=(100, 12)) as (app, pilot):
        assert slots(app)[0] == "1" and "12" not in slots(app)
        await press(pilot, "down", "down", "down", "down")
        assert highlighted(app).startswith("#5 ") and "5" in slots(app) and "1" not in slots(app)
        await pilot.resize_terminal(100, 60)
        await settle(pilot)
        assert slots(app) == [str(slot) for slot in range(1, 13)]


async def test_live_usage_polls_on_dashboard_switch_and_watch_and_auto_reads_only_the_store(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 0.05)
    backend = FixtureBackend()
    async with dashboard(backend) as (app, pilot):
        for keys, view in (((), "home"), (("s",), "switch"), (("escape", "w"), "watch"), (("escape", "g"), "auto"),
                           (("escape",), "home")):
            await press(pilot, *keys)
            assert app.view == view
            reads, passes, fetching = backend.snapshot_reads, len(backend.cancels), backend.fetching_passes()
            await pilot.pause(0.4)
            await settle(pilot)
            assert backend.snapshot_reads >= reads + 3 and len(backend.cancels) >= passes + 3
            if view == "auto":  # The engine is the only fetcher: every tick reads the store only.
                assert backend.fetching_passes() == fetching
            else:
                assert backend.fetching_passes() >= fetching + 3
    # A read already under way when the app quit may still finish; nothing starts afterwards.
    await asyncio.sleep(0.3)
    reads, checks = backend.snapshot_reads, len(backend.cancels)
    await asyncio.sleep(0.3)
    assert (backend.snapshot_reads, len(backend.cancels)) == (reads, checks)


def test_the_tick_is_claude_swaps_three_seconds() -> None:
    from codex_swap.tui import app as tui_app
    assert tui_app.TICK_SECONDS == 3.0


async def test_ticks_ask_the_store_and_only_the_refresh_key_forces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 0.05)
    backend = FixtureBackend()
    async with dashboard(backend, "watch") as (app, pilot):
        posted: list[str] = []
        notify = app.notify
        app.notify = lambda message, **options: (posted.append(message), notify(message, **options))[1]  # type: ignore[method-assign]
        await wait_until(pilot, lambda: len(backend.forced) >= 3, tries=500)
        assert not any(backend.forced)
        await pilot.press("f")
        assert "Refreshing usage…" in posted  # A two-second toast: checked as posted, not on screen.
        await wait_until(pilot, lambda: True in backend.forced and len(backend.forced) > backend.forced.index(True) + 2,
                         tries=500)
        assert backend.forced.count(True) == 1  # Only that pass; the ticks after it do not force.


async def test_the_refresh_key_during_a_pass_forces_the_next_one() -> None:
    backend = FixtureBackend()
    release = threading.Event()
    calls: list[bool] = []

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        calls.append(force)
        if len(calls) == 1:
            release.wait(5)
        return {}

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(pilot, lambda: calls == [False])
        await pilot.press("f")
        await pilot.pause()
        assert calls == [False]  # Never two passes at once.
        release.set()
        await wait_until(pilot, lambda: not app._querying)
        app._observe()  # The next tick (the real timer may start it first).
        await wait_until(pilot, lambda: len(calls) >= 2)
        assert calls[:2] == [False, True]


async def test_the_snapshot_keeps_refreshing_while_a_slow_pass_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 0.05)
    backend = FixtureBackend()
    release = threading.Event()

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        backend.cancels.append(cancel)
        release.wait(5)
        return {}

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(pilot, lambda: bool(backend.cancels))
        reads = backend.snapshot_reads
        backend.state = SWAPPED  # Another process reorders the pool meanwhile.
        await wait_until(pilot, lambda: backend.snapshot_reads >= reads + 3, tries=500)
        await wait_until(pilot, lambda: rows_shown(app) == [("1", "Business"), ("2", "Personal")], tries=500)
        assert len(backend.cancels) == 1
        release.set()


async def test_an_initial_notice_and_an_unreadable_pool_are_shown() -> None:
    async with dashboard(FixtureBackend(), notice="Signed in as same@example.test.") as (app, _):
        assert ("Signed in as same@example.test.", "information") in toasts(app)
    backend = FixtureBackend()

    def snapshot() -> Snapshot:
        raise OSError("unreadable")

    backend.snapshot = snapshot  # type: ignore[method-assign]
    async with dashboard(backend) as (app, pilot):
        assert (UNREADABLE, "error") in toasts(app)
        assert "No saved accounts. Choose Add account." in screen(app)
        assert highlighted(app) == "Switch account…"
        await press(pilot, "f")  # A repeated failure does not repeat the notice.
        assert messages(app).count(UNREADABLE) == 1


# Claude Swap-style navigation

@pytest.mark.parametrize("view", ["watch", "switch"])
async def test_the_highlight_follows_the_account_not_its_position(view: str) -> None:
    backend = FixtureBackend()
    async with dashboard(backend, view) as (app, pilot):
        if view == "watch":
            await press(pilot, "s")  # Arm selection: the cursor starts on the selected account.
        assert highlighted(app) == ROWS[0].label
        await press(pilot, "down")
        assert highlighted(app) == ROWS[1].label
        backend.state = SWAPPED  # Another process reorders the pool before Enter.
        app.reload()
        await settle(pilot)
        assert highlighted(app) == "#1 same@example.test · Business"
        await press(pilot, "enter")
        assert backend.actions == [("switch", ROWS[1].ref)]
        assert app.view == ("watch" if view == "watch" else "home")


async def test_account_submenus_keep_the_cursor_on_the_account_across_refreshes() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "toggle") as (app, pilot):
        await press(pilot, "down")
        backend.state = SWAPPED
        app.reload()
        await settle(pilot)
        assert highlighted(app) == " 1  same@example.test  [Business]   → disable"
        await press(pilot, "enter")
        assert backend.actions == [("disable", ROWS[1].ref)]


async def test_an_account_submenu_opened_before_the_accounts_load_starts_on_the_first_account() -> None:
    backend = FixtureBackend()
    release = threading.Event()
    read = backend.snapshot

    def slow() -> Snapshot:
        release.wait(5)
        return read()

    backend.snapshot = slow  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "toggle")  # type: ignore[arg-type]
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert app.loading
        release.set()
        await settle(pilot)
        assert highlighted(app) == " 1  same@example.test  [Personal]   → disable"


async def test_watch_arms_selection_with_s_and_escape_disarms_before_leaving() -> None:
    backend = FixtureBackend(replace(STATE, selected=ROWS[1]))
    async with dashboard(backend, "watch") as (app, pilot):
        listview = app.screen.query_one(AccountList)
        await press(pilot, "enter")  # Inert while only watching.
        assert backend.actions == [] and listview.index is None
        await press(pilot, "s")
        assert highlighted(app) == ROWS[1].label
        assert "switch to which account? · enter confirm · esc cancel" in screen(app)
        await press(pilot, "escape")
        assert (app.view, listview.index, app.focused) == ("watch", None, None)
        await press(pilot, "s", "up", "enter")
        assert backend.actions == [("switch", ROWS[0].ref)]
        assert (app.view, listview.index) == ("watch", None)  # Enter switches and keeps watching.
        assert "Pinned #1 same@example.test · Personal." in messages(app)
        await press(pilot, "s", "q")  # q disarms like Escape.
        assert (app.view, listview.index) == ("watch", None)
        await press(pilot, "escape")
        assert app.view == "home"


@pytest.mark.parametrize("view", ["switch", "watch", "auto"])
async def test_screens_opened_from_the_command_line_sit_over_the_dashboard(view: str) -> None:
    backend = FixtureBackend()
    async with dashboard(backend, view) as (app, pilot):
        assert app.view == view and len(app.screen_stack) == 2
        # Auto-switch view reads only the store, even for the dashboard underneath it.
        assert backend.fetching_passes() == (0 if view == "auto" else 1)
        await press(pilot, "escape")
        assert app.is_running and (app.view, highlighted(app)) == ("home", "Switch account…")


async def test_a_failed_theme_save_keeps_the_theme_for_the_session_and_says_so() -> None:
    backend = FixtureBackend()

    def set_theme(theme: Theme) -> None:
        raise OSError("read-only config")

    backend.set_theme = set_theme  # type: ignore[method-assign]
    async with dashboard(backend, "theme") as (app, pilot):
        await press(pilot, "down", "down", "enter")
        assert (app.view, app.theme) == ("home", "codex-swap-light")
        assert ("Could not save the theme.", "error") in toasts(app)
        assert "read-only" not in str(toasts(app))


async def test_a_large_pool_on_a_small_terminal_keeps_the_menu_reachable() -> None:
    rows = [replace(ROWS[0], ref=AccountRef(f"record-{i}", "Personal"), slot=i + 1) for i in range(12)]
    async with dashboard(FixtureBackend(replace(STATE, accounts=rows)), size=(100, 24)) as (app, pilot):
        text = screen(app)
        assert "● active" in text and re.search(r"… \d+ more · w watches every account", text)
        # The whole main menu is on screen at 24 rows, without scrolling.
        assert all(re.search(rf"^\s+{re.escape(label)}$", text, re.M) for label, _ in ROOT_MENU)
        await press(pilot, "up")
        assert highlighted(app) == "Quit" and "Quit" in screen(app)
