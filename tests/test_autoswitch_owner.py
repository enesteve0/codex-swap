"""The pin a live auto-switch loop owns (Codex-only; docs/ARCHITECTURE.md, "The auto-switch engine").

A live loop records the pin it set in autoswitch_state.json, with its id, pid, heartbeat and the
mode before its first pin, and hands the pin back to automatic selection on every stop path when
that was the mode before. A command start recovers a dead loop's pin the same way. These tests
run the engine in-process (a background thread where the loop runs); the signal paths of the CLI
loop run in a subprocess in test_autoswitch_cli.py.
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from autoswitch_fixtures import Clock, Harness, stop_all_engines, account, keyof, pinned_name, pool, pool_bytes, seed, state, write_pool
from codex_swap import autoswitch, data_paths
from codex_swap.autoswitch import EngineBusy, RestoreEvent, SwitchEvent, TickOutcome, owner_alive, recover_dead_owner
from codex_swap.cli import main
from codex_swap.fsutil import atomic_write_json
from codex_swap.local import LocalBackend
from codex_swap.model import ref
from codex_swap.pool import store
from codex_swap.settings import AutoSwitchSettings

FAST = AutoSwitchSettings(interval_seconds=0.05)
SWITCH_TO_B = {"a": (92, 10), "b": (10, 10), "c": (40, 10)}


@pytest.fixture(autouse=True)
def failing_usage_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Commands run through main() use the real usage store: a request that is due fails with an
    HTTP 500 instead of leaving the machine."""
    from codex_swap import usage_store
    from codex_swap.model import key
    from codex_swap.usage import FetchOutcome
    monkeypatch.setattr(usage_store, "fetch_outcomes", lambda accounts, *a, **k: {
        key(ref(row)): FetchOutcome(error="http-500") for row in accounts})


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> Any:
    yield
    stop_all_engines()


class Crash(BaseException):
    """Stands in for the process dying at that point (not caught by the engine)."""


def wait_for(condition: Callable[[], bool], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.01)


def switched(h: Harness) -> Callable[[], bool]:
    return lambda: any(isinstance(e, SwitchEvent) and not e.dry_run for e in list(h.events))


def ticks(h: Harness) -> int:
    return sum(1 for e in list(h.events) if e.kind == "poll")


def die(h: Harness) -> None:
    """The engine's process is gone: its record no longer names a live engine."""
    with autoswitch._LIVE_IDS_LOCK:
        autoswitch._LIVE_IDS.discard(h.engine.id)
    h.engine._claimed = False


def owner_record(name: str | None, *, before: dict | None, pid: int, beat: float, pending: str | None = None) -> dict:
    return {"id": "another-engine", "pid": pid, "startedAt": beat, "heartbeatAt": beat, "heartbeatMaxGapS": 1200.0,
            "account": keyof(name) if name else None, "pending": keyof(pending) if pending else None, "before": before}


def write_owner(record: dict) -> None:
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "owner": record})


def restored_to(name: str) -> bool:
    saved = pool()
    return ("pinnedAccountIndex" not in saved and saved["activeIndex"] == "abc".index(name)
            and set(saved["activeIndexByFamily"].values()) == {"abc".index(name)})


def live_loop(**options: Any) -> Harness:
    write_pool(**options.pop("selection", {}))
    h = Harness(settings=FAST, **options)
    seed(h.clock, SWITCH_TO_B)
    return h


# Stop paths


def test_a_normal_stop_hands_the_pin_back_to_automatic_selection() -> None:
    h = live_loop()
    h.engine.start()
    wait_for(switched(h))
    assert pinned_name() == "b"
    owner = state()["owner"]
    assert (owner["id"], owner["pid"], owner["account"], owner["pending"], owner["before"]) == \
        (h.engine.id, os.getpid(), keyof("b"), None, {"mode": "automatic"})
    assert owner["heartbeatMaxGapS"] == autoswitch.MAX_SLEEP_S + autoswitch.TICK_BUDGET_S
    assert h.engine.stop(wait=True, timeout=15)
    assert restored_to("b") and pool()["affinityGeneration"] == 7
    assert "owner" not in state()
    restore = h.last("automatic-restored")
    assert isinstance(restore, RestoreEvent) and restore.account == {"number": 2, "email": "b@example.test"}
    assert recover_dead_owner() is None


