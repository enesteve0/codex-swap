"""The pool's cross-process write lock (codex-multi-auth storage/file-lock.js).

codex-multi-auth's own router may write the same pool at the same time, so this takes the
exact same lock: a `<pool>.write-lock` directory holding one empty owner file named
`<host hash>.<pid>.<uuid>`. A writer fills a candidate directory first and publishes it
with one rename, so a published lock always names its owner. A lock is taken over only
when its owner is a dead process on this host; a live owner is never evicted, however old.
"""
from __future__ import annotations

import errno
import itertools
import os
import random
import re
import socket
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256

# sha256 of os.hostname(), as upstream hashes it (file-lock.js:10).
HOST = sha256(socket.gethostname().encode("utf-8")).hexdigest()[:16]
_OWNER = re.compile(r"([a-f0-9]{16})\.([1-9][0-9]*)\.([a-f0-9-]{36})")
_MAX_SAFE_INTEGER = 2**53 - 1
_WINDOWS = sys.platform == "win32"

# Rename failures that can mean a published lock is in the way (file-lock.js:179-189).
_CONTENTION = {errno.ENOTEMPTY, errno.EEXIST, errno.EPERM, errno.EACCES}
# Other failures that are retried until the budget runs out (file-lock.js:197).
_RETRYABLE = {errno.EBUSY, errno.EPERM, errno.EACCES, errno.EAGAIN}
# Release retries on upstream's default file retry codes (fs-retry.js FILE_RETRY_CODES).
_RELEASE_RETRYABLE = {errno.EBUSY, errno.EPERM, errno.EAGAIN, errno.ENOTEMPTY, errno.EACCES}

# Owners whose release failed in this process; their locks may be recovered despite our live pid.
_abandoned: set[str] = set()
_held = threading.local()
_mutex = threading.Lock()
_mutex_holder: int | None = None


class PoolLockError(Exception):
    """The pool lock could not be taken."""


class PoolLockTimeout(PoolLockError):
    """Another live writer held the lock for the whole wait."""


class PoolLockCorrupted(PoolLockError):
    """The lock directory is not one a writer leaves behind; it needs manual repair."""


class _Busy(Exception):
    """One publish attempt found the lock held."""


def lock_path(path: str) -> str:
    """The lock directory for `path`: its name plus `.write-lock`, under the parent's real path."""
    absolute = os.path.abspath(path)
    return os.path.join(os.path.realpath(os.path.dirname(absolute)), os.path.basename(absolute)) + ".write-lock"


def _make_private_dirs(directory: str) -> None:
    """mkdir -p with mode 0700 on every level it creates, like Node's recursive mkdir."""
    missing: list[str] = []
    while not os.path.isdir(directory) and directory != os.path.dirname(directory):
        missing.append(directory)
        directory = os.path.dirname(directory)
    for level in reversed(missing):
        try:
            os.mkdir(level, 0o700)
        except FileExistsError:
            if not os.path.isdir(level):
                raise


