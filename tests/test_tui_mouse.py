"""The mouse (on, as in Claude Swap's app) never gets around a live auto-switch engine's hand-back.

Clicks here arrive the way the terminal driver delivers them: MouseDown and MouseUp posted to the
app, so App.on_event sees them and makes the Click (Textual's pilot.click bypasses App.on_event).
The pool, the engine and its gated hand-back are test_autoview's real fixtures.
"""
from __future__ import annotations

import threading
from typing import Any

from textual import events
from textual.pilot import Pilot
from textual.widget import Widget
from textual.widgets import Footer

from autoswitch_fixtures import pinned_name, state
from test_autoview import (EngineBackend, app_fetches, auto_view, eventually, live_and_switched,  # noqa: F401
                           no_engine_outlives_its_test, restored_to, scenario)
from codex_swap.tui.widgets import MenuItem
from test_tui import screen


async def driver_click(pilot: Pilot, widget: Widget, offset: tuple[int, int] = (1, 0)) -> None:
    """Click `widget` as the driver does: a MouseDown and a MouseUp posted to the app.

    Posted back to back: App.on_event makes a Click only when both land on the same widget, so a
    recompose between them (the footer's, after a screen resume) would send the click nowhere."""
    x, y = widget.region.offset + offset
    for kind in (events.MouseDown, events.MouseUp):
        pilot.app.post_message(kind(widget, x, y, 0, 0, 1, False, False, False, screen_x=x, screen_y=y))
    await pilot.pause()
    await pilot.pause()


def menu_row(pilot: Pilot, label: str) -> MenuItem:
    return next(item for item in pilot.app.screen.query(MenuItem) if str(item.query_one("MenuLabel").content) == label)


def footer_key(pilot: Pilot, key: str) -> Any:
    return next(widget for widget in pilot.app.screen.query_one(Footer).children if getattr(widget, "key", None) == key)


async def footer_key_at_rest(pilot: Pilot, key: str, offset: tuple[int, int] = (1, 0)) -> Any:
    """The footer's `key` once the footer is at rest: the same widget on two looks, and the one the
    compositor has where the click goes. A screen resume recomposes the footer after a refresh,
    replacing every key, which on a slow runner (Windows CI) can still be under way."""
    previous = None
    for _ in range(100):
        await pilot.pause(0.02)
        current = next((widget for footer in pilot.app.screen.query(Footer) for widget in footer.children
                        if getattr(widget, "key", None) == key), None)
        if current is not None and current is previous and current.region.width:
            try:
                if pilot.app.get_widget_at(*(current.region.offset + offset))[0] is current:
                    return current
            except Exception:  # noqa: BLE001 - NoWidget while the layout settles
                pass
        previous = current
    raise AssertionError(f"the footer's {key!r} key never came to rest")


async def test_a_click_on_the_footer_q_waits_for_the_hand_back() -> None:
    scenario()
    gate = threading.Event()
    backend = EngineBackend(gate=gate)
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("escape")  # The engine stops; its hand-back is held at the gate.
        await eventually(pilot, lambda: app.view == "home")
        await driver_click(pilot, await footer_key_at_rest(pilot, "q"))
        await eventually(pilot, lambda: app._quitting)
        await eventually(pilot, backend.sources[0].restoring.is_set)
        await pilot.pause(0.2)
        assert app.is_running and app._quitting and pinned_name() == "b"
        gate.set()
        await eventually(pilot, lambda: not app.is_running)
    assert app.return_value is None
    assert restored_to("b") and "owner" not in state()


async def test_a_click_on_the_quit_row_waits_for_the_hand_back() -> None:
    scenario()
    gate = threading.Event()
    backend = EngineBackend(gate=gate)
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("escape")
        await eventually(pilot, lambda: app.view == "home" and bool(app.screen.query(MenuItem)))
        await driver_click(pilot, menu_row(pilot, "Quit"))
        await eventually(pilot, lambda: app._quitting)
        await pilot.pause(0.2)
        assert app.is_running and pinned_name() == "b"
        gate.set()
        await eventually(pilot, lambda: not app.is_running)
    assert app.return_value is None
    assert restored_to("b") and "owner" not in state()


async def test_clicks_are_ignored_while_a_quit_waits_for_the_hand_back() -> None:
    """A click while quitting would otherwise act like a key: here "Add new account" would leave for
    sign-in at once, before the engine had handed its pin back."""
    scenario()
    gate = threading.Event()
    backend = EngineBackend(gate=gate)
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("escape")
        await eventually(pilot, lambda: app.view == "home")
        await pilot.press("down", "down", "down", "enter")  # Add account…
        await eventually(pilot, lambda: app.view == "add" and "Add new account" in screen(app))
        await pilot.press("q")  # q quits from a submenu too; the quit waits at the gate.
        await eventually(pilot, lambda: app._quitting)
        await driver_click(pilot, menu_row(pilot, "Add new account"))
        await driver_click(pilot, await footer_key_at_rest(pilot, "s"))
        await pilot.pause(0.2)
        assert app.is_running and app.view == "add" and pinned_name() == "b"
        gate.set()
        await eventually(pilot, lambda: not app.is_running)
    assert app.return_value is None  # Not a sign-in request.
    assert restored_to("b") and "owner" not in state()


async def test_a_driver_click_reaches_the_dashboard_when_nothing_is_quitting() -> None:
    """The control for the test above: the same click on "Add new account" leaves for sign-in."""
    scenario()
    async with auto_view(EngineBackend(), view="add") as (app, pilot):
        await eventually(pilot, lambda: "Add new account" in screen(app))
        await driver_click(pilot, menu_row(pilot, "Add new account"))
        await eventually(pilot, lambda: not app.is_running)
    assert app.return_value is not None and app.return_value.target is None
