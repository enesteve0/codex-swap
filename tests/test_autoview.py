"""The Auto-switch view (a port of Claude Swap's tui/autoview.py) on the real backend and engine.

Pilot tests run LocalBackend and the auto-switch engine on the fixture pool in this test's temporary
home. The engine's usage requests are a fake (a failed request, so the readings seeded into the
usage store decide), the dashboard's own requests are another fake, and no token is refreshed. The
signal paths run the real `coswap tui` in a pseudo-terminal (POSIX only).
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import ListView, RichLog

from autoswitch_fixtures import (FAR_MS, STARTED, Clock, Reading, account, keyof, pinned_name, pool, pool_bytes, seed,
                                 state, stop_all_engines, write_pool)
from codex_swap import data_paths, settings
from codex_swap.autoswitch import (AllExhaustedEvent, AutoSwitchEvent, ErrorEvent, NoSwitchEvent, PollEvent,
                                   QuarantineEvent, RestoreEvent, SleepEvent, SwitchEvent, UnquarantineEvent)
from codex_swap.autoswitch_pool import PoolSource, Restored
from codex_swap.fsutil import atomic_write_json
from codex_swap.local import LocalBackend
from codex_swap.model import key, ref
from codex_swap.proxy import policy
from codex_swap.tui import CodexSwapApp
from codex_swap.tui.autoview import event_text
from codex_swap.tui.widgets import DARK, LIGHT, AccountItem
from codex_swap.usage import FetchOutcome
from test_tui import screen, settle, toasts

SWITCH_TO_B = {"a": (92, 10), "b": (10, 10), "c": (40, 10)}
CHILD = Path(__file__).with_name("autoswitch_child.py")
STAMP = r"\d\d:\d\d:\d\d  "


class GatedSource(PoolSource):
    """The engine's pool view, whose hand-back can be held at a gate to catch it in flight, and whose
    next tick can be held (``hold_next_tick``) to catch an engine that is still ticking."""

    def __init__(self, gate: threading.Event | None, **options: Any) -> None:
        super().__init__(**options)
        self.gate = gate
        self.restoring = threading.Event()
        self.tick_gate: threading.Event | None = None
        self.ticking = threading.Event()

    def hold_next_tick(self) -> threading.Event:
        self.tick_gate = threading.Event()
        return self.tick_gate

    def load(self) -> None:
        gate, self.tick_gate = self.tick_gate, None
        if gate is not None:
            self.ticking.set()
            assert gate.wait(20), "the test never let the tick go on"
        super().load()

    def restore_automatic(self, candidates: Collection[str]) -> Restored | None:
        self.restoring.set()
        if self.gate is not None:
            assert self.gate.wait(20), "the test never opened the hand-back gate"
        return super().restore_automatic(candidates)


class EngineBackend(LocalBackend):
    """The real backend; its engines request usage through a fake and never refresh a token."""

    def __init__(self, *, outcome: FetchOutcome = FetchOutcome(error="http-500"),
                 gate: threading.Event | None = None) -> None:
        self.outcome = outcome
        self.gate = gate
        self.engine_fetched: list[str] = []
        self.passes: list[bool] = []  # Per dashboard usage pass: whether it was store-only.
        self.sources: list[GatedSource] = []

    def auto_engine(self, on_event: Callable[[AutoSwitchEvent], None], **_: Any) -> Any:
        def fetch(accounts: list[dict], cancel: threading.Event, **__: Any) -> dict[str, FetchOutcome]:
            self.engine_fetched.extend(row["email"] for row in accounts)
            return {key(ref(row)): self.outcome for row in accounts}

        source = GatedSource(self.gate, fetch=fetch, freshen=lambda row, **__: row)
        self.sources.append(source)
        engine = super().auto_engine(on_event, source=source)
        STARTED.append(engine)
        return engine

    def usage(self, cancel: threading.Event, **options: Any) -> dict:
        self.passes.append(bool(options.get("store_only")))
        return super().usage(cancel, **options)


class AppFetches:
    """The dashboard's own usage requests (usage_store.fetch_outcomes): recorded, never sent."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, accounts: list[dict], *_: Any, **__: Any) -> dict[str, FetchOutcome]:
        self.asked.extend(row["email"] for row in accounts)
        return {key(ref(row)): FetchOutcome(error="http-500") for row in accounts}


@pytest.fixture(autouse=True)
def app_fetches(monkeypatch: pytest.MonkeyPatch) -> AppFetches:
    from codex_swap import usage_store
    fetches = AppFetches()
    monkeypatch.setattr(usage_store, "fetch_outcomes", fetches)
    return fetches


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> Any:
    yield
    stop_all_engines()