def _dead(pid: int) -> bool:
    """Whether `pid` is gone. Anything but "no such process" counts as alive."""
    if _WINDOWS:
        import psutil  # os.kill(pid, 0) would terminate the process on Windows.

        try:
            return not psutil.pid_exists(pid)
        except (OverflowError, ValueError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _remove_empty(directory: str) -> None:
    try:
        os.rmdir(directory)
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _recover_dead_owner(directory: str) -> None:
    """Remove a lock whose owner died on this host, and nothing else (file-lock.js:83-122)."""
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            raise PoolLockCorrupted(f"Invalid storage lock at {directory}; manual repair required")
        entries = os.listdir(directory)
    except FileNotFoundError:
        return
    if not entries:  # A release or recovery was interrupted.
        _remove_empty(directory)
        return
    if len(entries) != 1:
        raise PoolLockCorrupted(f"Invalid storage lock contents at {directory}; manual repair required")
    name = entries[0]
    owner = _OWNER.fullmatch(name)
    if not owner or owner[1] != HOST or int(owner[2]) > _MAX_SAFE_INTEGER:
        return
    if name not in _abandoned and not _dead(int(owner[2])):
        return
    try:
        os.unlink(os.path.join(directory, name))
    except FileNotFoundError:
        return
    _abandoned.discard(name)
    # Never remove recursively: another writer may already have published a new lock here.
    _remove_empty(directory)


def _recover_dead_candidates(lock: str) -> None:
    """Remove candidates that dead writers never published (file-lock.js:123-141)."""
    parent, name = os.path.split(lock)
    prefix = name + ".candidate-"
    with os.scandir(parent) as entries:
        candidates = [e.path for e in entries if e.name.startswith(prefix) and e.is_dir(follow_symlinks=False)]
    for candidate in candidates:
        try:
            owners = os.listdir(candidate)
            # An empty candidate may belong to a live writer still creating its owner file.
            if len(owners) == 1 and _OWNER.fullmatch(owners[0]):
                _recover_dead_owner(candidate)
        except (OSError, PoolLockError):
            pass  # Upstream logs and defers this; the next writer tries again.


def _publish(candidate: str, lock: str) -> None:
    """One attempt to rename the candidate onto the lock; raises _Busy if a lock is there."""
    try:
        # A plain rename, never shutil.move: move would nest the candidate inside a held lock.
        # Windows refuses to rename onto an existing directory with EEXIST or EACCES.
        os.rename(candidate, lock)
    except OSError as error:
        if error.errno not in _CONTENTION:
            raise
        # Permission errors without a destination are not lock contention.
        if error.errno in (errno.EPERM, errno.EACCES) and not os.path.lexists(lock):
            raise
        _recover_dead_owner(lock)
        raise _Busy from None


def _base_delay_ms(failed_attempt: int) -> float:
    return min(15 * 1.2 ** (failed_attempt - 1), 40)


def _max_attempts(wait_ms: float) -> int:
    """Attempts whose zero-jitter delays add up to at least `wait_ms` (file-lock.js:30-38)."""
    attempts, covered = 1, 0.0
    while covered < wait_ms:
        covered += _base_delay_ms(attempts)
        attempts += 1
    return attempts


def _release(directory: str, owner: str) -> None:
    """Remove our owner file, then the directory if it is empty. Never raises."""
    for attempt in range(1, 7):
        try:
            _unlink(os.path.join(directory, owner))
            _remove_empty(directory)
            return
        except OSError as error:
            if error.errno not in _RELEASE_RETRYABLE or attempt == 6:
                break
            time.sleep(0.025)
    _abandoned.add(owner)
    _retry_abandoned(directory, owner, 30)


def _retry_abandoned(directory: str, owner: str, remaining: int) -> None:
    """Keep retrying a failed release in the background, every 250 ms (file-lock.js:60-82)."""
    def attempt() -> None:
        try:
            _unlink(os.path.join(directory, owner))
            _remove_empty(directory)
            _abandoned.discard(owner)
        except OSError:
            if remaining > 1:
                _retry_abandoned(directory, owner, remaining - 1)

    timer = threading.Timer(0.25, attempt)
    timer.daemon = True
    timer.start()


@contextmanager
def file_lock(path: str, timeout: float = 10.0) -> Iterator[None]:
    """Hold codex-multi-auth's cross-process write lock on `path` (withFileTransactionLock).

    Raises PoolLockTimeout when a live writer holds it for the whole `timeout` (seconds),
    PoolLockCorrupted when the lock needs manual repair, and RuntimeError when this thread
    already holds it. Pool writers use pool_lock, which also serializes this process.
    """
    absolute = os.path.abspath(path)
    _make_private_dirs(os.path.dirname(absolute))
    lock = lock_path(absolute)
    held: set[str] = _held.__dict__.setdefault("locks", set())
    if lock in held:
        raise RuntimeError(f"{lock} is already held by this thread; the lock is not re-entrant")
    owner = f"{HOST}.{os.getpid()}.{uuid.uuid4()}"
    directory = None  # What the release cleans up: our candidate, then the published lock.
    try:
        _recover_dead_candidates(lock)
        parent, name = os.path.split(lock)
        directory = tempfile.mkdtemp(prefix=name + ".candidate-", dir=parent)
        os.chmod(directory, 0o700)
        os.close(os.open(os.path.join(directory, owner), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        attempts = _max_attempts(timeout * 1000)
        for attempt in itertools.count(1):
            try:
                _publish(directory, lock)
                break
            except _Busy:
                if attempt >= attempts:
                    raise PoolLockTimeout(f"Storage is busy with another live writer: {lock}") from None
            except OSError as error:
                if error.errno not in _RETRYABLE or attempt >= attempts:
                    raise
            time.sleep((_base_delay_ms(attempt) + random.randrange(10)) / 1000)
        directory = lock
        held.add(lock)
        try:
            yield
        finally:
            held.discard(lock)
    finally:
        if directory:
            _release(directory, owner)


@contextmanager
def pool_lock(path: str, timeout: float = 10.0) -> Iterator[None]:
    """Hold the pool's write lock: this process's mutex first, then the file lock.

    Mirrors upstream's withStorageLock around withFileTransactionLock (storage.js:60-63).
    Upstream's mutex waits without limit; here `timeout` bounds the whole wait. Not
    re-entrant: nesting raises RuntimeError instead of deadlocking.
    """
    global _mutex_holder
    me = threading.get_ident()
    if _mutex_holder == me:
        raise RuntimeError("pool_lock is not re-entrant: this thread already holds it")
    started = time.monotonic()
    if not _mutex.acquire(timeout=max(timeout, 0)):
        raise PoolLockTimeout(f"Storage is busy with another writer in this process: {path}")
    try:
        _mutex_holder = me
        with file_lock(path, max(timeout - (time.monotonic() - started), 0)):
            yield
    finally:
        _mutex_holder = None
        _mutex.release()
