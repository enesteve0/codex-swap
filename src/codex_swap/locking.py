"""A cross-process file lock for Codex Swap's own files (the usage cache).

Ported from Claude Swap's locking.py (realiti4/claude-swap, MIT): ``fcntl.flock`` on POSIX,
``msvcrt.locking`` on Windows, polled with a bounded wait. The shared pool does not use this;
it takes codex-multi-auth's ``<pool>.write-lock`` directory lock (``codex_swap.pool.lock``).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import IO

from .fsutil import make_private_dirs

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class LockError(Exception):
    """The lock stayed held past the wait."""


class FileLock:
    """Exclusive lock on ``lock_path`` (created if missing, never removed)."""

    def __init__(self, lock_path: Path, timeout: float = 10.0) -> None:
        self.lock_path = lock_path
        self.timeout = timeout
        self._file: IO[str] | None = None

    def acquire(self, timeout: float | None = None) -> bool:
        """Wait up to ``timeout`` seconds for the lock; False when it stays held."""
        timeout = self.timeout if timeout is None else timeout
        make_private_dirs(self.lock_path.parent)
        handle = open(self.lock_path, "w")  # noqa: SIM115 - held until release()
        start = time.monotonic()
        deadline = start + timeout
        while True:
            try:
                if sys.platform == "win32":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._file = handle
                return True
            except OSError:
                if time.monotonic() - start > timeout:
                    handle.close()
                    return False
                # Clamped to what is left, so the wait never runs past the deadline.
                time.sleep(max(0.0, min(0.1, deadline - time.monotonic())))

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            if sys.platform == "win32":
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> FileLock:
        if not self.acquire():
            raise LockError("Another Codex Swap process is holding the usage cache.")
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
