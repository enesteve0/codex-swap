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
from textual.widgets import Footer, ListView, Static
from textual.widgets._footer import FooterKey  # What the footer currently holds (settle).

from autoswitch_fixtures import STARTED, stop_all_engines
from codex_swap.autoswitch import AutoSwitchEngine, AutoSwitchEvent
from codex_swap.autoswitch_pool import PoolSource
from codex_swap.backend import BackendError, LoginRequest, Snapshot, Theme
from codex_swap.format import clock_text
from codex_swap.model import AccountRef, Operation, Quota, Row, Window, key
from codex_swap import settings
from codex_swap.settings import AutoSwitchSettings
from codex_swap.tui import CodexSwapApp
from codex_swap.tui.app import BUSY, ROOT_MENU, UNREADABLE, USAGE_FAILED
from codex_swap.tui.widgets import AccountItem, AccountList, MenuItem

ROWS = [Row(ref=AccountRef(f"record-{i}", workspace), slot=i + 1, email="same@example.test", workspace=workspace,
            health="Ready", enabled=True) for i, workspace in enumerate(["Personal", "Business"])]
STATE = Snapshot(accounts=ROWS, selected=ROWS[0], last_routed=None, mode="pinned")
EMPTY = Snapshot(accounts=[], selected=None, last_routed=None, mode="automatic")
SWAPPED = replace(STATE, accounts=[replace(ROWS[1], slot=1), replace(ROWS[0], slot=2)])


class FixtureBackend:
    """Records every write; tests replace methods to script failures or slow calls."""

    def __init__(self, state: Snapshot = STATE, live: dict[str, Quota] | None = None, theme: Theme = "auto") -> None:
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

    def sign_in(self, target: AccountRef | None) -> object:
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


def has_line(app: CodexSwapApp, pattern: str) -> bool:
    """Whether a whole screen line matches ``pattern`` (anchored; leading and trailing space allowed)."""
    return any(re.fullmatch(rf"\s*{pattern}\s*", line) for line in screen(app).splitlines())


def in_box(app: CodexSwapApp, pattern: str) -> bool:
    """Whether a whole line inside a modal's border (between its │ edges) matches ``pattern``. The
    modal is drawn over the screen beneath, whose text shows on either side of the box."""
    return any(re.fullmatch(rf"\s*{pattern}\s*", match.group(1))
               for line in screen(app).splitlines() if (match := re.search(r"│(.*)│", line)))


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
            if footer_current(pilot.app, current):
                return
            # Textual's Footer redraws its key hints after a bindings signal and a refresh, which can
            # leave the rest of the screen unchanged for a few frames on a slow machine (Windows CI).
            await pilot.pause(0.02)
        previous = current


def footer_current(app: CodexSwapApp, text: str) -> bool:
    """Whether the active screen's footer, when it has one, holds the screen's current key hints
    (one per action, as Footer.compose picks them) and has drawn its bottom row."""
    footer = next(iter(app.screen.query(Footer)), None)
    if footer is None:
        return True
    wanted: dict[str, str] = {}
    for _, binding, _, _ in app.screen.active_bindings.values():
        if binding.show:
            wanted.setdefault(binding.action, binding.description)
    shown = [(key.action, key.description) for key in footer.query(FooterKey)]
    lines = text.splitlines()
    return shown == list(wanted.items()) and bool(lines) and bool(lines[-1].strip())


@asynccontextmanager
async def dashboard(backend: FixtureBackend, view: str = "home", notice: str = "",
                    size: tuple[int, int] = (100, 32), *,
                    background: str | None = None) -> AsyncIterator[tuple[CodexSwapApp, Pilot]]:
    app = CodexSwapApp(backend, view, notice, background=background)  # type: ignore[arg-type]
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


async def test_remove_confirms_the_exact_workspace_with_remove_focused_and_cancelling_writes_nothing() -> None:
    """Claude Swap 1.2.0's ConfirmModal: titled "Remove account", the Remove button first and focused
    (Enter removes), y confirms, n or Escape cancels, and q does nothing there."""
    backend = FixtureBackend()
    async with dashboard(backend, "remove") as (app, pilot):
        assert has_line(app, r"menu › remove account")
        await press(pilot, "down", "enter")
        assert app.view == "confirm"
        assert in_box(app, r"Remove account")
        assert in_box(app, r"Remove account 2 \(same@example\.test \[Business\]\)\?")
        assert in_box(app, r"Its saved login is deleted\. Its chats stay in Codex\.")
        assert in_box(app, r"Remove\s+Cancel")  # The action button comes first.
        assert in_box(app, r"← → · enter  ·  y remove  ·  n / esc cancel")
        assert app.focused is not None and app.focused.id == "yes"
        for cancel in (("escape",), ("n",), ("right", "enter")):
            await press(pilot, *cancel)
            assert (app.view, backend.actions) == ("remove", [])
            assert highlighted(app) == "2  same@example.test  [Business]"
            await press(pilot, "enter")
            assert app.view == "confirm"
        await press(pilot, "q")  # q no longer cancels (nor quits) here.
        assert app.is_running and app.view == "confirm" and backend.actions == []
        await press(pilot, "enter")  # Remove has focus.
        assert backend.actions == [("remove", ROWS[1].ref)]
        # Claude Swap stays in the remove submenu (this fixture's pool keeps the account).
        assert (app.view, highlighted(app)) == ("remove", "2  same@example.test  [Business]")


@pytest.mark.parametrize(("view", "action"), [("remove", "remove"), ("switch", "switch"), ("toggle", "disable")])
async def test_remove_switch_and_disable_target_the_exact_selected_entry(view: str, action: str) -> None:
    backend = FixtureBackend()
    async with dashboard(backend, view) as (_, pilot):
        await press(pilot, "down", "enter")
        if view == "remove":
            await press(pilot, "y")
        assert backend.actions == [(action, ROWS[1].ref)]


async def test_theme_submenu_marks_the_saved_choice_and_moving_does_not_preview() -> None:
    backend = FixtureBackend(theme="light")
    async with dashboard(backend, "theme") as (app, pilot):
        assert app.theme == "codex-swap-light"
        text = screen(app)
        assert "menu › theme" in text
        # Claude Swap's entries, in its order: dark, light, auto.
        assert re.search(r"\n\s+dark\n\s+● light\n\s+auto\n\s+← back\n", text)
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
        assert has_line(app, r"watching all accounts")  # Claude Swap's title; no status while polling is healthy.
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
        assert has_line(app, r"Sign in again · #2 same@example\.test \[Business\]")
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