def test_an_exception_from_the_frontend_ends_the_loop_and_still_hands_the_pin_back() -> None:
    h = live_loop()
    broken = threading.Event()

    def on_event(event: Any) -> None:
        if broken.is_set():
            raise RuntimeError("the frontend broke")
        if isinstance(event, SwitchEvent):
            broken.set()

    h.on_event = on_event
    failures: list[BaseException] = []
    thread = threading.Thread(target=lambda: _capture(h.engine.run_loop, failures))
    thread.start()
    thread.join(15)
    assert not thread.is_alive() and isinstance(failures[0], RuntimeError)
    assert restored_to("b") and "owner" not in state()


def _capture(run: Callable[[], Any], failures: list[BaseException]) -> None:
    try:
        run()
    except BaseException as error:  # noqa: BLE001
        failures.append(error)


def test_an_interrupt_mid_tick_still_hands_the_pin_back() -> None:
    """A KeyboardInterrupt (a second Ctrl-C) escapes the tick; the loop's finally still restores."""
    h = live_loop()
    calls = []

    def on_event(event: Any) -> None:
        calls.append(event.kind)
        if event.kind == "poll" and "switch" in calls:
            raise KeyboardInterrupt

    h.on_event = on_event
    with pytest.raises(KeyboardInterrupt):
        h.engine.run_loop()
    assert restored_to("b") and "owner" not in state()


def test_a_failing_tick_never_kills_the_loop_and_the_stop_still_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    h = live_loop()
    real = store.read_pool
    failing = threading.Event()

    def read_pool(*args: Any, **kwargs: Any) -> Any:
        if failing.is_set():
            failing.clear()
            raise store.PoolUnreadable("Account storage could not be read; nothing was saved.")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "read_pool", read_pool)
    h.engine.start()
    wait_for(switched(h))
    failing.set()
    wait_for(lambda: "error" in h.kinds())
    count = ticks(h)
    wait_for(lambda: ticks(h) > count + 1)
    assert h.engine.stop(wait=True, timeout=15)
    assert restored_to("b")


def test_a_stop_from_the_loops_own_event_callback_does_not_wait_on_itself() -> None:
    h = live_loop()
    h.on_event = lambda event: h.engine.stop(wait=True) if isinstance(event, SwitchEvent) else None
    h.engine.start()
    assert h.engine._finished.wait(15)
    assert restored_to("b") and "owner" not in state()


def test_going_back_to_dry_run_hands_the_pin_back_after_the_current_tick() -> None:
    h = live_loop()
    h.engine.start()
    wait_for(switched(h))
    h.engine.set_live(False)
    wait_for(lambda: "automatic-restored" in h.kinds())
    assert restored_to("b") and not h.engine.owns_pins and "owner" not in state()
    h.engine.stop(wait=True, timeout=15)


# Crashes, recovered by the next command


def test_a_crash_between_the_ownership_record_and_the_pool_write_is_recovered(monkeypatch: pytest.MonkeyPatch,
                                                                              capsys: pytest.CaptureFixture) -> None:
    write_pool()
    h = Harness()
    seed(h.clock, SWITCH_TO_B)
    h.engine.claim()

    def crash(*_: Any) -> None:
        raise Crash

    real_save = store._save
    monkeypatch.setattr(store, "_save", crash)
    before = pool_bytes()
    with pytest.raises(Crash):
        h.tick()
    die(h)
    owner = state()["owner"]
    assert (owner["account"], owner["pending"], owner["before"]) == (None, keyof("b"), {"mode": "automatic"})
    monkeypatch.setattr(store, "_save", real_save)
    assert main(["list"]) == 0
    assert pool_bytes() == before, "the pool's pin never named the recorded account"
    assert "owner" not in state()


