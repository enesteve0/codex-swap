"""Dashboard behavior through Textual's pilot (ports the TypeScript dashboard tests, plus Python-only checks)."""
from __future__ import annotations

import re
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import AsyncIterator

import pytest
from textual.pilot import Pilot

from codex_swap.backend import BackendError, LoginRequest, Snapshot, Theme
from codex_swap.model import AccountRef, Operation, Quota, Row, Window, key
from codex_swap.tui import CodexSwapApp

ROWS = [Row(ref=AccountRef(f"record-{i}", workspace), slot=i + 1, email="same@example.test", workspace=workspace,
            health="Ready", enabled=True) for i, workspace in enumerate(["Personal", "Business"])]
STATE = Snapshot(accounts=ROWS, selected=ROWS[0], last_routed=None, mode="pinned")
EMPTY = Snapshot(accounts=[], selected=None, last_routed=None, mode="automatic")


class FixtureBackend:
    """Records every write; tests replace methods to script failures or slow calls."""

    def __init__(self, state: Snapshot = STATE, live: dict[str, Quota] | None = None, theme: Theme = "System") -> None:
        self.state = state
        self.live = live or {}
        self.saved_theme: Theme = theme
        self.actions: list[tuple[str, object]] = []
        self.cancels: list[threading.Event] = []
        self.snapshot_reads = 0

    def snapshot(self) -> Snapshot:
        self.snapshot_reads += 1
        return self.state

    def quotas(self, cancel: threading.Event) -> dict[str, Quota]:
        self.cancels.append(cancel)
        return dict(self.live)

    def change(self, action: Operation, target: AccountRef | None) -> None:
        self.actions.append((action, target))

    def add(self, target: AccountRef | None) -> str:
        raise AssertionError("the dashboard never runs sign-in itself")

    def theme(self) -> Theme:
        return self.saved_theme

    def set_theme(self, theme: Theme) -> None:
        self.actions.append(("theme", theme))


def screen(app: CodexSwapApp) -> str:
    """The text currently on screen, line by line, as the user sees it."""
    return "\n".join(strip.text.rstrip() for strip in app.screen._compositor.render_strips())


async def settle(pilot: Pilot) -> None:
    """Let worker threads finish and their callbacks redraw."""
    for _ in range(20):
        await pilot.pause()
        running = [worker for worker in pilot.app.workers if not worker.is_finished]
        if not running:
            break
        await pilot.app.workers.wait_for_complete(running)
    await pilot.pause()


@asynccontextmanager
async def dashboard(backend: FixtureBackend, view: str = "home", notice: str = "") -> AsyncIterator[tuple[CodexSwapApp, Pilot]]:
    app = CodexSwapApp(backend, view, notice)  # type: ignore[arg-type]
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        yield app, pilot


async def press(pilot: Pilot, *keys: str) -> None:
    for name in keys:
        await pilot.press(name)
        await settle(pilot)


# Ported from the TypeScript dashboard tests

async def test_main_menu_exposes_all_eight_actions() -> None:
    async with dashboard(FixtureBackend()) as (app, _):
        text = screen(app)
        for title in ["Switch account", "Watch accounts", "Auto-switch view", "Add account",
                      "Disable / enable account", "Remove account", "Theme", "Quit"]:
            assert title in text
        assert re.search(r"Codex Swap\n2 saved accounts · Pinned\nSelected #1 same@example\.test · Personal\n"
                         r"Last routed —\n> Switch account", text)
        assert "↑ ↓ move · Enter select · q quit" in text


async def test_remove_identifies_the_workspace_and_escape_writes_nothing() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "remove") as (app, pilot):
        await press(pilot, "down", "enter")
        assert "Remove #2 same@example.test · Business?" in screen(app)
        assert "> Cancel" in screen(app)
        await press(pilot, "escape")
        assert backend.actions == []
        assert app.view == "remove"
        assert "> #1 same@example.test · Personal · Ready" in screen(app)


@pytest.mark.parametrize(("view", "action"), [("remove", "remove"), ("switch", "switch"), ("toggle", "disable")])
async def test_remove_switch_and_disable_target_the_exact_selected_entry(view: str, action: str) -> None:
    backend = FixtureBackend()
    async with dashboard(backend, view) as (_, pilot):
        await press(pilot, "down", "enter")
        if view == "remove":
            await press(pilot, "down", "enter")
        assert backend.actions == [(action, ROWS[1].ref)]


async def test_theme_preview_cancels_without_saving() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "theme") as (app, pilot):
        assert app.theme == "ansi-dark"
        await press(pilot, "down")
        assert app.theme == "codex-swap-dark"
        await press(pilot, "down")
        assert app.theme == "codex-swap-light"
        await press(pilot, "escape")
        assert backend.actions == []
        assert app.theme == "ansi-dark"
        assert app.view == "home"


