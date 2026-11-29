"""The pool lock must be the same lock codex-multi-auth's router takes on the shared pool."""
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

import oracle
from codex_swap.pool import lock, paths
from codex_swap.pool.lock import PoolLockCorrupted, PoolLockTimeout, file_lock, pool_lock

POOL = {"version": 3, "accounts": [{"refreshToken": "r", "addedAt": 1, "lastUsed": 1}], "activeIndex": 0}
CORRUPT = "Invalid storage lock contents; manual repair required"


@pytest.fixture
def pool(temp_home: Path) -> str:
    path = paths.pool_path()
    Path(path).write_text(json.dumps(POOL))
    return path


def _entries(directory: str) -> list[str]:
    return sorted(os.listdir(directory))


def _candidates(pool_file: str) -> list[str]:
    parent, name = os.path.split(lock.lock_path(pool_file))
    return [entry for entry in os.listdir(parent) if entry.startswith(name + ".candidate-")]


def _generation(pool_file: str) -> int:
    return json.loads(Path(pool_file).read_text()).get("affinityGeneration", 0)


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


def _owner(pid: int, host: str = lock.HOST) -> str:
    return f"{host}.{pid}.{uuid.uuid4()}"


def _hold(home: Path, ms: int) -> subprocess.Popen[str]:
    """Start upstream holding the pool lock for `ms`; returns once it holds it."""
    holder = oracle.spawn("hold", home, ms=ms)
    assert holder.stdout
    line = holder.stdout.readline()
    if line != "LOCKED\n":
        holder.kill()
        raise AssertionError(f"upstream did not take the lock: {line!r} {holder.communicate()[1][-2000:]}")
    return holder


def _finish(process: subprocess.Popen[str]) -> dict:
    out, err = process.communicate(timeout=30)
    assert process.returncode == 0, err[-2000:]
    return json.loads(out.strip().splitlines()[-1])


def _wait_for(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)


# --- Interop with the real upstream lock ---------------------------------------------------


@oracle.requires_oracle
def test_owner_file_and_host_hash_match_upstream(pool: str, temp_home: Path) -> None:
    assert oracle.call("paths", temp_home)["storagePath"] == pool
    holder = _hold(temp_home, 1000)
    try:
        theirs = _entries(lock.lock_path(pool))
    finally:
        _finish(holder)
    assert len(theirs) == 1
    match = lock._OWNER.fullmatch(theirs[0])
    assert match, theirs
    assert match[1] == lock.HOST  # upstream hashes os.hostname() exactly as we do
    assert int(match[2]) == holder.pid

    with pool_lock(pool):
        directory = lock.lock_path(pool)
        ours = _entries(directory)
        assert len(ours) == 1
        match = lock._OWNER.fullmatch(ours[0])
        assert match and match[1] == lock.HOST and int(match[2]) == os.getpid()
        owner_file = os.path.join(directory, ours[0])
        assert os.path.getsize(owner_file) == 0
        if sys.platform != "win32":
            assert os.stat(directory).st_mode & 0o777 == 0o700
            assert os.stat(owner_file).st_mode & 0o777 == 0o600
    assert not os.path.exists(directory)
    assert _candidates(pool) == []


@oracle.requires_oracle
def test_python_waits_for_upstream_holder(pool: str, temp_home: Path) -> None:
    holder = _hold(temp_home, 1500)
    started = time.monotonic()
    with pool_lock(pool):
        waited = time.monotonic() - started
        assert holder.wait(timeout=10) == 0  # it had released before we got the lock
    assert 1.2 <= waited < 5, waited
    assert _finish(holder) == {"released": True}


@oracle.requires_oracle
def test_upstream_waits_for_python_holder(pool: str, temp_home: Path) -> None:
    with pool_lock(pool):
        writer = oracle.spawn("increment", temp_home, times=1)
        _wait_for(lambda: _candidates(pool))  # upstream is now contending for our lock
        time.sleep(0.5)
        assert writer.poll() is None
        assert _generation(pool) == 0
        released = time.monotonic()
    assert _finish(writer) == {"done": 1}
    assert time.monotonic() - released < 5
    assert _generation(pool) == 1
    assert not os.path.exists(lock.lock_path(pool))