def test_a_crash_after_the_pool_write_before_its_confirmation_is_recovered(monkeypatch: pytest.MonkeyPatch,
                                                                           capsys: pytest.CaptureFixture) -> None:
    write_pool()
    h = Harness()
    seed(h.clock, SWITCH_TO_B)
    h.engine.claim()
    real = store.transaction

    def write_then_crash(change: Any, path: Any = None, **kwargs: Any) -> Any:
        real(change, path, **kwargs)
        raise Crash

    monkeypatch.setattr(store, "transaction", write_then_crash)
    with pytest.raises(Crash):
        h.tick()
    die(h)
    monkeypatch.setattr(store, "transaction", real)
    assert pinned_name() == "b" and state()["owner"]["pending"] == keyof("b")
    assert main(["status"]) == 0
    assert restored_to("b") and pool()["affinityGeneration"] == 7
    assert "owner" not in state()
    assert "Automatic selection restored: a stopped auto-switch loop had pinned Account-2." in capsys.readouterr().err


def test_a_reused_pid_with_a_stale_heartbeat_is_a_dead_owner(capsys: pytest.CaptureFixture) -> None:
    alive_pid = os.getppid()
    write_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    write_owner(owner_record("b", before={"mode": "automatic"}, pid=alive_pid, beat=time.time()))
    before, recorded = pool_bytes(), data_paths.autoswitch_state_path().read_bytes()
    assert main(["status"]) == 0
    assert pool_bytes() == before and data_paths.autoswitch_state_path().read_bytes() == recorded, "a live owner"
    write_owner(owner_record("b", before={"mode": "automatic"}, pid=alive_pid, beat=time.time() - 1201))
    assert main(["status"]) == 0
    assert restored_to("b") and "owner" not in state()


def test_a_dead_owner_that_had_found_a_pin_leaves_it_and_its_record_is_cleared() -> None:
    write_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    write_owner(owner_record("b", before={"mode": "pinned", "account": keyof("a")}, pid=os.getpid(), beat=time.time()))
    before = pool_bytes()
    assert recover_dead_owner() is None
    assert pool_bytes() == before and "owner" not in state()


def test_a_new_live_engine_inherits_a_dead_owners_pin_and_its_before() -> None:
    write_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    write_owner(owner_record("b", before={"mode": "automatic"}, pid=99999, beat=time.time()))
    h = Harness(settings=FAST, alive=lambda pid: False)
    seed(h.clock, {"a": (40, 10), "b": (10, 10), "c": (40, 10)})
    h.engine.claim()
    owner = state()["owner"]
    assert (owner["id"], owner["account"], owner["before"]) == (h.engine.id, keyof("b"), {"mode": "automatic"})
    h.engine.start()
    wait_for(lambda: ticks(h) >= 2)
    assert h.engine.stop(wait=True, timeout=15)
    assert restored_to("b")


@pytest.mark.parametrize("selection", [{"pinnedAccountIndex": 2, "activeIndex": 2}, {"activeIndex": 1}],
                         ids=["user-pinned-another", "user-returned-to-automatic"])
def test_a_new_live_engine_inherits_nothing_once_the_user_changed_a_dead_owners_pin(selection: dict) -> None:
    """A dead owner whose pin the user changed hands over no "before": the new engine must never
    treat the user's pin as its own, so its stop leaves the pool as the user set it."""
    write_pool("abc", **selection)
    write_owner(owner_record("b", before={"mode": "automatic"}, pid=99999, beat=time.time()))
    h = Harness(settings=FAST, alive=lambda pid: False)
    seed(h.clock, {"a": (40, 10), "b": (40, 10), "c": (40, 10)})
    h.engine.claim()
    owner = state()["owner"]
    assert (owner["id"], owner["account"], owner["before"]) == (h.engine.id, None, None)
    user_set = pool_bytes()
    h.engine.start()
    wait_for(lambda: ticks(h) >= 2)
    assert h.engine.stop(wait=True, timeout=15)
    assert pool_bytes() == user_set and "automatic-restored" not in h.kinds()


# The user changes the pin