async def test_a_stale_selection_reports_it_and_reloads_the_list_so_the_user_can_choose_again() -> None:
    moved = [replace(ROWS[0], ref=AccountRef("record-0", "Client"), workspace="Client"), ROWS[1]]
    backend = FixtureBackend()

    def change(action: Operation, target: AccountRef | None) -> None:
        backend.state = replace(STATE, accounts=moved)
        raise BackendError("The selected account or workspace has changed. Reopen the account list.")

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await press(pilot, "enter")  # Switch leaves at once; the failure comes back as Claude Swap's output modal.
        assert app.view == "output"
        assert in_box(app, r"Switch to account 1 — failed")
        assert in_box(app, r"Error: The selected account or workspace has changed\. Reopen the account list\.")
        await press(pilot, "escape", "s")
        assert "[Client]" in screen(app)
        assert highlighted(app) == "#1 same@example.test · Client"
        assert app.view == "switch"


# Python-only checks

async def test_an_unexpected_failure_shows_a_generic_message_in_the_output_modal() -> None:
    backend = FixtureBackend()

    def change(action: Operation, target: AccountRef | None) -> None:
        raise OSError("/private/path/openai-codex-accounts.json: permission denied fixture-sensitive-token")

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "toggle") as (app, pilot):
        await press(pilot, "enter")
        assert app.view == "output"
        assert in_box(app, r"Disable account 1 — failed")
        assert in_box(app, r"Error: Could not save the account change\.")
        assert in_box(app, r"esc close")
        assert "/private/path" not in screen(app) + str(toasts(app))
        assert "fixture-sensitive" not in screen(app) + str(toasts(app))
        for close in ("escape", "q", "enter"):
            await press(pilot, close)
            # The toggle went back to the main menu when it started, as in Claude Swap.
            assert (app.view, highlighted(app)) == ("home", "Switch account…")
            if close != "enter":
                await press(pilot, *["down"] * 4, "enter", "enter")
                assert app.view == "output"


async def test_successful_edits_show_their_notices_and_go_where_claude_swap_goes() -> None:
    backend = FixtureBackend(replace(STATE, accounts=[ROWS[0], replace(ROWS[1], enabled=False, health="Disabled")]))
    async with dashboard(backend, "toggle") as (app, pilot):
        assert highlighted(app) == "1  same@example.test   → disable"
        assert has_line(app, r"2  same@example\.test  \(disabled\)   → enable")
        await press(pilot, "enter")
        assert messages(app)[-1] == "Account disabled."
        assert (app.view, highlighted(app)) == ("home", "Switch account…")  # As in Claude Swap.
        await press(pilot, *["down"] * 4, "enter", "down", "enter")
        assert messages(app)[-1] == "Account enabled."
        assert app.view == "home"
        await press(pilot, "enter", "down", "enter")
        assert app.view == "home"
        assert toasts(app)[-1] == ("Switched to same@example.test", "information")
        assert list(app._notifications)[-1].title == "Switch"
        await press(pilot, *["down"] * 5, "enter", "enter", "y")
        assert (app.view, highlighted(app)) == ("remove", "1  same@example.test  [Personal]")  # Stays.
        assert messages(app)[-1] == "Saved account removed. Its chats are still in Codex."
    assert backend.actions == [("disable", ROWS[0].ref), ("enable", ROWS[1].ref), ("switch", ROWS[1].ref),
                               ("remove", ROWS[0].ref)]


async def test_an_action_asked_for_while_another_runs_says_so_and_does_nothing() -> None:
    """Claude Swap's single-flight actions: the keys keep working while an edit saves, and another
    action (a switch, Best pick, a toggle, a removal, sign-in) is refused with a toast."""
    backend = FixtureBackend()
    release = threading.Event()

    def change(action: Operation, target: AccountRef | None) -> None:
        release.wait(5)
        backend.actions.append((action, target))

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await pilot.press("enter")  # Switch leaves at once, as in Claude Swap.
        await wait_until(pilot, lambda: app.view == "home" and app.busy)
        await wait_until(pilot, lambda: has_line(app, r"menu"))
        await pilot.press("s")
        await wait_until(pilot, lambda: app.view == "switch")
        await pilot.press("down", "enter")
        await wait_until(pilot, lambda: app.view == "home" and messages(app).count(BUSY) == 1)
        for keys in (("s", "b"), ("escape", "down", "down", "down", "enter", "enter")):
            await pilot.press(*keys)
            await pilot.pause()
        await wait_until(pilot, lambda: messages(app).count(BUSY) == 3)
        assert app.is_running  # Sign-in (Add account › Add new account) was refused too.
        assert ("Another action is still running", "warning") in toasts(app)
        release.set()
        await settle(pilot)
        assert backend.actions == [("switch", ROWS[0].ref)]
        assert ("Switched to same@example.test", "information") in toasts(app)


async def test_pickers_reread_the_snapshot_when_entered() -> None:
    backend = FixtureBackend()
    async with dashboard(backend) as (app, pilot):
        backend.state = replace(STATE, accounts=[ROWS[1]])
        reads = backend.snapshot_reads
        await press(pilot, "enter")
        assert backend.snapshot_reads == reads + 1
        assert highlighted(app) == "#2 same@example.test · Business"
        assert "Personal" not in screen(app)


async def test_q_goes_back_from_switch_watch_and_auto() -> None:
    async with dashboard(FixtureBackend(), "switch") as (app, pilot):
        for opened in ("switch", "watch", "auto"):
            if opened != "switch":
                await press(pilot, opened[0] if opened == "watch" else "g")
            assert app.view == opened
            await press(pilot, "q")
            assert app.is_running and app.view == "home"


@pytest.mark.parametrize("submenu", ["home", "add", "toggle", "remove", "theme"])
async def test_q_quits_from_anywhere_on_the_dashboard_submenus_included(submenu: str) -> None:
    """Claude Swap 1.2.0 binds q to quit on the whole dashboard (dashboard.py:46)."""
    async with dashboard(FixtureBackend(), submenu) as (app, pilot):
        assert app.view == submenu
        await pilot.press("q")
        await wait_until(pilot, lambda: not app.is_running)
    assert app.return_value is None


async def test_quit_from_the_menu_returns_nothing() -> None:
    async with dashboard(FixtureBackend()) as (app, pilot):
        await press(pilot, *["down"] * (len(ROOT_MENU) - 1))  # The last entry: the menu does not wrap.
        assert highlighted(app) == "Quit"
        await pilot.press("enter")
        await pilot.pause()
        assert not app.is_running
    assert app.return_value is None