@asynccontextmanager
async def auto_view(backend: LocalBackend, view: str = "auto",
                    size: tuple[int, int] = (140, 40)) -> AsyncIterator[tuple[CodexSwapApp, Pilot]]:
    app = CodexSwapApp(backend, view)  # type: ignore[arg-type]
    async with app.run_test(size=size) as pilot:
        await settle(pilot)
        yield app, pilot


async def eventually(pilot: Pilot, condition: Callable[[], object], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition never held")
        await pilot.pause(0.02)


def lines(app: CodexSwapApp) -> list[str]:
    return screen(app).splitlines()


def has_line(app: CodexSwapApp, pattern: str) -> bool:
    """Whether a whole screen line matches ``pattern`` (anchored; leading and trailing space allowed)."""
    return any(re.fullmatch(rf"\s*{pattern}\s*", line) for line in lines(app))


def log_entries(app: CodexSwapApp) -> list[str]:
    """The decision log's entries. RichLog wraps an entry at its write width (the test console's 80
    columns), so lines are joined back up to the next one that starts an entry (a stamp or "—")."""
    entries: list[str] = []
    for strip in app.screen.query_one("#event-log", RichLog).lines:
        line = strip.text.rstrip()
        if re.match(r"\d\d:\d\d:\d\d  |— ", line) or not entries:
            entries.append(line)
        else:
            entries[-1] += " " + line
    return entries


def logged(app: CodexSwapApp, pattern: str) -> bool:
    """Whether a whole entry of the decision log matches ``pattern``."""
    return any(re.fullmatch(pattern, entry) for entry in log_entries(app))


def badge(app: CodexSwapApp) -> str:
    return str(app.screen.query_one("#engine-badge").content).strip()


def restored_to(name: str) -> bool:
    saved = pool()
    return ("pinnedAccountIndex" not in saved and saved["activeIndex"] == "abc".index(name)
            and set(saved["activeIndexByFamily"].values()) == {"abc".index(name)})


def scenario(readings: dict = SWITCH_TO_B, **selection: Any) -> None:
    write_pool(**selection)
    seed(Clock(time.time()), readings)


async def go_live(app: CodexSwapApp, pilot: Pilot) -> None:
    await pilot.press("l")
    await settle(pilot)
    assert app.view == "confirm"
    await pilot.press("enter")
    await eventually(pilot, lambda: badge(app) == "LIVE")


async def live_and_switched(app: CodexSwapApp, pilot: Pilot) -> None:
    await go_live(app, pilot)
    await eventually(pilot, lambda: pinned_name() == "b")
    await eventually(pilot, lambda: logged(app, STAMP + r"Switched Account-1 -> Account-2 \(b@example\.test\) "
                                                      r"\(proactive\)"))


# Opening the view


async def test_opening_the_view_starts_a_dry_run_engine_that_writes_nothing() -> None:
    scenario()
    before = pool_bytes()
    default = signal.getsignal(signal.SIGTERM)
    async with auto_view(EngineBackend(), view="home") as (app, pilot):
        await pilot.press("down", "down", "enter")  # The menu's "Auto-switch view".
        await settle(pilot)
        assert app.view == "auto" and badge(app) == "DRY-RUN"
        await eventually(pilot, lambda: logged(app, STAMP + r"\[dry-run\] would switch Account-1 -> Account-2 "
                                                          r"\(b@example\.test\) \(proactive\)"))
        assert logged(app, "— engine started: DRY-RUN \\(watching only\\) —")
        assert logged(app, STAMP + r"Account-1 \(a@example\.test\): 5h 92% used \(switch at 90%\) \| others: "
                                   r"#2: 5h 10% · 7d 10%, #3: 5h 40% · 7d 10%")
        assert pool_bytes() == before and not data_paths.autoswitch_state_path().exists()
        # While an engine exists, SIGTERM and SIGHUP hand its pin back before the process ends.
        assert signal.getsignal(signal.SIGTERM) == app._on_terminate_signal
        await pilot.press("escape")
        await settle(pilot)
        assert app.view == "home"
        assert signal.getsignal(signal.SIGTERM) == default
    assert pool_bytes() == before and not data_paths.autoswitch_state_path().exists()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_the_view_at_80x24_and_120x40(size: tuple[int, int]) -> None:
    scenario()
    async with auto_view(EngineBackend(), size=size) as (app, pilot):
        await eventually(pilot, lambda: "would switch" in screen(app))
        await settle(pilot)
        assert has_line(app, r"1  a@example\.test   ● active")
        # The switch line's tick (┃) at 90% of the bar, as on Claude Swap's card.
        bar = next(line for line in lines(app) if re.fullmatch(r"\s*5h .*", line))
        cells = re.fullmatch(r"\s*5h ([━╸─┃]+)  92%  resets .*", bar)
        assert cells is not None and cells.group(1).index("┃") == round(0.9 * len(cells.group(1)))
        assert has_line(app, r"7d ━+╸?─+┃─+  10%  resets .*")
        assert has_line(app, r"DRY-RUN   auto-switch · threshold 90% · poll every 60s")
        assert has_line(app, r"AUTOMATIC   selected #1 · last routed — · 3 accounts")
        assert has_line(app, r"Next best")
        assert has_line(app, r"2  b@example\.test  5h  10% used")
        assert has_line(app, r"3  c@example\.test  5h  40% used")
        assert has_line(app, r"— engine started: DRY-RUN \(watching only\) —")
        assert has_line(app, r"l Go live / dry-run\s+t Threshold\s+esc Back\s+\^t Theme")
        order = [re.search(r"([abc])@example\.test", line).group(1)  # type: ignore[union-attr]
                 for line in lines(app) if re.search(r"[abc]@example\.test", line)]
        assert order[:3] == ["a", "b", "c"]  # The card, then the candidates, best first.


async def test_next_best_judges_each_account_on_its_own_line_and_leaves_out_what_a_pin_cannot_use() -> None:
    settings.set_setting("autoswitch.weeklyThreshold", 97)
    marked = account("d", rateLimitResetTimes={policy.workspace_quota_key("gpt-5.2", "ws-d"): FAR_MS})
    write_pool([account(name) for name in "abc"] + [marked])
    seed(Clock(time.time()), {"a": (50, 10), "b": (20, 95), "c": (60, 10), "d": (0, 0)})
    LocalBackend().set_threshold(ref(account("c")), 70)
    async with auto_view(EngineBackend()) as (app, pilot):
        await settle(pilot)
        assert has_line(app, r"DRY-RUN   auto-switch · threshold 90% · weekly 97% · poll every 60s")
        # c's 5h window is 10 points under its own 70% line; b's 7d window only 2 under the weekly line.
        candidates = [line.strip() for line in lines(app) if re.search(r"[bcd]@example\.test", line)]
        assert candidates == ["3  c@example.test  5h  60% used (line 70%)",
                              "2  b@example.test  7d  95% used (line 97%)"]
        assert [row.routable for row in app.accounts] == [True, True, True, False]  # d: the router's marker


async def test_the_dashboard_shows_a_login_the_usage_endpoint_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """b's last good reading says 0% used, but its next read answers 401 token_revoked: Watch's card says
    why with the fix, the main menu's row names the state, and Next best (the engine's own order) puts
    it last instead of first."""
    from codex_swap import usage_store
    from codex_swap.usage import classify_auth
    revoked = json.dumps({"error": {"message": "Encountered invalidated oauth token for user, failing request",
                                    "type": None, "code": "token_revoked", "param": None}, "status": 401}).encode()
    kind, code = classify_auth(401, revoked)
    asked: list[str] = []

    def refusing(accounts: list[dict], *_: Any, **__: Any) -> dict[str, FetchOutcome]:
        asked.extend(row["email"] for row in accounts)
        return {key(ref(row)): FetchOutcome(error=kind, code=code) for row in accounts}

    monkeypatch.setattr(usage_store, "fetch_outcomes", refusing)
    write_pool([account(name) for name in "abc"])
    seed(Clock(time.time()), {"a": (50, 10), "b": Reading(0, 0, age=3000, next_poll=-60), "c": (60, 10)})
    async with auto_view(EngineBackend(), "watch") as (app, pilot):
        await eventually(pilot, lambda: has_line(app, r"⚠ Needs sign-in — coswap add 2 \(token_revoked\)"))
        assert has_line(app, r"└ last seen 0% used · 50m ago")
    async with auto_view(EngineBackend(), "home") as (app, pilot):
        await settle(pilot)
        assert has_line(app, r"2  b@example\.test\s+needs sign-in")
    async with auto_view(EngineBackend()) as (app, pilot):
        await settle(pilot)
        candidates = [line.strip() for line in lines(app) if re.search(r"[bc]@example\.test", line)]
        assert candidates == ["3  c@example.test  5h  60% used", "2  b@example.test  needs sign-in"]
    assert asked == ["b@example.test"], "asked once, then never again"


# Going live


async def test_going_live_asks_first_with_the_action_button_focused() -> None:
    scenario()
    before = pool_bytes()
    async with auto_view(EngineBackend()) as (app, pilot):
        for cancel in (("escape",), ("n",), ("right", "enter")):
            await pilot.press("l")
            await settle(pilot)
            assert app.view == "confirm" and app.focused is not None and app.focused.id == "yes"
            assert has_line(app, r".*│  Go live\s+│.*")
            assert has_line(app, r".*│\s+Go live\s+Cancel\s+│.*")
            await pilot.press(*cancel)
            await settle(pilot)
            assert app.view == "auto" and badge(app) == "DRY-RUN"
        assert pool_bytes() == before and not data_paths.autoswitch_state_path().exists()
        await go_live(app, pilot)
        assert state()["owner"]["pid"] == os.getpid()
        await eventually(pilot, lambda: pinned_name() == "b")
        await eventually(pilot, lambda: logged(app, STAMP + r"Switched Account-1 -> Account-2 \(b@example\.test\) "
                                                          r"\(proactive\)"))
        assert logged(app, r"— engine started: LIVE \(will switch accounts\) —")
        assert state()["owner"]["account"] == keyof("b")
        await eventually(pilot, lambda: has_line(app, r"PINNED   selected #2 · last routed — · 3 accounts"))
        # The footer redraws after the bindings change: `a` appears once the pool is pinned.
        await eventually(pilot, lambda: has_line(app, r"l Go live / dry-run\s+t Threshold\s+a Automatic\s+esc Back"
                                                      r"\s+\^t Theme"))


async def test_l_while_live_goes_back_to_dry_run_and_hands_the_pin_back() -> None:
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("l")
        await eventually(pilot, lambda: badge(app) == "DRY-RUN")
        await eventually(pilot, lambda: restored_to("b") and "owner" not in state())
        await eventually(pilot, lambda: logged(app, STAMP + r"Automatic selection restored; the router resumes at "
                                                          r"Account-2 \(b@example\.test\)"))
        assert app.view == "auto"


async def test_another_live_loop_keeps_the_view_in_dry_run() -> None:
    scenario()
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        record = {"id": "another-engine", "pid": sleeper.pid, "startedAt": time.time(), "heartbeatAt": time.time(),
                  "heartbeatMaxGapS": 1200.0, "account": None, "pending": None, "before": None}
        atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "owner": record})
        before = pool_bytes()
        async with auto_view(EngineBackend()) as (app, pilot):
            await pilot.press("l")
            await settle(pilot)
            await pilot.press("enter")
            message = (f"Another auto-switch engine is live (pid {sleeper.pid}). Stop it first, or watch with "
                       "--dry-run.")
            await eventually(pilot, lambda: (message, "warning") in toasts(app))
            await settle(pilot)
            assert badge(app) == "DRY-RUN" and app.view == "auto"
            assert state()["owner"] == record and pool_bytes() == before
    finally:
        sleeper.kill()
        sleeper.wait()