async def test_automatic_mode_clears_a_pin() -> None:
    backend = FixtureBackend()
    async with dashboard(backend, "auto") as (app, pilot):
        assert "> Use automatic selection" in screen(app)
        await press(pilot, "enter")
        assert backend.actions == [("auto", None)]
        assert "Automatic selection is on." in screen(app)


async def test_watch_labels_missing_quota() -> None:
    async with dashboard(FixtureBackend(), "watch") as (app, _):
        assert "Quota unavailable" in screen(app)
        assert "↑ ↓ scroll · Esc back" in screen(app)


async def test_add_new_account_returns_a_login_request_without_a_target() -> None:
    async with dashboard(FixtureBackend(), "add") as (app, pilot):
        await pilot.press("enter")
        await pilot.pause()
    assert app.return_value == LoginRequest(None)


async def test_sign_in_again_targets_the_selected_identity() -> None:
    async with dashboard(FixtureBackend(), "add") as (app, pilot):
        assert "Sign in again · #2 same@example.test · Business" in screen(app)
        await pilot.press("down", "down", "enter")
        await pilot.pause()
    assert app.return_value == LoginRequest(ROWS[1].ref)


async def test_escape_from_add_account_leaves_browser_sign_in_untouched() -> None:
    async with dashboard(FixtureBackend(), "add") as (app, pilot):
        await press(pilot, "escape")
        assert app.is_running
        assert "> Switch account" in screen(app)
    assert app.return_value is None


async def test_an_empty_pool_points_to_add_account() -> None:
    async with dashboard(FixtureBackend(EMPTY), "home") as (app, pilot):
        assert "No saved accounts. Choose Add account." in screen(app)
        assert "> Add account" in screen(app)
        await press(pilot, "enter")
        assert "> Add new account" in screen(app)
        await press(pilot, "escape", "enter")
        assert app.view == "switch"
        assert "No saved accounts. Choose Add account." in screen(app)


async def test_watch_marks_stale_readings_missing_windows_and_whole_percent() -> None:
    now = time.time() * 1000
    cached = {key(ROWS[0].ref): Quota(observed_at=now - 600_000,
                                      five_hour=Window(12.6, now + 2 * 3600_000 + 60_000))}
    async with dashboard(FixtureBackend(replace(STATE, quotas=cached)), "watch") as (app, _):
        text = screen(app)
        assert re.search(r"  5h 13% used · resets in 2h \d+m \(\d\d:\d\d\) \(stale\)", text)
        assert "  7d Not reported (stale)" in text
        assert re.search(r"Business · Ready\n\s+Quota unavailable", text)


async def test_a_stale_selection_reloads_the_list_so_the_user_can_choose_again() -> None:
    moved = [replace(ROWS[0], ref=AccountRef("record-0", "Client"), workspace="Client"), ROWS[1]]
    backend = FixtureBackend()

    def change(action: Operation, target: AccountRef | None) -> None:
        backend.state = replace(STATE, accounts=moved)
        raise BackendError("The selected account or workspace has changed. Reopen the account list.")

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "switch") as (app, pilot):
        await press(pilot, "enter")
        assert "The selected account or workspace has changed. Reopen the account list." in screen(app)
        assert "> #1 same@example.test · Client · Ready" in screen(app)
        assert app.view == "switch"


# Python-only checks

async def test_an_unexpected_failure_shows_a_generic_notice() -> None:
    backend = FixtureBackend()

    def change(action: Operation, target: AccountRef | None) -> None:
        raise OSError("/private/path/openai-codex-accounts.json: permission denied")

    backend.change = change  # type: ignore[method-assign]
    async with dashboard(backend, "toggle") as (app, pilot):
        await press(pilot, "enter")
        assert "Could not save the account change." in screen(app)
        assert "/private/path" not in screen(app)


async def test_successful_edits_show_their_notices_and_switch_and_remove_return_home() -> None:
    backend = FixtureBackend(replace(STATE, accounts=[ROWS[0], replace(ROWS[1], enabled=False, health="Disabled")]))
    async with dashboard(backend, "toggle") as (app, pilot):
        assert "> #1 same@example.test · Personal · Disable" in screen(app)
        assert "  #2 same@example.test · Business · Enable" in screen(app)
        await press(pilot, "enter")
        assert "Account disabled." in screen(app)
        await press(pilot, "down", "enter")
        assert "Account enabled." in screen(app)
        assert app.view == "toggle"
        await press(pilot, "escape", "enter", "down", "enter")
        assert app.view == "home"
        assert "Pinned #2 same@example.test · Business." in screen(app)
        await press(pilot, "down", "down", "down", "down", "down", "enter", "enter", "down", "enter")
        assert app.view == "home"
        assert app.index == 0
        assert "Saved account removed. Its chats are still in Codex." in screen(app)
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
        assert "Saving…" in screen(app)
        await pilot.press("escape", "down", "enter")
        await pilot.pause()
        assert app.view == "switch"
        release.set()
        await settle(pilot)
        assert backend.actions == [("switch", ROWS[0].ref)]
        assert "Pinned #1 same@example.test · Personal." in screen(app)