async def test_theme_enter_applies_saves_and_returns_with_a_toast() -> None:
    backend = FixtureBackend(theme="light")
    async with dashboard(backend) as (app, pilot):
        assert app.theme == "codex-swap-light"
        await press(pilot, *["down"] * 6, "enter")
        assert (app.view, highlighted(app)) == ("theme", "  dark")
        await press(pilot, "enter")
        assert backend.actions == [("theme", "dark")]
        assert (app.view, app.theme) == ("home", "codex-swap-dark")
        assert ("Theme: dark", "information") in toasts(app)
        await press(pilot, *["down"] * 6, "enter")
        assert has_line(app, r"● dark")


async def test_ctrl_t_cycles_dark_light_auto_and_saves_on_every_screen() -> None:
    """Claude Swap's action_toggle_theme order: dark → light → auto → dark, each step saved."""
    backend = FixtureBackend(theme="light")
    async with dashboard(backend, background="light") as (app, pilot):
        assert app.theme == "codex-swap-light"
        await press(pilot, "ctrl+t")
        # Each toast is checked as it appears: toasts expire, and a slow run can outlast the first.
        assert (app.theme_choice, app.theme) == ("auto", "codex-swap-light") and messages(app)[-1] == "Theme: auto"
        await press(pilot, "w", "ctrl+t")  # Nothing has focus on Watch.
        assert (app.view, app.theme) == ("watch", "codex-swap-dark") and messages(app)[-1] == "Theme: dark"
        await press(pilot, "escape", *["down"] * 5, "enter", "enter", "ctrl+t")
        assert (app.view, app.theme) == ("confirm", "codex-swap-light") and messages(app)[-1] == "Theme: light"
        await press(pilot, "escape")
        assert backend.actions == [("theme", "auto"), ("theme", "dark"), ("theme", "light")]


async def test_auto_follows_the_detected_background_and_falls_back_to_dark() -> None:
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
        # other@ is the only account with its email, so ui.orgTag's default (auto) draws no tag.
        assert candidates.plain == "Next best\n   3  other@example.test  usage unknown"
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


async def test_a_failed_usage_pass_gives_one_notice_per_outage_without_its_details() -> None:
    backend = FixtureBackend()
    release = threading.Event()

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        release.wait(5)
        raise OSError("network down")

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(pilot, lambda: app._querying)
        release.set()
        await settle(pilot)
        assert (USAGE_FAILED, "error") in toasts(app)
        await press(pilot, "f")  # The same outage does not add a second notice.
        assert messages(app).count(USAGE_FAILED) == 1
        assert "network down" not in str(toasts(app))


