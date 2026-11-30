"""The session registry: entries, the liveness check on both platforms' code paths, and cleanup."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from codex_swap import data_paths, sessions
from codex_swap.backend import BackendError


@pytest.fixture
def dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_register_writes_a_private_entry_and_unregister_removes_it(temp_home: Path) -> None:
    path = sessions.register("/work/project")
    assert path == data_paths.sessions_dir() / f"{os.getpid()}.json"
    entry = json.loads(path.read_text())
    assert entry["pid"] == os.getpid() and entry["cwd"] == "/work/project" and entry["account"] is None
    assert isinstance(entry["startedAt"], float)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
        assert data_paths.sessions_dir().stat().st_mode & 0o777 == 0o700
    assert sessions.live_sessions() == [entry]
    sessions.unregister(path)
    sessions.unregister(path)  # Already gone is fine.
    assert sessions.live_sessions() == []


def test_dead_and_invalid_entries_are_deleted(temp_home: Path, dead_pid: int) -> None:
    mine = sessions.register("/here")
    sessions.register("/gone", pid=dead_pid)
    directory = data_paths.sessions_dir()
    (directory / "123.json").write_text(json.dumps({"pid": os.getpid()}))  # Named after another pid.
    (directory / "456.json").write_text("{broken")
    (directory / "789.json").write_text("[]")
    (directory / "notes.txt").write_text("kept: not an entry")
    assert [entry["cwd"] for entry in sessions.live_sessions()] == ["/here"]
    assert sorted(p.name for p in directory.iterdir()) == [mine.name, "notes.txt"]


def test_live_sessions_are_ordered_by_start_and_use_the_liveness_seam(temp_home: Path) -> None:
    for pid, started in ((300, 30.0), (100, 10.0), (200, 20.0)):
        sessions.register(f"/p{pid}", pid=pid)
        path = sessions.session_path(pid)
        path.write_text(json.dumps({**json.loads(path.read_text()), "startedAt": started}))
    assert [e["pid"] for e in sessions.live_sessions(alive=lambda pid: True)] == [100, 200, 300]
    assert [e["pid"] for e in sessions.live_sessions(alive=lambda pid: pid != 200)] == [100, 300]
    assert not sessions.session_path(200).exists()


def test_without_a_registry_there_are_no_sessions(temp_home: Path) -> None:
    assert sessions.live_sessions() == []
    assert not data_paths.data_root().exists()


def test_posix_liveness(monkeypatch: pytest.MonkeyPatch, dead_pid: int) -> None:
    if os.name != "nt":
        assert sessions.pid_alive(os.getpid(), windows=False)
        assert not sessions.pid_alive(dead_pid, windows=False)
    for error, alive in ((ProcessLookupError(), False), (PermissionError(), True), (OSError(), False), (None, True)):
        def kill(pid: int, signal: int, error: BaseException | None = error) -> None:
            assert signal == 0, "only probes, never signals"
            if error is not None:
                raise error
        monkeypatch.setattr(sessions.os, "kill", kill)
        assert sessions.pid_alive(4242, windows=False) is alive
    assert not sessions.pid_alive(0, windows=False) and not sessions.pid_alive(-1, windows=False)


def test_windows_liveness_asks_psutil_and_never_calls_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []
    fake = types.ModuleType("psutil")
    fake.pid_exists = lambda pid: asked.append(pid) or pid == 4242  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psutil", fake)

    def kill(pid: int, signal: int) -> None:
        raise AssertionError("os.kill terminates processes on Windows")

    monkeypatch.setattr(sessions.os, "kill", kill)
    assert sessions.pid_alive(4242, windows=True) and not sessions.pid_alive(4343, windows=True)
    assert asked == [4242, 4343]


@pytest.mark.skipif(sys.platform != "win32", reason="psutil is a Windows dependency")
def test_windows_liveness_with_the_real_psutil(dead_pid: int) -> None:
    assert sessions.pid_alive(os.getpid()) and not sessions.pid_alive(dead_pid)


# The session account and the run-session guard (P5)

ACCOUNT = '["record-b", "ws-b"]'


def test_live_pids_for_matches_the_session_account_only(temp_home: Path, dead_pid: int) -> None:
    sessions.register("/one", ACCOUNT)
    sessions.register("/two", ACCOUNT, pid=os.getppid())
    sessions.register("/pool", pid=1)  # follows the shared pool: holds no account
    sessions.register("/gone", ACCOUNT, pid=dead_pid)
    assert sorted(sessions.live_pids_for(ACCOUNT)) == sorted([os.getpid(), os.getppid()])
    assert sessions.live_pids_for('["record-a", "ws-a"]') == []
    entries = [{"pid": 7, "account": ACCOUNT}, {"pid": 8, "account": None}]
    assert sessions.live_pids_for(ACCOUNT, entries) == [7]


def test_the_guard_applies_only_while_the_named_session_is_live_and_has_an_account(
        temp_home: Path, dead_pid: int, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = os.getpid()
    monkeypatch.setenv(sessions.SESSION_ENV, str(pid))
    assert sessions.session_shell() is None, "no entry: a stale exported value never refuses"
    sessions.refuse_session_shell()
    path = sessions.register("/work")
    assert sessions.session_shell() is None, "a session that follows the shared pool is not guarded"
    sessions.register("/work", ACCOUNT)
    assert sessions.session_shell() == json.loads(path.read_text())
    with pytest.raises(BackendError) as refused:
        sessions.refuse_session_shell()
    assert str(refused.value) == (
        "This shell is inside a coswap run session (CODEX_SWAP_SESSION points at it). Changing accounts here would "
        "change the shared pool, not this session's account — unset CODEX_SWAP_SESSION or run from a normal shell.")
    assert sessions.session_shell(alive=lambda _: False) is None, "the launcher has exited"
    for value in ("", " ", "abc", "-1", "1.5", "١"):
        monkeypatch.setenv(sessions.SESSION_ENV, value)
        assert sessions.session_shell() is None
    sessions.register("/gone", ACCOUNT, pid=dead_pid)
    monkeypatch.setenv(sessions.SESSION_ENV, str(dead_pid))
    assert sessions.session_shell() is None
    sessions.session_path(4242).write_text(json.dumps({"pid": 4243, "account": ACCOUNT}))
    assert sessions.session_shell({sessions.SESSION_ENV: "4242"}, alive=lambda _: True) is None, "not that pid's entry"
    monkeypatch.delenv(sessions.SESSION_ENV)
    assert sessions.session_shell() is None