@oracle.requires_oracle
def test_timeout_never_evicts_a_live_owner(pool: str, temp_home: Path) -> None:
    holder = _hold(temp_home, 5000)
    directory = lock.lock_path(pool)
    owners = _entries(directory)
    started = time.monotonic()
    with pytest.raises(PoolLockTimeout):
        with pool_lock(pool, timeout=0.5):
            pass
    waited = time.monotonic() - started
    # Gave up on time, well before the 5 s holder released (slow CI runners need headroom).
    assert 0.5 <= waited < 4, waited
    assert _entries(directory) == owners
    assert _candidates(pool) == []
    assert holder.poll() is None
    assert _finish(holder) == {"released": True}


@oracle.requires_oracle
def test_python_recovers_the_lock_of_a_killed_upstream(pool: str, temp_home: Path) -> None:
    holder = _hold(temp_home, 60_000)
    holder.kill()
    holder.communicate()
    directory = lock.lock_path(pool)
    assert lock._OWNER.fullmatch(_entries(directory)[0])[2] == str(holder.pid)  # type: ignore[index]
    started = time.monotonic()
    with pool_lock(pool, timeout=5):
        assert time.monotonic() - started < 1
        assert int(_entries(directory)[0].split(".")[1]) == os.getpid()
    assert not os.path.exists(directory)


@oracle.requires_oracle
def test_upstream_recovers_the_lock_of_a_killed_python(pool: str, temp_home: Path) -> None:
    crash = "import os, sys\nfrom codex_swap.pool.lock import pool_lock\nwith pool_lock(sys.argv[1]):\n    os._exit(0)\n"
    child = subprocess.run([sys.executable, "-c", crash, pool], check=True)
    assert child.returncode == 0
    directory = lock.lock_path(pool)
    (stale,) = _entries(directory)
    assert stale.startswith(lock.HOST + ".")
    started = time.monotonic()
    assert oracle.call("increment", temp_home, times=1) == {"done": 1}
    assert time.monotonic() - started < 5
    assert _generation(pool) == 1
    assert not os.path.exists(directory)


@oracle.requires_oracle
def test_two_entry_lock_needs_manual_repair_in_both(pool: str, temp_home: Path) -> None:
    directory = lock.lock_path(pool)
    os.mkdir(directory)
    entries = sorted([_owner(_dead_pid()), _owner(_dead_pid())])
    for name in entries:
        Path(directory, name).touch()

    started = time.monotonic()
    with pytest.raises(PoolLockCorrupted, match="manual repair required"):
        with pool_lock(pool, timeout=5):
            pass
    assert time.monotonic() - started < 1  # fails fast instead of waiting out the budget
    assert _entries(directory) == entries
    assert _candidates(pool) == []

    # Upstream refuses the same state with the same error, also without retrying.
    started = time.monotonic()
    with pytest.raises(AssertionError, match=CORRUPT):
        oracle.call("increment", temp_home, times=1)
    assert time.monotonic() - started < 5
    assert _entries(directory) == entries
    assert _candidates(pool) == []
    assert _generation(pool) == 0


@oracle.requires_oracle
def test_concurrent_python_and_upstream_writers_lose_nothing(pool: str, temp_home: Path) -> None:
    def generation() -> int:
        try:
            return _generation(pool)
        except (OSError, ValueError):  # unreadable mid-write counts as not yet
            return 0

    # The lock has no fairness: back-to-back transactions starve a polling waiter, so the
    # upstream writer pauses between its transactions to let both sides interleave.
    theirs, ours, interleaved, last_written = 60, 30, 0, None
    writer = oracle.spawn("increment_paced", temp_home, times=theirs, gapMs=5)
    _wait_for(lambda: generation() > 0)  # upstream is writing; overlap from here on
    for _ in range(ours):
        with pool_lock(pool):
            data = json.loads(Path(pool).read_text())
            seen = data.get("affinityGeneration", 0)
            interleaved += last_written is not None and seen != last_written
            data["affinityGeneration"] = last_written = seen + 1
            Path(pool + ".tmp").write_text(json.dumps(data, indent=2))
            os.replace(pool + ".tmp", pool)
        time.sleep(0.01)
    assert _finish(writer) == {"done": theirs}
    assert _generation(pool) == theirs + ours
    assert interleaved >= 3, interleaved  # upstream wrote between our rounds, under the same lock