class FakeClock:
    """The status text's clock (app._clock), moved by hand."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


async def test_watch_shows_claude_swaps_refreshing_status_while_a_pass_runs_a_tick_or_more(
        monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr("codex_swap.tui.app._clock", clock)
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 1000)  # No tick re-reads the snapshot meanwhile.
    backend = FixtureBackend()
    release = threading.Event()

    def usage(cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict:
        release.wait(5)  # A slow pass.
        return {}

    backend.usage = usage  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        # Only the held pass is still running: no snapshot read can land after the clock moves.
        await wait_until(pilot, lambda: app._querying and has_line(app, r"watching all accounts")
                         and sum(not worker.is_finished for worker in app.workers) == 1)
        clock.now += 2.9
        app._update_refresh_status()
        await pilot.pause()
        assert has_line(app, r"watching all accounts")  # Under a tick: nothing to say.
        clock.now += 1.2
        app._update_refresh_status()
        await wait_until(pilot, lambda: has_line(app, r"watching all accounts · refreshing 4s"))
        clock.now += 70
        app._update_refresh_status()
        await wait_until(pilot, lambda: has_line(app, r"watching all accounts · snapshot 1m ago · refreshing 1m"))
        release.set()
        await wait_until(pilot, lambda: not app._querying)
        await wait_until(pilot, lambda: has_line(app, r"watching all accounts · snapshot 1m ago"))
        app.reload()  # A fresh snapshot clears the alarm.
        await wait_until(pilot, lambda: has_line(app, r"watching all accounts"))
        await press(pilot, "s")
        assert has_line(app, r"switch to which account\? · enter confirm · esc cancel")


async def test_a_stalled_snapshot_reads_as_snapshot_ago_and_the_text_is_refreshed_every_second(
        monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr("codex_swap.tui.app._clock", clock)
    monkeypatch.setattr("codex_swap.tui.app.STATUS_SECONDS", 0.05)
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 1000)  # Only the status timer runs.
    backend = FixtureBackend()
    async with dashboard(backend, "watch") as (app, pilot):
        assert has_line(app, r"watching all accounts")

        def unreadable() -> Snapshot:
            raise OSError("unreadable")

        backend.snapshot = unreadable  # type: ignore[method-assign]
        clock.now += 59
        await pilot.pause(0.2)
        assert has_line(app, r"watching all accounts")
        clock.now += 1  # SNAPSHOT_AGE_NOTE_S: the age shows from 60 s on, in whole minutes.
        await wait_until(pilot, lambda: has_line(app, r"watching all accounts · snapshot 1m ago"))
        clock.now += 3600 + 13 * 60
        await wait_until(pilot, lambda: has_line(app, r"watching all accounts · snapshot 1h 14m ago"))


def test_the_status_text_uses_claude_swaps_numbers() -> None:
    from codex_swap.tui import app as tui_app
    assert (tui_app.SNAPSHOT_AGE_NOTE_S, tui_app.REFRESHING_NOTE_S, tui_app.STATUS_SECONDS) == (60.0, 3.0, 1.0)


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
        assert ("Switched to same@example.test", "information") in toasts(app)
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
        assert app.view == "output"
        assert in_box(app, r"Switch \(best\) — failed")
        assert in_box(app, r"Error: Saved account storage could not be validated\.")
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
        assert highlighted(app) == "1  same@example.test   → disable"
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
        assert highlighted(app) == "1  same@example.test   → disable"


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
        assert "Switched to same@example.test" in messages(app)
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
        await press(pilot, "down", "enter")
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
        await press(pilot, *["down"] * (len(ROOT_MENU) - 1))
        assert highlighted(app) == "Quit" and "Quit" in screen(app)


# Claude Swap 1.2.0 parity: keys, feedback, badges, the workspace tag rule and the fit

FOOTER_HOME = r"s Switch accounts\s+w Watch\s+q Quit\s+\^t Theme"
SUBMENU_INDEX = {"add": 3, "toggle": 4, "remove": 5, "theme": 6}


@pytest.mark.parametrize("submenu", sorted(SUBMENU_INDEX))
async def test_escape_and_left_go_back_from_a_submenu_without_a_footer_hint(submenu: str) -> None:
    async with dashboard(FixtureBackend(), submenu) as (app, pilot):
        assert has_line(app, FOOTER_HOME)  # The root's footer: Escape and ← are hidden (show=False).
        await press(pilot, "escape")
        assert (app.view, highlighted(app)) == ("home", "Switch account…")
        await press(pilot, "escape", "left")  # At the root they do nothing.
        assert app.is_running and (app.view, highlighted(app)) == ("home", "Switch account…")
        await press(pilot, *["down"] * SUBMENU_INDEX[submenu], "enter")
        assert app.view == submenu
        await press(pilot, "left")
        assert (app.view, highlighted(app)) == ("home", "Switch account…")


async def test_j_and_k_move_the_menu_cursor_and_s_w_and_g_open_their_screens() -> None:
    async with dashboard(FixtureBackend()) as (app, pilot):
        await press(pilot, "j", "j")
        assert highlighted(app) == "Auto-switch view"
        await press(pilot, "k")
        assert highlighted(app) == "Watch accounts"
        for key_name, view in (("s", "switch"), ("w", "watch"), ("g", "auto")):
            await press(pilot, key_name)
            assert app.view == view
            await press(pilot, "escape")
            assert app.view == "home"


async def test_j_and_k_move_the_switch_cursor_and_scroll_or_move_on_watch() -> None:
    rows = [replace(ROWS[0], ref=AccountRef(f"record-{i}", "Personal"), slot=i + 1) for i in range(12)]
    async with dashboard(FixtureBackend(replace(STATE, accounts=rows)), "switch", size=(100, 16)) as (app, pilot):
        assert highlighted(app).startswith("#1 ")
        await press(pilot, "j", "j")
        assert highlighted(app).startswith("#3 ")
        await press(pilot, "k")
        assert highlighted(app).startswith("#2 ")
        await press(pilot, "escape", "w")
        listview = app.screen.query_one(AccountList)
        await press(pilot, *["j"] * 40)  # Monitor mode: j scrolls, no cursor.
        assert listview.index is None and "1" not in slots(app) and slots(app)[-1] == "12"
        await press(pilot, *["k"] * 40)
        assert slots(app)[0] == "1"
        await press(pilot, "s", "j")  # Armed: j moves the cursor.
        assert highlighted(app).startswith("#2 ")
        await press(pilot, "k")
        assert highlighted(app).startswith("#1 ")


@pytest.mark.parametrize("back", ["escape", "q", "s"])
async def test_escape_q_and_s_leave_the_switch_screen_without_switching(back: str) -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "switch") as (app, pilot):
        assert has_line(app, r"⏎ Switch\s+b Best pick\s+esc Back\s+\^t Theme")
        await press(pilot, back)
        assert (app.view, app.is_running, backend.actions) == ("home", True, [])


async def test_switch_leaves_at_once_and_reports_with_a_switched_to_toast() -> None:
    backend = FixtureBackend()
    release = threading.Event()

    def change(action: Operation, target: AccountRef | None) -> None:
        release.wait(5)
        backend.actions.append((action, target))

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await pilot.press("down", "enter")
        await wait_until(pilot, lambda: app.view == "home")
        assert app.busy and backend.actions == []  # Left before the pin was saved.
        release.set()
        await settle(pilot)
        assert backend.actions == [("switch", ROWS[1].ref)]
        last = list(app._notifications)[-1]
        assert (last.message, last.title, last.severity) == ("Switched to same@example.test", "Switch", "information")


async def test_a_click_on_a_switch_card_switches_and_a_click_while_only_watching_does_nothing() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "switch") as (app, pilot):
        await pilot.click(list(app.screen.query(AccountItem))[1])
        await settle(pilot)
        assert (app.view, backend.actions) == ("home", [("switch", ROWS[1].ref)])
        await press(pilot, "w")
        await pilot.click(list(app.screen.query(AccountItem))[0])
        await settle(pilot)
        assert (app.view, backend.actions) == ("watch", [("switch", ROWS[1].ref)])  # Monitor mode: inert.
        await press(pilot, "escape", "w", "s")  # Armed: a click switches and keeps watching.
        await pilot.click(list(app.screen.query(AccountItem))[0])
        await settle(pilot)
        assert (app.view, backend.actions[-1]) == ("watch", ("switch", ROWS[0].ref))


async def test_a_row_flashes_for_one_and_a_half_seconds_when_its_reading_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_swap.tui import widgets
    assert widgets.FLASH_S == 1.5  # Claude Swap's FLASH_S.
    monkeypatch.setattr(widgets, "FLASH_S", 0.3)
    now = time.time() * 1000
    backend = FixtureBackend(live={key(row.ref): Quota(observed_at=now - 60_000, five_hour=Window(10)) for row in ROWS})
    async with dashboard(backend, "watch") as (app, pilot):

        def flashing() -> list[bool]:
            return [item.has_class("flash") for item in app.screen.query(AccountItem)]

        assert flashing() == [False, False]  # Opening the list flashes nothing.
        backend.live[key(ROWS[1].ref)] = Quota(observed_at=now, five_hour=Window(12))  # A newer reading of #2.
        started = time.monotonic()
        await pilot.press("f")
        await wait_until(pilot, lambda: flashing() == [False, True])
        await wait_until(pilot, lambda: flashing() == [False, False])
        assert time.monotonic() - started >= 0.3  # Not before FLASH_S.
        await press(pilot, "f")  # The same reading again: no flash.
        await pilot.pause(0.1)
        assert flashing() == [False, False]


async def test_the_flash_timer_is_set_for_flash_s(monkeypatch: pytest.MonkeyPatch) -> None:
    """The timer seam: the row's flash is removed by a timer of exactly FLASH_S (1.5 s), not a sleep."""
    from codex_swap.tui import widgets
    timers: list[float] = []
    now = time.time() * 1000
    backend = FixtureBackend(live={key(ROWS[0].ref): Quota(observed_at=now - 60_000, five_hour=Window(10))})
    async with dashboard(backend, "switch") as (app, pilot):
        listview = app.screen.query_one(AccountList)
        real = listview.set_timer
        monkeypatch.setattr(listview, "set_timer", lambda delay, callback: (timers.append(delay), real(delay, callback))[1])
        backend.live[key(ROWS[0].ref)] = Quota(observed_at=now, five_hour=Window(12))
        app.action_refresh_usage()  # The next pass (Switch has no f key, as in Claude Swap).
        await wait_until(pilot, lambda: bool(timers))
        assert timers == [widgets.FLASH_S] == [1.5]