async def test_going_live_is_refused_inside_a_coswap_run_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run-session guard at engine.claim(): the view stays in dry-run with the guard's words."""
    from codex_swap import sessions
    scenario()
    sessions.register(os.getcwd(), keyof("c"), pid=os.getpid())
    monkeypatch.setenv(sessions.SESSION_ENV, str(os.getpid()))
    before = pool_bytes()
    async with auto_view(EngineBackend()) as (app, pilot):
        await pilot.press("l")
        await settle(pilot)
        await pilot.press("enter")
        await eventually(pilot, lambda: (sessions.SESSION_SHELL, "warning") in toasts(app))
        await settle(pilot)
        assert badge(app) == "DRY-RUN" and app.view == "auto"
    assert pool_bytes() == before and not data_paths.autoswitch_state_path().exists()


# Leaving a live view


async def test_escape_after_a_live_switch_restores_automatic_selection() -> None:
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert app.view == "home"
        assert restored_to("b") and pool()["affinityGeneration"] == 7 and "owner" not in state()
        await eventually(pilot, lambda: has_line(app, r"AUTOMATIC   selected #2 · last routed — · 3 accounts"))


async def test_quit_right_after_escape_waits_for_the_hand_back() -> None:
    scenario()
    gate = threading.Event()
    backend = EngineBackend(gate=gate)
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("escape")
        await eventually(pilot, lambda: app.view == "home")
        await pilot.press("q")  # On the dashboard, while the hand-back is held at the gate.
        await eventually(pilot, backend.sources[0].restoring.is_set)
        await pilot.pause(0.2)
        assert app.is_running and pinned_name() == "b"
        gate.set()
        await eventually(pilot, lambda: not app.is_running)
    assert app.return_value is None
    assert restored_to("b") and "owner" not in state()