# --- Python-only rules ----------------------------------------------------------------------


def test_dead_owner_on_this_host_is_recovered(pool: str) -> None:
    directory = lock.lock_path(pool)
    os.mkdir(directory)
    Path(directory, _owner(_dead_pid())).touch()
    started = time.monotonic()
    with pool_lock(pool, timeout=5):
        assert time.monotonic() - started < 1
    assert not os.path.exists(directory)


def test_empty_lock_left_by_an_interrupted_release_is_taken(pool: str) -> None:
    os.mkdir(lock.lock_path(pool))
    with pool_lock(pool, timeout=1):
        assert len(_entries(lock.lock_path(pool))) == 1


@pytest.mark.parametrize("make_owner", [
    pytest.param(lambda: _owner(_dead_pid(), host="0123456789abcdef"), id="dead pid on another host"),
    pytest.param(lambda: _owner(os.getpid()), id="live pid however old"),
    pytest.param(lambda: f"{lock.HOST}.{2**53}.{uuid.uuid4()}", id="pid beyond safe integers"),
    pytest.param(lambda: "not-an-owner", id="unknown name"),
])
def test_locks_that_are_not_provably_dead_are_never_evicted(pool: str, make_owner) -> None:
    directory = lock.lock_path(pool)
    os.mkdir(directory)
    owner = Path(directory, make_owner())
    owner.touch()
    os.utime(owner, (0, 0))
    started = time.monotonic()
    with pytest.raises(PoolLockTimeout):
        with pool_lock(pool, timeout=0.3):
            pass
    assert time.monotonic() - started >= 0.3  # the retry budget is never cut short
    assert _entries(directory) == [owner.name]
    assert _candidates(pool) == []


def test_dead_candidates_are_cleaned_up_but_live_ones_kept(pool: str) -> None:
    directory = lock.lock_path(pool)
    dead, unfinished, live = (Path(f"{directory}.candidate-{suffix}") for suffix in ("dead", "empty", "live"))
    for candidate in (dead, unfinished, live):
        candidate.mkdir()
    Path(dead, _owner(_dead_pid())).touch()
    Path(live, _owner(os.getpid())).touch()
    with pool_lock(pool):
        pass
    assert sorted(_candidates(pool)) == sorted([unfinished.name, live.name])