def badge_rows() -> list[Row]:
    return [replace(ROWS[0], alias="dev", threshold=82.5), replace(ROWS[1], threshold=75.0),
            Row(ref=AccountRef("record-9", "Solo"), slot=3, email="solo@example.test", workspace="Solo",
                health="Ready", enabled=True)]


async def test_cards_and_rows_carry_the_alias_threshold_plan_and_pace_badges() -> None:
    now = time.time() * 1000
    rows = badge_rows()
    week_reset = now + 5 * 86_400_000  # Two days into the week.
    live = {key(rows[0].ref): Quota(observed_at=now, five_hour=Window(30, now + 3_600_000),
                                    weekly=Window(60, week_reset, 604800), plan_type="pro"),
            key(rows[1].ref): Quota(observed_at=now - 13 * 3_600_000, five_hour=Window(20),
                                    weekly=Window(70, week_reset, 604800), plan_type="team"),
            key(rows[2].ref): Quota(observed_at=now, five_hour=Window(5), weekly=Window(10, week_reset, 604800),
                                    plan_type="plus")}
    backend = FixtureBackend(replace(STATE, accounts=rows), live=live)
    async with dashboard(backend, size=(120, 40)) as (app, pilot):
        assert has_line(app, r"1  dev \(same@example\.test\)  \[Personal\]   ● active   th 82\.5%   · Pro")
        assert has_line(app, r"7d [━╸─┃]+  60%  resets 4d 23h · \w{3} \d+ \d\d:\d\d  \(ahead of pace\)")
        assert has_line(app, r"2  same@example\.test  \[Business\]  th 75%  · Team \(13h ago\)   5h 20% · "
                             r"7d 70% \(ahead\)")
        assert has_line(app, r"3  solo@example\.test  · Plus   5h 5% · 7d 10%")
        await press(pilot, "w")
        assert has_line(app, r"1  dev \(same@example\.test\)  \[Personal\]   ● active   th 82\.5%   · Pro")
        assert has_line(app, r"2  same@example\.test  \[Business\]   th 75%   · Team \(13h ago\)   · 13h ago")
        assert has_line(app, r"3  solo@example\.test   · Plus")


@pytest.mark.parametrize(("mode", "tagged"), [("auto", {"1", "2"}), ("on", {"1", "2", "3"}), ("off", set())])
async def test_every_view_tags_rows_by_ui_org_tag(mode: str, tagged: set[str]) -> None:
    """Claude Swap's app.tag_shown: on always, off never, auto only where another saved account has the
    same email. The tag folds a label's id in ("[Token account · id:9d9b5f]"). As in Claude Swap, the
    disable / enable rows, the switch toast and Next best carry no tag in any mode."""
    settings.set_setting("ui.orgTag", mode)
    rows = [replace(ROWS[0], workspace="Token account [id:9d9b5f]"), ROWS[1],
            Row(ref=AccountRef("record-9", "Solo"), slot=3, email="solo@example.test", workspace="Solo",
                health="Ready", enabled=True)]
    tags = {"1": r"  \[Token account · id:9d9b5f\]", "2": r"  \[Business\]", "3": r"  \[Solo\]"}
    emails = {"1": "same", "2": "same", "3": "solo"}

    def tag(slot: str) -> str:
        return tags[slot] if slot in tagged else ""

    backend = FixtureBackend(replace(STATE, accounts=rows, selected=rows[2]))
    async with dashboard(backend, size=(120, 40)) as (app, pilot):
        for slot in "12":  # One-line rows on the dashboard.
            assert has_line(app, rf"{slot}  {emails[slot]}@example\.test{tag(slot)}   usage unknown")
        assert has_line(app, rf"3  solo@example\.test{tag('3')}   ● active")
        for submenu, tail in (("toggle", "   → disable"), ("remove", "")):
            await press(pilot, *["down"] * SUBMENU_INDEX[submenu], "enter")
            for slot in "123":
                shown = "" if submenu == "toggle" else tag(slot)
                assert has_line(app, rf"{slot}  {emails[slot]}@example\.test{shown}{tail}")
            await press(pilot, "escape")
        await press(pilot, *["down"] * SUBMENU_INDEX["add"], "enter")
        for slot in "123":
            assert has_line(app, rf"Sign in again · #{slot} {emails[slot]}@example\.test{tag(slot).replace('  ', ' ', 1)}")
        await press(pilot, "escape")
        await press(pilot, "s")
        for slot in "123":
            assert has_line(app, rf"{slot}  {emails[slot]}@example\.test{tag(slot)}(   ● active)?")
        await press(pilot, "enter")  # The cursor starts on the selected account, #3.
        assert ("Switched to solo@example.test", "information") in toasts(app)
        await press(pilot, "g")
        candidates = app.screen.query_one("#candidates", Static).content
        assert isinstance(candidates, Text)
        for slot in "12":
            assert re.search(rf"^   {slot}  {emails[slot]}@example\.test  usage unknown$", candidates.plain,
                             re.M), candidates.plain


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_nothing_wraps_at_80x24_and_120x40_and_usage_figures_stay_whole(size: tuple[int, int]) -> None:
    now = time.time() * 1000
    rows = [Row(ref=AccountRef(f"record-{i}", f"ws-{i}"), slot=i + 1, email=f"firstname.lastname{i}@company-domain.example",
                workspace=label, health="Ready", enabled=True, alias="dev" if i == 1 else "",
                threshold=85.0 if i == 1 else None)
            for i, label in enumerate(["Token account [id:9d9b5f]", "Engineering (team, role:owner) [id:aa11bb]",
                                       "Token account [id:cc22dd]", "Personal workspace with a long name"])]
    rows[2] = replace(rows[2], email=rows[0].email)  # One email with two workspaces: tagged under auto.
    # Too long for a Next best row at 80 columns, which carries no tag: the name must give way.
    rows[3] = replace(rows[3], email="firstname.middlename.lastname3@engineering.company-domain.example")
    live = {key(row.ref): Quota(observed_at=now, five_hour=Window(42, now + 3_600_000),
                                weekly=Window(77, now + 2 * 86_400_000, 604800), plan_type="business") for row in rows}
    backend = FixtureBackend(Snapshot(accounts=rows, selected=rows[0], last_routed=rows[1], mode="pinned"), live=live)
    width = size[0]

    def fits() -> None:
        shown = screen(app).splitlines()
        assert all(len(line) <= width for line in shown), [line for line in shown if len(line) > width]

    async with dashboard(backend, size=size) as (app, pilot):
        fits()
        for slot in "234":  # Every one-line row ends with both whole figures.
            assert has_line(app, rf"{slot}  .*   5h 42% · 7d 77%( \(ahead\))?(   ↳ last routed)?")
        assert has_line(app, FOOTER_HOME)
        for submenu, tail in (("toggle", r"   → disable"), ("remove", ""), ("add", "")):
            await press(pilot, *["down"] * SUBMENU_INDEX[submenu], "enter")
            fits()
            for slot in "1234":
                pattern = rf"Sign in again · #{slot} .*" if submenu == "add" else rf"{slot}  .*{tail}"
                assert has_line(app, pattern), (submenu, slot, screen(app))
            await press(pilot, "escape")
        for view in ("s", "w"):
            await press(pilot, view)
            fits()
            assert len(re.findall(r"^\s*5h [━╸─]+  42%", screen(app), re.M)) >= 2
            await press(pilot, "escape")
        await press(pilot, "g")  # Next best: a long name is shortened, the figure stays whole.
        candidates = app.screen.query_one("#candidates", Static).content
        assert isinstance(candidates, Text)
        rows = candidates.plain.splitlines()[1:]
        assert len(rows) == 3 and all(re.fullmatch(r"   \d  .*  7d  77% used( \(line 85%\))?", row) for row in rows), rows
        assert all(len(row) <= width - 4 for row in rows), rows
        assert any("…" in row for row in rows) == (width == 80), rows