def test_when_the_user_pins_another_account_the_engine_touches_nothing_on_stop() -> None:
    h = live_loop()
    h.engine.start()
    wait_for(switched(h))
    LocalBackend().change("switch", ref(account("c")))
    count = ticks(h)
    wait_for(lambda: ticks(h) > count + 1)
    assert state()["owner"]["account"] is None and state()["owner"]["before"] is None
    after_user = pool_bytes()
    assert h.engine.stop(wait=True, timeout=15)
    assert pool_bytes() == after_user and pinned_name() == "c"
    assert "automatic-restored" not in h.kinds() and "owner" not in state()


def test_a_pin_the_user_changed_after_the_last_tick_is_left_alone_on_stop() -> None:
    """The record still names the engine's pin when it stops, but the user re-pinned since its last
    tick: the hand-back re-matches by identity inside the transaction and writes nothing."""
    write_pool()
    h = Harness()
    seed(h.clock, SWITCH_TO_B)
    h.engine.claim()
    assert h.tick() is TickOutcome.SWITCHED
    LocalBackend().change("switch", ref(account("c")))
    assert state()["owner"]["account"] == keyof("b")
    after_user = pool_bytes()
    assert h.engine.stop(wait=True)
    assert pool_bytes() == after_user and "automatic-restored" not in h.kinds() and "owner" not in state()


def test_a_dead_owner_whose_pin_the_user_changed_is_left_alone() -> None:
    write_pool("abc", pinnedAccountIndex=2, activeIndex=2)
    write_owner(owner_record("b", before={"mode": "automatic"}, pid=99999, beat=time.time()))
    before = pool_bytes()
    assert recover_dead_owner(alive=lambda pid: False) is None
    assert pool_bytes() == before and "owner" not in state()


def test_when_the_user_returns_to_automatic_the_engine_touches_nothing_on_stop() -> None:
    h = live_loop()
    h.engine.start()
    wait_for(switched(h))
    LocalBackend().change("auto", None)
    count = ticks(h)
    wait_for(lambda: ticks(h) > count + 1)
    assert state()["owner"]["account"] is None and state()["owner"]["before"] is None
    after_user = pool_bytes()
    assert h.engine.stop(wait=True, timeout=15)
    assert pool_bytes() == after_user and "automatic-restored" not in h.kinds()


def test_when_the_user_had_pinned_before_the_engines_pin_stays() -> None:
    h = live_loop(selection={"pinnedAccountIndex": 0})
    h.engine.start()
    wait_for(switched(h))
    assert state()["owner"]["before"] == {"mode": "pinned", "account": keyof("a")}
    assert h.engine.stop(wait=True, timeout=15)
    assert pinned_name() == "b" and "automatic-restored" not in h.kinds() and "owner" not in state()


def test_a_second_switch_keeps_the_first_before() -> None:
    h = live_loop()
    h.engine.start()
    wait_for(switched(h))
    h.clock.advance(301)
    seed(h.clock, {"a": (10, 10), "b": (100, 10), "c": (40, 10)})
    wait_for(lambda: sum(isinstance(e, SwitchEvent) for e in list(h.events)) == 2)
    assert pinned_name() == "a"
    assert state()["owner"]["before"] == {"mode": "automatic"} and state()["owner"]["account"] == keyof("a")
    assert h.engine.stop(wait=True, timeout=15)
    assert restored_to("a")


# --once, two loops, and going live at runtime