async def test_ctrl_c_on_a_live_view_restores_before_the_app_exits() -> None:
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("ctrl+c")
        await eventually(pilot, lambda: not app.is_running)
        assert restored_to("b") and "owner" not in state()


async def test_the_signal_handler_finishes_the_hand_back_before_it_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A closed terminal can stall the event loop, so the SIGHUP/SIGTERM handler itself hands the pin
    back on the main thread before it returns; the app's own exit comes after and must not be needed."""
    from codex_swap.tui import app as app_module
    monkeypatch.setattr(app_module, "SIGNAL_EXIT_GRACE_S", 10**6)  # keep the exit watchdog out of pytest
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        app._on_terminate_signal(signal.SIGTERM, None)
        assert restored_to("b") and "owner" not in state()
        await eventually(pilot, lambda: not app.is_running)


async def test_y_confirms_going_live() -> None:
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await pilot.press("l")
        await settle(pilot)
        assert app.view == "confirm"
        await pilot.press("y")
        await eventually(pilot, lambda: badge(app) == "LIVE")
        await eventually(pilot, lambda: pinned_name() == "b")


async def test_an_exit_that_bypasses_quit_still_hands_the_pin_back() -> None:
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        app.exit()  # Not quit_app: nothing asked to wait. Unmounting the view stops the engine.
        await eventually(pilot, lambda: not app.is_running)
    deadline = time.monotonic() + 15
    while not (restored_to("b") and "owner" not in state()):
        assert time.monotonic() < deadline, "the engine never handed its pin back"
        await asyncio.sleep(0.02)