async def test_on_the_real_backend_the_plan_badge_keeps_the_stored_plan_and_its_age_under_a_newer_cached_quota(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """codex-multi-auth's cached quota names no plan. When it is newer than the stored reading it is the
    reading a card shows, and the badge still shows the stored plan with the stored reading's age, as
    `coswap list` does."""
    import json
    from pathlib import Path

    from autoswitch_fixtures import keyof, write_pool
    from codex_swap import data_paths, usage_store
    from codex_swap.local import LocalBackend
    from codex_swap.pool import paths
    from codex_swap.usage import FetchOutcome

    asked: list[str] = []
    monkeypatch.setattr(usage_store, "fetch_outcomes", lambda accounts, *_, **__: (
        asked.extend(row["email"] for row in accounts), {key(AccountRef(row["recordId"], row["accountId"])):
                                                         FetchOutcome(error="http-500") for row in accounts})[1])
    write_pool("a")
    now = time.time()
    fetched = now - 13 * 3600
    good = {"fiveHour": {"usedPercent": 30, "resetAtMs": (now + 3600) * 1000, "lengthSeconds": 18000}, "planType": "plus"}
    path = data_paths.usage_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": {keyof("a"): {
        "lastGood": good, "fetchedAt": fetched, "lastAttemptAt": fetched, "nextPollAt": now + 300,
        "pollIntervalS": 600}}}))
    newer = int(now * 1000) - 5000
    (Path(paths.multi_auth_dir()) / "quota-cache.json").write_text(json.dumps({"version": 1, "byEmail": {}, "byAccountId": {
        "ws-a": {"updatedAt": newer, "status": 200, "model": "gpt-5-codex",
                 "primary": {"usedPercent": 44, "windowMinutes": 300}, "secondary": {}}}}))
    shown = LocalBackend().usage(threading.Event())[keyof("a")]
    assert shown.observed_at == newer and shown.five_hour is not None and shown.five_hour.used_percent == 44
    assert (shown.plan_type, shown.plan_at) == ("plus", fetched * 1000)
    app = CodexSwapApp(LocalBackend(), "watch")
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: has_line(app, r"1  a@example\.test   ● active   · Plus \(13h ago\)"), tries=250)
        assert has_line(app, r"5h [━╸─]+  44%")  # The cached quota's reading.
    assert asked == []


# Claude Swap 1.2.0 parity, second pass: the lists, the submenus' returns, the toast, the card's note
# and no saving note.

async def test_lists_stop_at_their_first_and_last_rows() -> None:
    """Claude Swap's menu and account lists are plain ListViews (dashboard.py 207-211, 291-295): ↓ on the
    last row and ↑ on the first stay put, in the menu, its submenus, Switch and an armed Watch."""

    async def stays(pilot: Pilot, keys: str, row: str) -> None:
        for name in keys.split():  # One at a time: two steps round a short list would land where they began.
            await press(pilot, name)
            assert highlighted(pilot.app) == row, name  # type: ignore[arg-type]

    async with dashboard(FixtureBackend()) as (app, pilot):
        await stays(pilot, "up k", "Switch account…")
        await press(pilot, *["down"] * (len(ROOT_MENU) - 1))
        await stays(pilot, "down j", "Quit")
        await press(pilot, "up", "up", "enter")  # Remove account…
        assert app.view == "remove"
        await stays(pilot, "up", "1  same@example.test  [Personal]")
        await press(pilot, "down", "down")
        await stays(pilot, "down", "← back")
        await press(pilot, "escape", "s")
        await stays(pilot, "up k", ROWS[0].label)
        await press(pilot, "down")
        await stays(pilot, "down j", ROWS[1].label)
        await press(pilot, "escape", "w", "s")
        await stays(pilot, "up k", ROWS[0].label)
        await press(pilot, "down")
        await stays(pilot, "down j", ROWS[1].label)


async def test_disable_enable_goes_back_at_once_while_the_change_saves() -> None:
    """Claude Swap's toggle starts the change and goes back to the main menu at once (dashboard.py
    191-194), also when the change is refused because another action runs."""
    backend = FixtureBackend()
    release = threading.Event()

    def change(action: Operation, target: AccountRef | None) -> None:
        release.wait(5)
        backend.actions.append((action, target))

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "toggle") as (app, pilot):
        await pilot.press("down", "enter")
        await wait_until(pilot, lambda: app.view == "home" and highlighted(app) == "Switch account…")
        assert app.busy and backend.actions == []  # Back before the change was saved.
        assert has_line(app, r"menu")
        await pilot.press(*["down"] * 4, "enter")
        await wait_until(pilot, lambda: app.view == "toggle" and highlighted(app) == "1  same@example.test   → disable")
        await pilot.press("enter")  # Refused: the first change still runs. The menu goes back all the same.
        await wait_until(pilot, lambda: app.view == "home" and messages(app).count(BUSY) == 1)
        release.set()
        await settle(pilot)
        assert backend.actions == [("disable", ROWS[1].ref)]
        assert messages(app)[-1] == "Account disabled."
        assert (app.view, highlighted(app)) == ("home", "Switch account…")


