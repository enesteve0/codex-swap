"""`coswap auto` (Claude Swap's _auto_command) and the crash recovery every command runs first.

The loop's signal paths (Ctrl-C, SIGTERM, SIGHUP, and a SIGKILL recovered by the next command)
run the real CLI in a child process (autoswitch_child.py stubs usage requests and token refresh),
on a fixture pool in this test's temporary home.
"""
from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from autoswitch_fixtures import (Clock, Harness, keyof, pinned_name, pool, pool_bytes, seed, state,
                                 stop_all_engines, write_pool)
from codex_swap import autoswitch, data_paths
from codex_swap.cli import main
from codex_swap.fsutil import atomic_write_json
from codex_swap.model import key, ref
from codex_swap.settings import AutoSwitchSettings
from codex_swap.usage import FetchOutcome

CHILD = Path(__file__).with_name("autoswitch_child.py")
STAMP = r"\d\d:\d\d:\d\d  "
SWITCH_TO_B = {"a": (92, 10), "b": (10, 10), "c": (40, 10)}


@pytest.fixture(autouse=True)
def failing_usage_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_swap import usage_store
    monkeypatch.setattr(usage_store, "fetch_outcomes", lambda accounts, *a, **k: {
        key(ref(row)): FetchOutcome(error="http-500") for row in accounts})


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> Any:
    yield
    stop_all_engines()