async def test_pickers_reread_the_snapshot_when_entered() -> None:
    backend = FixtureBackend()
    async with dashboard(backend) as (app, pilot):
        backend.state = replace(STATE, accounts=[ROWS[1]])
        reads = backend.snapshot_reads
        await press(pilot, "enter")
        assert backend.snapshot_reads == reads + 1
        assert "> #2 same@example.test · Business · Ready" in screen(app)
        assert "Personal · Ready" not in screen(app)


async def test_q_quits_only_on_home() -> None:
    async with dashboard(FixtureBackend(), "switch") as (app, pilot):
        await press(pilot, "q")
        assert app.is_running
        assert app.view == "switch"
        await press(pilot, "escape")
        await pilot.press("q")
        await pilot.pause()
        assert not app.is_running
    assert app.return_value is None


async def test_quit_from_the_menu_returns_nothing() -> None:
    async with dashboard(FixtureBackend()) as (app, pilot):
        await pilot.press("up", "enter")
        await pilot.pause()
        assert not app.is_running
    assert app.return_value is None


async def test_theme_enter_saves_and_returns_home() -> None:
    backend = FixtureBackend(theme="Light")
    async with dashboard(backend) as (app, pilot):
        assert app.theme == "codex-swap-light"
        await press(pilot, "up", "up", "enter")
        assert "> Light" in screen(app)
        await press(pilot, "up", "enter")
        assert backend.actions == [("theme", "Dark")]
        assert app.view == "home"
        assert app.theme == "codex-swap-dark"
        assert "Theme saved." in screen(app)


async def test_system_theme_keeps_the_terminals_ansi_colors() -> None:
    async with dashboard(FixtureBackend(), "theme") as (app, pilot):
        await press(pilot, "down", "up")
        assert app.theme == "ansi-dark"
        colors = {segment.style.color for strip in app.screen._compositor.render_strips() for segment in strip
                  if segment.style and segment.style.color}
        assert colors and all(color.triplet is None for color in colors)


async def test_auto_view_shows_the_reason_and_entries_that_cannot_route() -> None:
    rows = [ROWS[0], replace(ROWS[1], health="Needs sign-in")]
    backend = FixtureBackend(Snapshot(accounts=rows, selected=ROWS[0], last_routed=ROWS[0], mode="automatic",
                                      reason="Routing to the account with the most quota left."))
    async with dashboard(backend, "auto") as (app, pilot):
        text = screen(app)
        assert "Last routed #1 same@example.test · Personal" in text
        assert "Routing to the account with the most quota left." in text
        assert "#2 same@example.test · Business · Needs sign-in" in text
        assert "Personal · Ready" not in text
        assert "> Automatic selection is on" in text
        await press(pilot, "enter")
        assert backend.actions == []


async def test_watch_keeps_prior_readings_marked_stale_when_live_usage_is_unavailable() -> None:
    now = time.time() * 1000
    backend = FixtureBackend(live={key(ROWS[0].ref): Quota(observed_at=now, five_hour=Window(41.6), weekly=Window(7))})
    async with dashboard(backend, "watch") as (app, pilot):
        assert "  5h 42% used\n  7d 7% used\n" in screen(app)
        backend.live = {key(ROWS[0].ref): Quota(observed_at=now, unavailable=True)}
        await press(pilot, "escape", "down", "enter")
        assert app.view == "watch"
        assert "  5h 42% used (stale)\n  7d 7% used (stale)\n" in screen(app)


async def test_watch_arrows_scroll_without_wrapping() -> None:
    rows = [replace(ROWS[0], ref=AccountRef(f"record-{i}", "Personal"), slot=i + 1) for i in range(12)]
    async with dashboard(FixtureBackend(replace(STATE, accounts=rows)), "watch") as (app, pilot):
        # 32 rows fit eight entries of three lines each.
        assert "#1 same@example.test" in screen(app) and "#9 same@example.test" not in screen(app)
        await press(pilot, "up")
        assert "#1 same@example.test" in screen(app)
        await press(pilot, "down")
        assert "#1 same@example.test" not in screen(app) and "#9 same@example.test" in screen(app)
        await press(pilot, *["down"] * 15)
        assert "#4 same@example.test" not in screen(app) and "#12 same@example.test" in screen(app)
        assert app.index == 11