async def test_remove_stays_in_its_submenu_and_the_account_leaves_the_list_once_re_read() -> None:
    """Claude Swap starts the removal and stays in the remove submenu (dashboard.py 174-181, app.py
    320-336). Codex Swap's entries follow the pool: the removed account leaves the list once the
    snapshot is re-read, and the highlight stays at its place."""
    other = Row(ref=AccountRef("record-2", "Team"), slot=3, email="other@example.test", workspace="Team",
                health="Ready", enabled=True)
    backend = FixtureBackend(replace(STATE, accounts=[*ROWS, other]))
    release = threading.Event()

    def change(action: Operation, target: AccountRef | None) -> None:
        release.wait(5)
        backend.actions.append((action, target))
        kept = [row for row in backend.state.accounts if row.ref != target]
        backend.state = replace(backend.state, accounts=[replace(row, slot=slot) for slot, row in enumerate(kept, 1)])

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "remove") as (app, pilot):
        await press(pilot, "down", "enter")
        assert app.view == "confirm"
        await pilot.press("y")
        await wait_until(pilot, lambda: app.view == "remove" and app.busy)
        assert highlighted(app) == "2  same@example.test  [Business]"  # Listed until the pool is re-read.
        assert has_line(app, r"menu › remove account")
        release.set()
        await settle(pilot)
        assert backend.actions == [("remove", ROWS[1].ref)]
        assert messages(app)[-1] == "Saved account removed. Its chats are still in Codex."
        assert app.view == "remove"
        # One same@ account is left, so ui.orgTag's auto no longer tags it.
        assert [has_line(app, pattern) for pattern in (r"1  same@example\.test", r"2  other@example\.test",
                                                       r"← back", r"\d  same@example\.test  \[Business\]")] == \
            [True, True, True, False]
        assert highlighted(app) == "2  other@example.test"


async def test_the_switch_toast_names_the_email_only_for_a_switch_and_best_pick() -> None:
    """Claude Swap's switch toast (app.py 276-280): "Switched to <email>", titled "Switch", with no
    workspace tag even where ui.orgTag shows one."""
    settings.set_setting("ui.orgTag", "on")
    now = time.time() * 1000
    live = {key(ROWS[0].ref): Quota(observed_at=now, five_hour=Window(80)),
            key(ROWS[1].ref): Quota(observed_at=now, five_hour=Window(10))}
    backend = FixtureBackend(live=live)
    async with dashboard(backend, "switch") as (app, pilot):
        await press(pilot, "b")
        await press(pilot, "down", "enter")
        assert backend.actions == [("switch", ROWS[1].ref)] * 2
        switched = [(item.message, item.title) for item in app._notifications if item.title == "Switch"]
        assert switched == [("Switched to same@example.test", "Switch")] * 2


async def test_nothing_marks_a_running_edit() -> None:
    """Claude Swap shows nothing while an action runs (its busy toast covers a second action): no note on
    the menu title, the Switch and Watch titles or the Auto-switch view's mode row."""
    backend = FixtureBackend()
    release = threading.Event()

    def change(action: Operation, target: AccountRef | None) -> None:
        release.wait(10)
        backend.actions.append((action, target))

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await pilot.press("enter")
        await wait_until(pilot, lambda: app.view == "home" and app.busy)
        for keys, view, title in ((("down", "down", "down", "down", "enter"), "toggle", r"menu › disable / enable"),
                                  (("escape",), "home", r"menu"), (("s",), "switch", r"switch to which account\?"),
                                  (("escape", "w"), "watch", r"watching all accounts"),
                                  (("escape", "g"), "auto", r"PINNED   selected #1 · last routed — · 2 accounts")):
            await pilot.press(*keys)
            await wait_until(pilot, lambda: app.view == view and has_line(app, title))
            assert app.busy and "saving" not in screen(app)
        release.set()
        await pilot.press("escape")
        await settle(pilot)
        assert backend.actions == [("switch", ROWS[0].ref)]


async def test_a_cards_failure_note_follows_the_latest_pass_and_never_wraps() -> None:
    """The note is the last failure the usage store kept (Backend.usage's display-only field): a later
    pass's kind replaces it, and a long note is cut at the edge rather than wrapped."""
    now = time.time() * 1000

    def failed(kind: str) -> dict[str, Quota]:
        return {key(ROWS[1].ref): Quota(observed_at=now, unavailable=True, last_error=kind)}

    backend = FixtureBackend(live=failed("http-429"))
    async with dashboard(backend, "watch", size=(80, 24)) as (app, pilot):
        assert has_line(app, r"usage unavailable · http-429")
        assert app.last_error(ROWS[1]) == "http-429"
        backend.live = failed("identity-mismatch")
        await press(pilot, "f")
        assert has_line(app, r"usage unavailable · the usage response named another user or workspace")
        backend.live = failed("tls-cert")
        await press(pilot, "f")
        line = next(line for line in screen(app).splitlines() if "usage unavailable ·" in line)
        assert line.strip().startswith("usage unavailable · the TLS certificate was refused") and line.endswith("…")
        assert all(len(shown) <= 80 for shown in screen(app).splitlines())
        assert has_line(app, r"usage unavailable")  # The selected account has no failure to name.


def _seed_failures(failures: dict[str, object]) -> None:
    """Usage rows (by fixture account name) with no reading and a stored lastError, in backoff so no pass
    asks again."""
    import json

    from autoswitch_fixtures import keyof
    from codex_swap import data_paths
    now = time.time()
    rows = {keyof(name): {"lastAttemptAt": now - 60, "consecutiveFailures": 2, "lastError": stored,
                          "backoffUntil": now + 3600} for name, stored in failures.items()}
    path = data_paths.usage_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": rows}))