def test_once_never_owns_its_pin_and_nothing_restores_it(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    seed(Clock(time.time()), SWITCH_TO_B)
    assert main(["auto", "--once"]) == 0
    assert pinned_name() == "b" and "owner" not in state()
    after = pool_bytes()
    assert main(["list"]) == 0 and main(["auto", "--once"]) == 2
    assert pool_bytes() == after


def test_only_one_live_loop_at_a_time(capsys: pytest.CaptureFixture) -> None:
    first = live_loop()
    first.engine.claim()
    second = Harness(settings=FAST)
    with pytest.raises(EngineBusy, match=f"Another auto-switch engine is live \\(pid {os.getpid()}\\)"):
        second.engine.claim()
    assert main(["auto"]) == 1
    assert capsys.readouterr().err.strip() == (f"Error: Another auto-switch engine is live (pid {os.getpid()}). "
                                               "Stop it first, or watch with --dry-run.")
    assert second.engine.run_loop() == 1
    assert second.events[-1].to_json()["transient"] is False
    first.engine.stop(wait=True)
    second = Harness(settings=FAST)
    second.engine.claim()
    second.engine.stop(wait=True)


def test_once_under_a_live_loop_makes_no_pool_write(monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture) -> None:
    from codex_swap.auth import refresh
    loop = live_loop()
    loop.engine.claim()
    seed(Clock(time.time()), SWITCH_TO_B)
    refreshed: list[Any] = []
    monkeypatch.setattr(refresh, "ensure_fresh", lambda *a, **k: refreshed.append(a))
    before = pool_bytes()
    capsys.readouterr()
    assert main(["auto", "--once", "--json"]) == 2
    events = [__import__("json").loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["event"] == "no-switch" and events[-1]["reason"] == "another-engine-live"
    assert events[-1]["detail"] == f"the auto-switch loop running as pid {os.getpid()} decides switches"
    assert pool_bytes() == before and refreshed == []
    assert main(["auto", "--dry-run", "--once"]) == 0, "a dry-run always runs"
    loop.engine.stop(wait=True)


def test_dry_run_going_live_captures_before_at_the_first_live_pin() -> None:
    """The dashboard's engine starts in dry-run and goes live later: "before" is the mode at the
    first live pin, not at start. Here the pool was pinned at start and automatic when it went live."""
    h = live_loop(selection={"pinnedAccountIndex": 0}, dry_run=True)
    h.engine.start()
    wait_for(lambda: any(isinstance(e, SwitchEvent) and e.dry_run for e in list(h.events)))
    assert not data_paths.autoswitch_state_path().exists(), "dry-run writes nothing"
    LocalBackend().change("auto", None)
    h.engine.set_live(True)
    assert state()["owner"]["before"] is None and h.engine.owns_pins
    wait_for(switched(h))
    assert state()["owner"]["before"] == {"mode": "automatic"}
    assert h.engine.stop(wait=True, timeout=15)
    assert restored_to("b")


def test_a_stop_before_the_loop_starts_still_hands_back_a_claimed_engine() -> None:
    h = live_loop()
    h.engine.claim()
    assert h.engine.tick() is TickOutcome.SWITCHED
    assert h.engine.stop(wait=True)
    assert restored_to("b") and "owner" not in state()
    assert h.engine.run_loop() == 0, "engines are single-use"


def test_the_heartbeat_advances_every_tick() -> None:
    write_pool()
    h = Harness(settings=AutoSwitchSettings(interval_seconds=60.0))
    seed(h.clock, {"a": (50, 10), "b": (10, 10), "c": (40, 10)})
    h.engine.claim()
    first = state()["owner"]["heartbeatAt"]
    h.clock.advance(60)
    h.tick()
    assert state()["owner"]["heartbeatAt"] == first + 60
    h.clock.advance(60)
    h.tick()
    assert state()["owner"]["heartbeatAt"] == first + 120
    assert state()["owner"]["heartbeatMaxGapS"] == autoswitch.MAX_SLEEP_S + autoswitch.TICK_BUDGET_S


# Liveness


def test_an_owner_is_alive_only_with_a_live_pid_and_a_fresh_heartbeat() -> None:
    now = 1000.0
    record = {"id": "x", "pid": 12345, "heartbeatAt": now - 10, "heartbeatMaxGapS": 60.0}
    assert owner_alive(record, now, alive=lambda pid: True)
    assert not owner_alive(record, now, alive=lambda pid: False)
    assert not owner_alive({**record, "heartbeatAt": now - 61}, now, alive=lambda pid: True)
    assert not owner_alive({**record, "heartbeatAt": now + 61}, now, alive=lambda pid: True)
    assert not owner_alive({**record, "pid": True}, now, alive=lambda pid: True)
    assert not owner_alive({**record, "heartbeatMaxGapS": None}, now, alive=lambda pid: True)
    assert not owner_alive(None, now)
    assert not owner_alive({**record, "pid": os.getpid()}, now, alive=lambda pid: True), \
        "this process's pid names a live engine only while that engine is here"