def test_run_dashboard_waits_for_the_engines_even_when_the_app_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_swap.tui import run_dashboard
    waited: list[CodexSwapApp] = []

    def broken(self: CodexSwapApp, **_: Any) -> None:
        raise RuntimeError("the app failed")

    monkeypatch.setattr(CodexSwapApp, "run", broken)
    monkeypatch.setattr(CodexSwapApp, "stop_engines", lambda self: waited.append(self))
    with pytest.raises(RuntimeError):
        run_dashboard(EngineBackend())
    assert len(waited) == 1


async def test_a_second_ctrl_c_leaves_at_once_and_the_hand_back_still_finishes() -> None:
    scenario()
    gate = threading.Event()
    backend = EngineBackend(gate=gate)
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("ctrl+c")
        await eventually(pilot, backend.sources[0].restoring.is_set)
        assert app.is_running
        await pilot.press("ctrl+c")
        await eventually(pilot, lambda: not app.is_running)
        assert pinned_name() == "b"
    gate.set()
    assert STARTED[-1].stop(wait=True, timeout=15)
    assert restored_to("b") and "owner" not in state()


async def test_a_switch_chosen_during_the_hand_back_lands_after_it() -> None:
    # Pinning the very account the engine pinned while its hand-back is in flight: the hand-back
    # goes first, so the user's pin is not cleared by it.
    scenario()
    gate = threading.Event()
    backend = EngineBackend(gate=gate)
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        await pilot.press("escape")
        await eventually(pilot, lambda: app.view == "home")
        await eventually(pilot, lambda: app.selected_key == keyof("b"))
        await pilot.press("s")

        def highlighted() -> str | None:
            item = app.focused.highlighted_child if isinstance(app.focused, ListView) else None
            return item.row.label if isinstance(item, AccountItem) else None

        await eventually(pilot, lambda: app.view == "switch" and highlighted() is not None
                         and len(app.screen.query(AccountItem)) == 3)
        for _ in range(3):  # The list opens on the selected account; make sure the cursor is on b.
            if highlighted() == "#2 b@example.test · B":
                break
            await pilot.press("down")
        assert highlighted() == "#2 b@example.test · B"
        await pilot.press("enter")
        await eventually(pilot, backend.sources[0].restoring.is_set)
        await pilot.pause(0.2)
        assert app.busy
        gate.set()
        await eventually(pilot, lambda: not app.busy)
        await settle(pilot)
        assert pinned_name() == "b" and "owner" not in state()
        assert ("Switched to b@example.test", "information") in toasts(app)