def _no_requests(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    from codex_swap import usage_store
    asked: list[object] = []
    monkeypatch.setattr(usage_store, "fetch_outcomes", lambda accounts, *_, **__: (asked.extend(accounts), {})[1])
    return asked


@pytest.mark.parametrize(("stored", "note"), [
    ("http-429", "http-429"), ("identity-mismatch", "the usage response named another user or workspace")])
async def test_on_the_real_backend_a_card_without_usage_names_the_last_failure_as_coswap_list_does(
        monkeypatch: pytest.MonkeyPatch, stored: str, note: str) -> None:
    """Claude Swap's card (widgets.py 304-313): "usage unavailable · <note>", in the words `coswap list`
    prints after "usage unavailable" (switcher.ERROR_NOTES), on the main menu's card and on Watch."""
    from autoswitch_fixtures import keyof, write_pool
    from codex_swap.local import LocalBackend
    from codex_swap.switcher import usage_lines

    asked = _no_requests(monkeypatch)
    write_pool("ab")
    _seed_failures({"a": stored, "b": stored})
    shown = LocalBackend().usage(threading.Event())[keyof("a")]
    assert (shown.unavailable, shown.five_hour, shown.weekly, shown.last_error) == (True, None, None, stored)
    listed = LocalBackend().account_usage()[keyof("a")]
    row = LocalBackend().snapshot().accounts[0]
    assert re.sub(r"\x1b\[[0-9;]*m", "", usage_lines(listed, row, time.time())[0]) == f"usage unavailable ({note})"
    app = CodexSwapApp(LocalBackend())
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_until(pilot, lambda: has_line(app, rf"1  a@example\.test   ● active") and has_line(
            app, rf"usage unavailable · {re.escape(note)}"), tries=250)
        await press(pilot, "w")
        await wait_until(pilot, lambda: len(re.findall(rf"^\s*usage unavailable · {re.escape(note)}$", screen(app),
                                                       re.M)) == 2, tries=250)
        assert all(len(line) <= 80 for line in screen(app).splitlines())
    assert asked == []


async def test_on_the_real_backend_only_a_known_failure_kind_reaches_the_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored lastError that is not a kind this code writes (a URL, a message, a token, control
    characters, an exception's class name) never reaches the card, and neither does a kept failure
    while a sentinel says why instead (a disabled account, an expired token), as in `coswap list`."""
    from autoswitch_fixtures import account, keyof, write_pool
    from codex_swap.local import LocalBackend

    asked = _no_requests(monkeypatch)
    junk = {"a": "https://chatgpt.com/backend-api/wham/usage?fixture=1", "b": "Usage request failed: upstream said no",
            "c": "eyJhbGciOiJub25lIn0.eyJzdWIiOiJmaXh0dXJlIn0.sig", "d": "http-429\x1b[2J", "e": "KeyError"}
    write_pool([account(name) for name in junk] + [account("f", enabled=False), account("g", expiresAt=0)])
    _seed_failures({**junk, "f": "http-429", "g": "http-429"})
    found = LocalBackend().usage(threading.Event())
    assert {name: found[keyof(name)].last_error for name in "abcdefg"} == dict.fromkeys("abcdefg")
    assert all(found[keyof(name)].unavailable for name in "abcdefg")
    app = CodexSwapApp(LocalBackend(), "watch")
    async with app.run_test(size=(120, 60)) as pilot:
        await wait_until(pilot, lambda: len(re.findall(r"^\s*usage unavailable$", screen(app), re.M)) == 7, tries=250)
        text = screen(app)
        assert "·  usage" not in text and "usage unavailable ·" not in text
        for fragment in ("chatgpt.com", "upstream", "eyJ", "KeyError", "\x1b"):
            assert fragment not in text
    assert asked == []


# P5: a live `coswap run` session's account and the run-session guard reach the dashboard through the
# real backend, as BackendErrors in Claude Swap's output modal.


def box_text(app: CodexSwapApp) -> str:
    """The text inside a modal's border, its wrapped lines joined back up."""
    inside = [match.group(1).strip() for line in screen(app).splitlines() if (match := re.search(r"│(.*)│", line))]
    return " ".join(part for part in inside if part)


def _local_pool(monkeypatch: pytest.MonkeyPatch) -> tuple[object, Callable[[], bytes]]:
    from autoswitch_fixtures import pool_bytes, write_pool
    from codex_swap import usage_store
    from codex_swap.local import LocalBackend
    from codex_swap.model import ref
    from codex_swap.usage import FetchOutcome
    monkeypatch.setattr(usage_store, "fetch_outcomes", lambda accounts, *_, **__: {
        key(ref(row)): FetchOutcome(error="http-500") for row in accounts})
    write_pool("ab")
    return LocalBackend(), pool_bytes


async def test_the_dashboards_remove_reports_a_live_session_in_claude_swaps_words(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from autoswitch_fixtures import keyof
    from codex_swap import sessions
    backend, pool_bytes = _local_pool(monkeypatch)
    sessions.register(os.getcwd(), keyof("b"), pid=os.getpid())
    before = pool_bytes()
    app = CodexSwapApp(backend, "remove")  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot)
        await press(pilot, "down", "enter")
        assert app.view == "confirm"
        await press(pilot, "enter")
        await wait_until(pilot, lambda: app.view == "output")
        await settle(pilot)
        assert in_box(app, r"Remove account 2 — failed")
        assert (f"Error: Account-2 (b@example.test) has a live session-mode Codex instance (PID {os.getpid()}). "
                "Exit it first, then retry remove.") in box_text(app)
    assert pool_bytes() == before


@pytest.mark.parametrize(("view", "keys", "title"), [("switch", ("down", "enter"), r"Switch to account 2 — failed"),
                                                     ("remove", ("down", "enter", "enter"), r"Remove account 2 — failed")])
async def test_the_dashboards_edits_are_refused_inside_a_session(monkeypatch: pytest.MonkeyPatch, view: str,
                                                                keys: tuple[str, ...], title: str) -> None:
    import os

    from autoswitch_fixtures import keyof
    from codex_swap import sessions
    backend, pool_bytes = _local_pool(monkeypatch)
    sessions.register(os.getcwd(), keyof("a"), pid=os.getpid())
    monkeypatch.setenv(sessions.SESSION_ENV, str(os.getpid()))
    before = pool_bytes()
    app = CodexSwapApp(backend, view)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot)
        await press(pilot, *keys)
        await wait_until(pilot, lambda: app.view == "output")
        await settle(pilot)
        assert in_box(app, title)
        assert f"Error: {sessions.SESSION_SHELL}" in box_text(app)
    assert pool_bytes() == before