async def test_watch_shows_checking_while_usage_loads_and_a_notice_when_it_fails() -> None:
    backend = FixtureBackend()
    release = threading.Event()

    def quotas(cancel: threading.Event) -> dict[str, Quota]:
        release.wait(5)
        raise OSError("network down")

    backend.quotas = quotas  # type: ignore[method-assign]
    async with dashboard(backend) as (app, pilot):
        await pilot.press("down", "enter")
        for _ in range(50):
            await pilot.pause(0.02)
            if "Checking usage…" in screen(app):
                break
        assert "Checking usage…" in screen(app)
        release.set()
        await settle(pilot)
        assert "Checking usage…" not in screen(app)
        assert "Usage refresh unavailable. Cached readings are still shown." in screen(app)


@pytest.mark.parametrize("leave", ["escape", "ctrl+c"])
async def test_leaving_watch_or_quitting_stops_polling(leave: str) -> None:
    backend = FixtureBackend()
    returned = threading.Event()

    def quotas(cancel: threading.Event) -> dict[str, Quota]:
        backend.cancels.append(cancel)
        cancel.wait(5)
        returned.set()
        return {}

    backend.quotas = quotas  # type: ignore[method-assign]
    app = CodexSwapApp(backend, "watch")
    async with app.run_test(size=(100, 32)) as pilot:
        for _ in range(50):
            await pilot.pause(0.02)
            if backend.cancels:
                break
        assert backend.cancels and not backend.cancels[0].is_set()
        await pilot.press(leave)
        await pilot.pause()
        assert backend.cancels[0].is_set()
        assert returned.wait(1)
        assert app.is_running == (leave == "escape")
    assert app._poll_timer is None


async def test_pickers_page_to_the_terminal_height_and_redraw_on_resize() -> None:
    rows = [replace(ROWS[0], ref=AccountRef(f"record-{i}", "Personal"), slot=i + 1) for i in range(12)]
    app = CodexSwapApp(FixtureBackend(replace(STATE, accounts=rows)), "switch")
    async with app.run_test(size=(100, 12)) as pilot:
        await settle(pilot)
        assert re.findall(r"#(\d+) same", screen(app)) == ["1", "2", "3"]
        await press(pilot, "down", "down", "down", "down")
        assert re.findall(r"#(\d+) same", screen(app)) == ["5", "6", "7"]
        assert "> #5 same@example.test" in screen(app)
        await pilot.resize_terminal(100, 32)
        await settle(pilot)
        assert re.findall(r"#(\d+) same", screen(app)) == [str(slot) for slot in range(1, 13)]


async def test_watch_and_auto_keep_polling_until_left(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codex_swap.tui.app.WATCH_SECONDS", 0.05)
    monkeypatch.setattr("codex_swap.tui.app.AUTO_SECONDS", 0.05)
    for view in ("watch", "auto"):
        backend = FixtureBackend()
        async with dashboard(backend, view) as (app, pilot):
            await pilot.pause(0.4)
            await settle(pilot)
            assert backend.snapshot_reads >= 4
            assert len(backend.cancels) >= (3 if view == "watch" else 0)
            await press(pilot, "escape")
            reads, checks = backend.snapshot_reads, len(backend.cancels)
            await pilot.pause(0.3)
            assert (backend.snapshot_reads, len(backend.cancels)) == (reads, checks)


async def test_a_failed_theme_save_stays_on_the_preview() -> None:
    backend = FixtureBackend()

    def set_theme(theme: Theme) -> None:
        raise OSError("read-only config")

    backend.set_theme = set_theme  # type: ignore[method-assign]
    async with dashboard(backend, "theme") as (app, pilot):
        await press(pilot, "down", "enter")
        assert app.view == "theme"
        assert app.theme == "codex-swap-dark"
        assert "Could not save the theme." in screen(app)
        await press(pilot, "escape")
        assert app.theme == "ansi-dark"


async def test_an_initial_notice_and_an_unreadable_pool_are_shown() -> None:
    async with dashboard(FixtureBackend(), notice="Signed in as same@example.test.") as (app, _):
        assert "Signed in as same@example.test." in screen(app)
    backend = FixtureBackend()

    def snapshot() -> Snapshot:
        raise OSError("unreadable")

    backend.snapshot = snapshot  # type: ignore[method-assign]
    async with dashboard(backend) as (app, _):
        assert "Saved accounts could not be read. Check the Codex account store." in screen(app)
        assert "No saved accounts. Choose Add account." in screen(app)
        assert "> Switch account" in screen(app)