async def test_going_live_again_waits_for_an_earlier_engine_still_stopping() -> None:
    scenario()
    backend = EngineBackend()
    async with auto_view(backend) as (app, pilot):
        await live_and_switched(app, pilot)
        tick = backend.sources[0].hold_next_tick()
        await pilot.press("t", "right", "enter")  # A session threshold wakes the engine for a tick.
        await eventually(pilot, backend.sources[0].ticking.is_set)
        await pilot.press("escape")  # Stopped, but its tick (and then its hand-back) still runs.
        await eventually(pilot, lambda: app.view == "home")
        await pilot.press("g")
        await eventually(pilot, lambda: app.view == "auto" and len(backend.sources) == 2)
        await pilot.press("l")
        await eventually(pilot, lambda: app.view == "confirm")
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert badge(app) == "DRY-RUN" and pinned_name() == "b"  # Waiting for the first engine.
        tick.set()
        await eventually(pilot, lambda: badge(app) == "LIVE")
        assert not [message for message, severity in toasts(app) if "Another auto-switch engine" in message]
        # The first engine handed its pin back first; the new one owns the pins now (b is below its line).
        assert restored_to("b") and state()["owner"]["id"] == STARTED[-1].id


async def test_a_pin_the_user_chose_before_stays() -> None:
    scenario(pinnedAccountIndex=0)
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        assert state()["owner"]["before"] == {"mode": "pinned", "account": keyof("a")}
        await pilot.press("escape")
        await settle(pilot)
        assert pinned_name() == "b" and "owner" not in state()


async def test_a_returns_to_automatic_and_the_live_engine_then_leaves_the_pool_alone() -> None:
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await live_and_switched(app, pilot)
        await eventually(pilot, lambda: has_line(app, r"PINNED   selected #2 · last routed — · 3 accounts"))
        await pilot.press("a")
        await settle(pilot)
        assert "pinnedAccountIndex" not in pool()
        assert ("Automatic selection is on.", "information") in toasts(app)
        await eventually(pilot, lambda: not has_line(app, r".*\ba Automatic\b.*"))
        after = pool_bytes()
        await pilot.press("escape")
        await settle(pilot)
        assert pool_bytes() == after and "owner" not in state()


# The session threshold


async def test_t_steps_a_session_threshold_that_settings_never_see() -> None:
    settings.set_setting("autoswitch.threshold", 90)
    saved = data_paths.settings_path().read_bytes()
    scenario({"a": (91, 10), "b": (10, 10), "c": (40, 10)})
    async with auto_view(EngineBackend()) as (app, pilot):
        engine = STARTED[-1]
        await eventually(pilot, lambda: logged(app, STAMP + r"\[dry-run\] would switch .*"))
        await pilot.press("t")
        await settle(pilot)
        assert has_line(app, r"DRY-RUN   auto-switch · threshold 90% · poll every 60s   ← → adjust · enter done")
        await pilot.press("right", "right", "right", "left")
        await settle(pilot)
        assert has_line(app, r"DRY-RUN   auto-switch · threshold 92% \(session\) · poll every 60s   ← → adjust · "
                             r"enter done")
        assert app.threshold_pct == 92 and engine.settings.threshold == 90  # Applied when done.
        await pilot.press("enter")
        await settle(pilot)
        assert engine.settings.threshold == 92
        assert has_line(app, r"DRY-RUN   auto-switch · threshold 92% \(session\) · poll every 60s")
        assert logged(app, r"— threshold set to 92% for this session —")
        await eventually(pilot, lambda: logged(app, STAMP + r"no switch: below-threshold \(5h 91% < 92%\)"))
        assert logged(app, STAMP + r"Account-1 \(a@example\.test\): 5h 91% used \(switch at 92%\) .*")
        # Steps outside adjust mode do nothing; settings.json is never written.
        await pilot.press("left", "left")
        await settle(pilot)
        assert engine.settings.threshold == 92 and app.threshold_pct == 92
        assert data_paths.settings_path().read_bytes() == saved
        await pilot.press("escape")
        await settle(pilot)
        assert app.view == "home" and app.threshold_pct == 90
    assert data_paths.settings_path().read_bytes() == saved