def test_lock_path_resolves_the_parent_but_not_the_file(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    try:
        os.symlink(real, tmp_path / "link", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert lock.lock_path(str(tmp_path / "link" / "x" / ".." / "pool.json")) == os.path.join(
        os.path.realpath(real), "pool.json.write-lock")


def test_missing_parents_are_created_private(temp_home: Path) -> None:
    target = temp_home / "new" / "deeper" / "pool.json"
    with pool_lock(str(target)):
        pass
    if sys.platform != "win32":
        assert (temp_home / "new").stat().st_mode & 0o777 == 0o700
        assert (temp_home / "new" / "deeper").stat().st_mode & 0o777 == 0o700


def test_retry_budget_follows_upstream_schedule() -> None:
    # min(15 * 1.2^(n-1), 40) ms per failed attempt until the delays cover the wait.
    assert lock._max_attempts(0) == 1
    assert [round(lock._base_delay_ms(n), 3) for n in range(1, 8)] == [15, 18, 21.6, 25.92, 31.104, 37.325, 40]
    assert lock._max_attempts(70) == 5  # 15 + 18 + 21.6 + 25.92 >= 70
    assert lock._max_attempts(10_000) == 254


def test_threads_in_one_process_serialize(pool: str) -> None:
    counter = Path(pool).with_name("counter")
    counter.write_text("0")
    active, peak = [0], [0]

    def work() -> None:
        for _ in range(20):
            with pool_lock(pool):
                assert _candidates(pool) == []  # waiting threads queue on the mutex, not the file lock
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                value = int(counter.read_text())
                time.sleep(0.001)
                counter.write_text(str(value + 1))
                active[0] -= 1

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert int(counter.read_text()) == 80
    assert peak[0] == 1


def test_in_process_wait_is_bounded_by_the_timeout(pool: str) -> None:
    holding, done = threading.Event(), threading.Event()

    def hold() -> None:
        with pool_lock(pool):
            holding.set()
            done.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        holding.wait(10)
        started = time.monotonic()
        with pytest.raises(PoolLockTimeout, match="in this process"):
            with pool_lock(pool, timeout=0.2):
                pass
        # Gave up near the timeout. Windows timers can wake about one tick (15.6 ms) early.
        assert 0.17 <= time.monotonic() - started < 1
        assert _candidates(pool) == []
    finally:
        done.set()
        holder.join()


def test_file_lock_alone_serializes_threads_sharing_a_pid(pool: str) -> None:
    # Without the mutex, threads contend on the directory; our own live pid is never "recovered".
    counter = Path(pool).with_name("counter")
    counter.write_text("0")

    def work() -> None:
        for _ in range(10):
            with file_lock(pool):
                value = int(counter.read_text())
                time.sleep(0.002)
                counter.write_text(str(value + 1))

    threads = [threading.Thread(target=work) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert int(counter.read_text()) == 20


def test_reentry_fails_loudly(pool: str) -> None:
    with pool_lock(pool):
        with pytest.raises(RuntimeError, match="not re-entrant"):
            with pool_lock(pool):
                pass
    with file_lock(pool):
        with pytest.raises(RuntimeError, match="not re-entrant"):
            with file_lock(pool):
                pass
    with pool_lock(pool, timeout=1):
        pass
    assert not os.path.exists(lock.lock_path(pool))
    assert _candidates(pool) == []


def test_release_runs_when_the_body_raises(pool: str) -> None:
    with pytest.raises(ValueError):
        with pool_lock(pool):
            raise ValueError("boom")
    assert not os.path.exists(lock.lock_path(pool))
    with pool_lock(pool, timeout=0):
        pass


def test_release_retries_transient_errors(pool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real_rmdir, failures = os.rmdir, [2]

    def flaky(path, *args, **kwargs):
        if str(path).endswith(".write-lock") and failures[0]:
            failures[0] -= 1
            raise OSError(errno.EBUSY, "busy", path)
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(lock.os, "rmdir", flaky)
    with pool_lock(pool):
        (owner,) = _entries(lock.lock_path(pool))
    assert failures == [0]
    assert not os.path.exists(lock.lock_path(pool))
    assert owner not in lock._abandoned


def test_failed_release_is_recovered_by_this_process(pool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real_unlink = lock._unlink

    def broken(_path: str) -> None:
        raise OSError(errno.EIO, "injected")

    monkeypatch.setattr(lock, "_unlink", broken)
    with pool_lock(pool):
        pass
    (stale,) = _entries(lock.lock_path(pool))
    assert stale in lock._abandoned  # our pid is alive, but this owner is known to be gone
    monkeypatch.setattr(lock, "_unlink", real_unlink)
    started = time.monotonic()
    with pool_lock(pool, timeout=2):
        assert stale not in _entries(lock.lock_path(pool))
    assert time.monotonic() - started < 1
    assert stale not in lock._abandoned
    assert not os.path.exists(lock.lock_path(pool))


def test_windows_liveness_uses_psutil_never_os_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    def kill(*_args: object) -> None:
        raise AssertionError("os.kill terminates processes on Windows")

    monkeypatch.setattr(lock, "_WINDOWS", True)
    monkeypatch.setattr(lock.os, "kill", kill)
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(pid_exists=lambda pid: pid == 41))
    assert lock._dead(42)
    assert not lock._dead(41)


def test_posix_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX only")
    assert lock._dead(_dead_pid())
    assert not lock._dead(os.getpid())
    assert not lock._dead(2**63)  # OverflowError counts as alive, as upstream fails closed

    def denied(*_args: object) -> None:
        raise PermissionError

    monkeypatch.setattr(lock.os, "kill", denied)
    assert not lock._dead(1)
