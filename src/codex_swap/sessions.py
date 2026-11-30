"""The registry of running ``codex-swap run`` sessions: one ``<data root>/sessions/<pid>.json`` each.

The launcher writes its entry before Codex starts and removes it however the launch ends.
A process that dies without cleaning up (SIGKILL, a crash, a power cut) is found by the liveness
check: ``live_sessions`` deletes entries whose process is gone. An entry's ``account`` is the
session account's identity (``model.identity``), or None for a run that follows the shared pool.
``list`` shows running sessions, the auto-switch engine skips an account a session holds, and
``remove`` refuses one (``live_pids_for``).

The run-session guard is ported from Claude Swap's ``_refuse_session_shell`` (realiti4/claude-swap,
MIT): a run with a session account puts ``CODEX_SWAP_SESSION=<launcher pid>`` in Codex's
environment, so commands started from Codex's shell can tell they are inside that session.

Liveness is ``os.kill(pid, 0)`` on POSIX (EPERM still means the process exists) and psutil on
Windows, where ``os.kill`` terminates the process instead of probing it.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import data_paths
from .backend import BackendError
from .fsutil import atomic_write_json, read_text_with_retry

_logger = logging.getLogger("codex-swap")

# Set in Codex's environment by a run with a session account: the launcher's pid.
SESSION_ENV = "CODEX_SWAP_SESSION"
SESSION_SHELL = ("This shell is inside a coswap run session (CODEX_SWAP_SESSION points at it). Changing accounts "
                 "here would change the shared pool, not this session's account — unset CODEX_SWAP_SESSION or run "
                 "from a normal shell.")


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
        data = json.loads(read_text_with_retry(path))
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


def live_pids_for(account_key: str, sessions: list[dict[str, Any]] | None = None) -> list[int]:
    """The pids of the live sessions whose ``account`` is ``account_key`` (``model.identity``): the one
    comparison the auto-switch engine's skip and ``remove``'s refusal share. ``sessions`` defaults to
    ``live_sessions()``."""
    entries = live_sessions() if sessions is None else sessions
    return [entry["pid"] for entry in entries if entry.get("account") == account_key]


def live_entry(pid: int, *, directory: Path | None = None,
               alive: Callable[[int], bool] = pid_alive) -> dict[str, Any] | None:
    """One session's entry, only while it is valid for that pid and the process is alive."""
    entry = _entry(session_path(pid, directory))
    if not entry or entry.get("pid") != pid or isinstance(entry.get("pid"), bool) or not alive(pid):
        return None
    return entry


def session_shell(environ: Mapping[str, str] | None = None, *, directory: Path | None = None,
                  alive: Callable[[int], bool] = pid_alive) -> dict[str, Any] | None:
    """The session this process is inside, if any: ``CODEX_SWAP_SESSION`` names a launcher whose entry
    is live and names an account. A stale exported value (the session has ended, or its pid is not a
    session) never counts, and neither does a run that follows the shared pool."""
    raw = (os.environ if environ is None else environ).get(SESSION_ENV, "").strip()
    if not (raw.isascii() and raw.isdigit()):
        return None
    entry = live_entry(int(raw), directory=directory, alive=alive)
    account = entry.get("account") if entry else None
    return entry if isinstance(account, str) and account else None


def refuse_session_shell() -> None:
    """Claude Swap's ``_refuse_session_shell``: refuse an account change from inside a ``coswap run``
    session that has its own account. Best effort: Codex's ``shell_environment_policy`` can keep the
    variable from the commands Codex runs."""
    if session_shell() is not None:
        raise BackendError(SESSION_SHELL)