async def test_the_threshold_clamps_to_the_setting_range_and_a_net_zero_change_logs_nothing() -> None:
    settings.set_setting("autoswitch.threshold", 99)
    scenario()
    async with auto_view(EngineBackend()) as (app, pilot):
        await pilot.press("t", "right", "right", "enter")
        await settle(pilot)
        assert STARTED[-1].settings.threshold == 99.9
        assert logged(app, r"— threshold set to 99\.9% for this session —")
        await pilot.press("t", "left", "right", "escape")  # Escape ends adjust mode, then stays.
        await settle(pilot)
        assert app.view == "auto" and len([e for e in log_entries(app) if "threshold set" in e]) == 1


# Store-only polling


async def test_the_view_reads_the_store_and_the_dashboard_fetches_again_after_it(
        monkeypatch: pytest.MonkeyPatch, app_fetches: AppFetches) -> None:
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 0.05)
    write_pool()  # No readings: every account is due.
    backend = EngineBackend(outcome=FetchOutcome(skipped="cancelled"))  # Engine requests leave them due.
    async with auto_view(backend) as (app, pilot):
        await eventually(pilot, lambda: backend.engine_fetched and backend.passes.count(True) >= 5)
        assert app_fetches.asked == [] and False not in backend.passes
        await pilot.press("escape")
        await eventually(pilot, lambda: app_fetches.asked)
        assert backend.passes[-1] is False


# Best pick on the real pool


async def test_best_pick_pins_the_most_headroom_and_writes_nothing_when_none_is_better() -> None:
    scenario({"a": (50, 10), "b": (30, 70), "c": (40, 20)})  # Raw headroom: a 50, b 30, c 60.
    async with auto_view(EngineBackend(), view="switch") as (app, pilot):
        assert has_line(app, r"⏎ Switch\s+b Best pick\s+esc Back\s+\^t Theme")
        await pilot.press("b")
        await settle(pilot)
        assert pinned_name() == "c" and pool()["affinityGeneration"] == 6
        assert ("Switched to c@example.test", "information") in toasts(app)
        assert app.view == "switch"
        before = pool_bytes()
        await pilot.press("b")
        await settle(pilot)
        assert pool_bytes() == before
        assert ("Already on the account with the most remaining quota (Account-3).", "warning") in toasts(app)


# Event rendering


EVENTS: list[tuple[AutoSwitchEvent, str]] = [
    (PollEvent(active={"number": 1, "email": "a@example.test"}, headroom={"1": 8.0}, threshold=90.0,
               windows={"1": {"5h": 92.0, "7d": 10.0}}), "muted"),
    (SwitchEvent(trigger="proactive", from_ref={"number": 1}, to_ref={"number": 2, "email": "b@example.test"}),
     "accent"),
    (SwitchEvent(trigger="proactive", from_ref={"number": 1}, to_ref={"number": 2, "email": "b@example.test"},
                 dry_run=True), "accent"),
    (NoSwitchEvent(reason="below-threshold", detail="5h 50% < 90%"), "muted"),
    (QuarantineEvent(number="2", email="b@example.test", reason="refresh-token-invalid"), "sev_warn"),
    (UnquarantineEvent(number="2", email="b@example.test"), "muted"),
    (AllExhaustedEvent(earliest_reset_at="2030-01-01T00:00:00Z"), "sev_crit"),
    (SleepEvent(seconds=600, until="2030-01-01T00:10:00Z"), "muted"),
    (ErrorEvent(message="pool unreadable"), "sev_warn"),
    (RestoreEvent(account={"number": 2, "email": "b@example.test"}), "accent"),
]


@pytest.mark.parametrize("palette", [DARK, LIGHT], ids=["dark", "light"])
@pytest.mark.parametrize(("event", "role"), EVENTS, ids=[event.kind + ("-dry" if getattr(event, "dry_run", False)
                                                                       else "") for event, _ in EVENTS])
def test_event_text_for_every_event_kind(event: AutoSwitchEvent, role: str, palette: Any) -> None:
    text = event_text(event, palette=palette)
    assert isinstance(text, Text)
    assert re.fullmatch(STAMP + re.escape(event.human()), text.plain)
    stamp, message = text.spans
    assert (stamp.start, stamp.end, str(stamp.style)) == (0, 10, palette.muted)
    assert (message.start, message.end, str(message.style)) == (10, len(text.plain), getattr(palette, role))


def test_an_unknown_event_kind_uses_the_foreground() -> None:
    class Other(AutoSwitchEvent):
        kind = "something-new"

        def human(self) -> str:
            return "news"

    assert str(event_text(Other(), palette=DARK).spans[1].style) == DARK.foreground


# Signals: the real `coswap tui` in a pseudo-terminal


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and pseudo-terminals")


