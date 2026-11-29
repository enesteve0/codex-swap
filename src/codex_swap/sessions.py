"""The registry of running ``codex-swap run`` sessions: one ``<data root>/sessions/<pid>.json`` each.

The launcher writes its entry before Codex starts and removes it however the launch ends.
A process that dies without cleaning up (SIGKILL, a crash, a power cut) is found by the liveness
check: ``live_sessions`` deletes entries whose process is gone. Later phases read it: ``list``
shows running sessions, the auto-switch engine skips accounts a session holds, and ``remove``
refuses an account in use.

Liveness is ``os.kill(pid, 0)`` on POSIX (EPERM still means the process exists) and psutil on
Windows, where ``os.kill`` terminates the process instead of probing it.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import data_paths
from .fsutil import atomic_write_json

_logger = logging.getLogger("codex-swap")


def pid_alive(pid: int, *, windows: bool | None = None) -> bool:
    """Whether a process with this id exists."""
    if pid <= 0:
        return False
    use_psutil = sys.platform == "win32" if windows is None else windows
    if use_psutil:
        import psutil  # A Windows dependency only.
        return bool(psutil.pid_exists(pid))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # It exists; it belongs to someone else.
    except OSError:
        return False
    return True


def session_path(pid: int, directory: Path | None = None) -> Path:
    return (directory or data_paths.sessions_dir()) / f"{pid}.json"


def register(cwd: str, account: str | None = None, *, pid: int | None = None,
             directory: Path | None = None) -> Path:
    """Write this process's entry (0600) and return its path."""
    pid = os.getpid() if pid is None else pid
    path = session_path(pid, directory)
    atomic_write_json(path, {"pid": pid, "startedAt": time.time(), "cwd": cwd, "account": account})
    return path


def unregister(path: Path) -> None:
    """Remove an entry; a missing one is fine."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _entry(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def live_sessions(*, directory: Path | None = None, alive: Callable[[int], bool] = pid_alive) -> list[dict[str, Any]]:
    """The running sessions, oldest first. Entries of dead processes, and files that are not a
    valid entry for the pid they are named after, are deleted."""
    directory = directory or data_paths.sessions_dir()
    try:
        paths = sorted(directory.glob("*.json"))
    except OSError:
        return []
    found = []
    for path in paths:
        entry = _entry(path)
        if entry is None:
            continue
        pid = entry.get("pid")
        valid = isinstance(pid, int) and not isinstance(pid, bool) and path.stem == str(pid)
        if valid and alive(pid):  # type: ignore[arg-type]
            found.append(entry)
            continue
        try:
            path.unlink()
        except OSError as error:
            _logger.debug("Could not remove a stale session entry (%s)", type(error).__name__)
    started = lambda entry: entry.get("startedAt") if isinstance(entry.get("startedAt"), (int, float)) else 0.0  # noqa: E731
    return sorted(found, key=started)