def run(capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def now_seed(readings: dict) -> None:
    seed(Clock(time.time()), readings)


# The command


def test_dry_run_once_prints_the_decision_and_writes_nothing(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    now_seed(SWITCH_TO_B)
    before = pool_bytes()
    code, out, err = run(capsys, "auto", "--dry-run", "--once")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert len(lines) == 2
    assert re.fullmatch(STAMP + r"Account-1 \(a@example\.test\): 5h 92% used \(switch at 90%\) \| others: "
                        r"#2: 5h 10% · 7d 10%, #3: 5h 40% · 7d 10%", lines[0])
    assert re.fullmatch(STAMP + r"\[dry-run\] would switch Account-1 -> Account-2 \(b@example\.test\) \(proactive\)",
                        lines[1])
    assert pool_bytes() == before and not data_paths.autoswitch_state_path().exists()


def test_once_json_is_one_event_per_line_and_the_exit_code_is_the_outcome(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    now_seed(SWITCH_TO_B)
    code, out, _ = run(capsys, "auto", "--once", "--json")
    events = [json.loads(line) for line in out.splitlines()]
    assert code == 0 and [e["event"] for e in events] == ["poll", "switch"]
    assert all(e["schemaVersion"] == 1 and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", e["ts"]) for e in events)
    assert events[1]["to"] == {"number": 2, "email": "b@example.test"} and events[1]["dryRun"] is False
    assert pinned_name() == "b"
    code, out, _ = run(capsys, "auto", "--once", "--json")
    assert code == 2 and json.loads(out.splitlines()[-1])["reason"] == "below-threshold"
    now_seed({"a": (100, 10), "b": (100, 10), "c": (100, 10)})
    code, out, _ = run(capsys, "auto", "--once", "--json")
    assert code == 3 and json.loads(out.splitlines()[-1])["event"] == "all-exhausted"


def test_flags_override_the_settings(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    now_seed({"a": (85, 10), "b": (10, 10)})
    assert run(capsys, "auto", "--once", "--dry-run")[0] == 2
    code, out, _ = run(capsys, "auto", "--once", "--dry-run", "--threshold", "80", "--json")
    poll = json.loads(out.splitlines()[0])
    assert code == 0 and poll["threshold"] == 80.0
    code, out, _ = run(capsys, "auto", "--once", "--dry-run", "--threshold", "80", "--weekly-threshold", "97",
                       "--strategy", "weekly-first", "--json")
    assert code == 0 and json.loads(out.splitlines()[0])["weeklyThreshold"] == 97.0


def test_help_names_the_exit_codes_and_the_pin_rule(capsys: pytest.CaptureFixture) -> None:
    code, out, _ = run(capsys, "auto", "--help")
    assert code == 0
    assert out.startswith("usage: coswap auto [-h] [--once] [--json] [--interval SECONDS]\n")
    for line in ("  3  blocked: wanted to switch but no viable target / all exhausted",
                 "  coswap auto on                    # clear the pin: back to automatic selection"):
        assert line in out.splitlines()
    assert "returns a pin\nit set to automatic selection" in out


def test_a_second_live_loop_is_refused_in_json_as_one_line(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    live = Harness(settings=AutoSwitchSettings(interval_seconds=0.05))
    live.engine.claim()
    code, out, err = run(capsys, "auto", "--json")
    assert code == 1 and err == ""
    assert out == json.dumps({"schemaVersion": 1, "error": {"type": "EngineBusy", "message": (
        f"Another auto-switch engine is live (pid {os.getpid()}). Stop it first, or watch with --dry-run.")}}) + "\n"
    code, out, _ = run(capsys, "auto", "--json", "--bogus")
    assert code == 1 and json.loads(out)["error"]["type"] == "UsageError" and len(out.splitlines()) == 1


def test_auto_status_says_whether_a_loop_runs_and_owns_the_pin(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    now_seed(SWITCH_TO_B)
    live = Harness(clock=Clock(time.time()), settings=AutoSwitchSettings(interval_seconds=0.05))
    live.engine.claim()
    out = run(capsys, "auto", "status")[1]
    assert out.splitlines()[3:] == [f"Auto-switch loop: running (pid {os.getpid()})", "Loop's pin: none"]
    seed(live.clock, SWITCH_TO_B)
    live.tick()
    out = run(capsys, "auto", "status")[1]
    assert out.splitlines()[3:] == [f"Auto-switch loop: running (pid {os.getpid()})",
                                    "Loop's pin: #2 b@example.test · B (automatic selection returns when the loop stops)"]
    live.engine.stop(wait=True)
    assert run(capsys, "auto", "status")[1].splitlines()[3:] == ["Auto-switch loop: not running"]


# Crash recovery at every command start


VERBS: dict[str, list[str]] = {
    "dashboard": [], "list": ["list"], "ls": ["ls", "--json"], "status": ["status"],
    "switch": ["switch", "--strategy", "best"], "switch-to": ["switch", "1"], "add": ["add"],
    "remove": ["remove", "9", "--yes"], "rm": ["rm", "9", "--yes"], "disable": ["disable", "9"],
    "enable": ["enable", "9"], "threshold": ["threshold"], "priority": ["priority"], "alias": ["alias"],
    "swap": ["swap", "1", "9"], "move": ["move", "1", "9"], "config": ["config", "path"], "theme": ["theme", "dark"],
    "tui": ["tui"], "watch": ["watch"], "run": ["run"], "purge": ["purge"], "auto-status": ["auto", "status"],
    "auto-dry-once": ["auto", "--dry-run", "--once"], "auto-once": ["auto", "--once"],
    "auto-live-loop": ["auto", "--interval", "15"], "upgrade": ["upgrade"], "update": ["update"],
}


@pytest.mark.parametrize("owner", ["no-state-file", "live-owner"])
@pytest.mark.parametrize("verb", VERBS)
def test_every_command_checks_for_a_dead_loop_and_touches_nothing_without_one(
        capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, verb: str, owner: str) -> None:
    write_pool("ab", pinnedAccountIndex=0)
    now_seed({"a": (10, 10), "b": (50, 10)})  # nothing due, nothing to switch for, a is already best
    path = data_paths.autoswitch_state_path()
    if owner == "live-owner":
        live = Harness(settings=AutoSwitchSettings(interval_seconds=0.05))
        live.engine.claim()
        recorded = path.read_bytes()
    checks: list[int] = []
    real = autoswitch.recover_dead_owner
    monkeypatch.setattr(autoswitch, "recover_dead_owner", lambda **kw: checks.append(1) or real(**kw))
    if verb == "auto-live-loop":
        # Only the check is measured here: the loop's own claim and run are stubbed out.
        monkeypatch.setattr(autoswitch.AutoSwitchEngine, "claim", lambda self: None)
        monkeypatch.setattr(autoswitch.AutoSwitchEngine, "run_loop", lambda self: 0)
    before = pool_bytes()
    main(VERBS[verb])
    capsys.readouterr()
    assert checks == [1]
    assert pool_bytes() == before
    if owner == "no-state-file":
        assert not path.exists()
        assert not (path.parent / ".autoswitch_state.lock").exists(), "the check took the state lock for nothing"
    else:
        assert path.read_bytes() == recorded


@pytest.mark.parametrize("argv", [["help"], ["--version"], ["--help"], ["list", "--help"], ["auto", "-h"]])
def test_help_and_version_skip_the_check(capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch,
                                         argv: list[str]) -> None:
    calls: list[int] = []
    monkeypatch.setattr(autoswitch, "recover_dead_owner", lambda **kw: calls.append(1))
    assert main(argv) == 0
    assert calls == []


def test_a_failing_check_never_stops_the_command(capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()

    def broken(**_: Any) -> None:
        raise OSError("disk trouble")

    monkeypatch.setattr(autoswitch, "recover_dead_owner", broken)
    code, out, err = run(capsys, "config", "path")
    assert (code, err) == (0, "") and out.strip().endswith("settings.json")


# The loop's signal paths, in a child process


pytestmark_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


class Child:
    """`coswap auto` running in a child process; its stdout lines arrive on a queue."""

    def __init__(self, *argv: str) -> None:
        env = dict(os.environ, NO_COLOR="1", HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9",
                   ALL_PROXY="http://127.0.0.1:9", NO_PROXY="")
        self.process = subprocess.Popen([sys.executable, str(CHILD), *argv], stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        self.lines: queue.Queue[str] = queue.Queue()
        self.seen: list[str] = []
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.process.stdout or ():
            self.lines.put(line)

    def wait_for(self, pattern: str, timeout: float = 30) -> str:
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                self.process.kill()
                raise AssertionError(f"no line matching {pattern!r} in {self.seen}; stderr: "
                                     f"{(self.process.stderr.read() if self.process.stderr else '')[-2000:]}") from None
            self.seen.append(line)
            if re.search(pattern, line):
                return line

    def finish(self, timeout: float = 30) -> tuple[int, str, str]:
        code = self.process.wait(timeout)
        time.sleep(0.05)
        rest = []
        while not self.lines.empty():
            rest.append(self.lines.get())
        return code, "".join(self.seen + rest), self.process.stderr.read() if self.process.stderr else ""


def restored_to(name: str) -> bool:
    saved = pool()
    return ("pinnedAccountIndex" not in saved and saved["activeIndex"] == "abc".index(name)
            and set(saved["activeIndexByFamily"].values()) == {"abc".index(name)})


@pytestmark_posix
@pytest.mark.parametrize("signame, code", [("SIGINT", 130), ("SIGTERM", 0), ("SIGHUP", 0)])
def test_a_signal_stops_the_live_loop_and_the_pin_returns_to_automatic(signame: str, code: int) -> None:
    write_pool()
    now_seed(SWITCH_TO_B)
    child = Child("auto")
    child.wait_for(r"^\d\d:\d\d:\d\d  Switched Account-1 -> Account-2 \(b@example\.test\) \(proactive\)$")
    assert pinned_name() == "b" and state()["owner"]["pid"] == child.process.pid
    child.process.send_signal(getattr(signal, signame))
    exit_code, out, err = child.finish()
    assert exit_code == code, (out, err)
    assert re.search(r"(?m)^\d\d:\d\d:\d\d  Automatic selection restored; the router resumes at Account-2 "
                     r"\(b@example\.test\)$", out)
    assert ("\nAuto-switch stopped\n" in out) == (signame == "SIGINT")
    assert restored_to("b") and "owner" not in state()


@pytestmark_posix
def test_a_killed_live_loop_is_recovered_by_the_next_command(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    now_seed(SWITCH_TO_B)
    child = Child("auto", "--json")
    child.wait_for(r'"event": "switch"')
    child.process.kill()
    child.finish()
    assert pinned_name() == "b" and state()["owner"]["account"] == keyof("b")
    code, _, err = run(capsys, "list")
    assert code == 0 and err == "Automatic selection restored: a stopped auto-switch loop had pinned Account-2.\n"
    assert restored_to("b") and "owner" not in state()


@pytestmark_posix
def test_a_once_child_keeps_its_pin() -> None:
    write_pool()
    now_seed(SWITCH_TO_B)
    child = Child("auto", "--once")
    code, out, _ = child.finish()
    assert code == 0 and pinned_name() == "b" and "owner" not in state()


def test_the_state_file_is_private_and_holds_no_token() -> None:
    write_pool()
    h = Harness(clock=Clock(time.time()))
    seed(h.clock, SWITCH_TO_B)
    h.engine.claim()
    h.tick()
    path = data_paths.autoswitch_state_path()
    text = path.read_text()
    assert "refresh-" not in text and "access" not in text.lower()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    h.engine.stop(wait=True)
    atomic_write_json(path, {"schemaVersion": 1})