class Terminal:
    """`coswap tui` (through autoswitch_child.py, which stubs usage requests and token refresh) in a
    pseudo-terminal; its output is drained on a thread so the app never blocks writing."""

    def __init__(self) -> None:
        import fcntl
        import pty
        import struct
        import termios
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
        env = dict(os.environ, TERM="xterm-256color", NO_COLOR="1", AUTOSWITCH_CHILD_CTTY="1",
                   HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9", ALL_PROXY="http://127.0.0.1:9",
                   NO_PROXY="")
        self.process = subprocess.Popen([sys.executable, str(CHILD), "tui"], stdin=slave, stdout=slave, stderr=slave,
                                        env=env, start_new_session=True)
        os.close(slave)
        self.output = queue.Queue[bytes]()
        self.seen = b""
        self.closed = False
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self) -> None:
        while True:
            try:
                ready, _, _ = select.select([self.master], [], [], 0.1)
                if ready:
                    data = os.read(self.master, 65536)
                    if not data:
                        return
                    self.output.put(data)
            except OSError:
                return

    def text(self) -> str:
        while not self.output.empty():
            self.seen += self.output.get()
        plain = re.sub(rb"\x1b\[[0-9;?<>]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]|\x1b[=>]", b"", self.seen)
        return plain.decode("utf-8", "replace")

    def wait_for(self, check: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while not check():
            if time.monotonic() > deadline or self.process.poll() is not None:
                self.process.kill()
                raise AssertionError(f"never saw {what}; screen tail: {self.text()[-1500:]!r}")
            time.sleep(0.05)

    def send(self, keys: bytes) -> None:
        os.write(self.master, keys)

    def hang_up(self) -> None:
        os.close(self.master)
        self.closed = True

    def finish(self, timeout: float = 30.0) -> int:
        try:
            return self.process.wait(timeout)
        finally:
            if not self.closed:
                os.close(self.master)


@posix_only
@pytest.mark.parametrize("how", ["SIGHUP", "SIGTERM", "terminal-closed"])
def test_a_signal_while_the_view_is_live_hands_the_pin_back_before_the_process_exits(how: str) -> None:
    scenario()
    terminal = Terminal()
    try:
        terminal.wait_for(lambda: "Auto-switch view" in terminal.text(), "the dashboard")
        terminal.send(b"g")
        terminal.wait_for(lambda: "would switch Account-1 -> Account-2" in terminal.text(), "a dry-run decision")
        terminal.send(b"l")
        terminal.wait_for(lambda: "y go live" in terminal.text(), "the confirmation")
        terminal.send(b"\r")
        # The engine marks b pending, writes the pool, then records b as its account: wait for both,
        # or the read below can land between the pool write and the record.
        terminal.wait_for(lambda: pinned_name() == "b" and (state().get("owner") or {}).get("account") == keyof("b"),
                          "the live switch")
        owner = state()["owner"]
        assert owner["pid"] == terminal.process.pid and owner["account"] == keyof("b")
        if how == "terminal-closed":
            terminal.hang_up()  # The kernel sends SIGHUP to the session, and the terminal is gone.
        else:
            terminal.process.send_signal(getattr(signal, how))
        code = terminal.finish()
    finally:
        if terminal.process.poll() is None:
            terminal.process.kill()
    # No other command ran: the exiting process handed its pin back itself.
    assert restored_to("b") and "owner" not in state(), (code, terminal.text()[-1500:])
    assert code in (0, 120), code  # 120: Python could not flush stdout to a terminal that is gone.


@posix_only
def test_the_dashboard_walk_goes_live_switches_and_escape_restores_before_q() -> None:
    scenario()
    terminal = Terminal()
    try:
        terminal.wait_for(lambda: "Auto-switch view" in terminal.text(), "the dashboard")
        terminal.send(b"g")
        terminal.wait_for(lambda: "would switch Account-1 -> Account-2" in terminal.text(), "a dry-run decision")
        terminal.send(b"l")
        terminal.wait_for(lambda: "y go live" in terminal.text(), "the confirmation")
        terminal.send(b"\r")
        terminal.wait_for(lambda: pinned_name() == "b", "the live switch")
        terminal.send(b"\x1b")
        terminal.wait_for(lambda: restored_to("b") and "owner" not in state(), "automatic selection again")
        terminal.send(b"q")
        code = terminal.finish()
    finally:
        if terminal.process.poll() is None:
            terminal.process.kill()
    assert code == 0, terminal.text()[-1500:]
    assert restored_to("b") and "owner" not in state()
