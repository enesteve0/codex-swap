"""Atomic 0600 writes for Codex Swap's own files (settings, usage cache, session registry).

Ported from Claude Swap's fsutil.py and settings.atomic_write_json (realiti4/claude-swap, MIT).
A leaf module: no other codex_swap import. The shared pool has its own writer
(``codex_swap.pool.store``), which follows codex-multi-auth's journal protocol instead.
"""
from __future__ import annotations

import errno
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Windows error codes that usually mean "someone else has the file open right now":
# ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION and ERROR_LOCK_VIOLATION. Antivirus and the
# search indexer open freshly written files for a few milliseconds.
_TRANSIENT_WIN_ERRORS = frozenset({5, 32, 33})

# Filesystems without fsync answer one of these; the write goes ahead without that durability.
_FSYNC_UNSUPPORTED = frozenset(
    code for code in (getattr(errno, name, None) for name in ("EINVAL", "ENOTSUP", "EOPNOTSUPP", "ENOSYS"))
    if code is not None
)

# Resolve a symlink chain strictly (a loop raises) while allowing a missing final target
# (3.12.11 / 3.13.4 and later); older patch releases refuse a dangling link instead of guessing.
_RESOLVE_STRICT = getattr(os.path, "ALLOW_MISSING", True)

# mkstemp adds eight random characters and ".tmp" to the prefix; keep it within NAME_MAX.
_TEMP_PREFIX_CHARS = 40


_WINDOWS = sys.platform == "win32"


def _transient(error: OSError) -> bool:
    """A Windows failure that passes once another process lets go of the file. os.replace reports
    the Windows error code (``winerror``); open() reports only the C runtime's errno, EACCES for a
    sharing or lock violation and for a file another process's replace left delete-pending."""
    if not _WINDOWS:
        return False
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in _TRANSIENT_WIN_ERRORS
    return error.errno == errno.EACCES


def read_text_with_retry(path: os.PathLike[str] | str, *, attempts: int = 10, initial_delay: float = 0.002) -> str:
    """``Path.read_text``, retried past transient Windows sharing failures (never on POSIX)."""
    delay = initial_delay
    for attempt in range(attempts):
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError as error:
            if not _transient(error) or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.25)
    raise AssertionError("unreachable")  # pragma: no cover


def replace_with_retry(src: os.PathLike[str] | str, dst: os.PathLike[str] | str, *, attempts: int = 10,
                       initial_delay: float = 0.002) -> None:
    """``os.replace``, retried past transient Windows sharing failures. Other errors raise at once."""
    delay = initial_delay
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as error:
            if not _transient(error) or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.25)


def publish_target(path: os.PathLike[str] | str) -> Path:
    """Where a write to ``path`` lands: the path itself or, for a symlink, the end of its chain.

    A rename replaces a directory entry and never follows links, so renaming onto a symlinked
    file would detach the link and leave its target behind. Writing through it keeps the link.
    """
    target = Path(path)
    if not target.is_symlink():
        return target
    return Path(os.path.realpath(target, strict=_RESOLVE_STRICT))


def atomic_write_bytes(path: os.PathLike[str] | str, data: bytes, *, mode: int = 0o600,
                       follow_symlinks: bool = True) -> None:
    """Publish ``data`` at ``path`` (through a symlink) by temp file, fsync and rename.

    The temp is created 0600 beside the resolved target, so the rename stays on one filesystem.
    A reader sees the old file or the new one, never a partial one; a failure before the rename
    leaves the destination as it was and removes the temp. Parents are not created here.

    ``follow_symlinks`` False is for a destination the user typed, such as an export file under
    ``/tmp``: a link planted there by someone else must not redirect the write, so the rename
    replaces the link itself.
    """
    target = publish_target(path) if follow_symlinks else Path(path)
    descriptor, temp = tempfile.mkstemp(dir=str(target.parent), prefix=f"{target.name[:_TEMP_PREFIX_CHARS]}.",
                                        suffix=".tmp")
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written == 0:
                raise OSError(errno.EIO, "write made no progress", temp)
            view = view[written:]
        if sys.platform != "win32" and hasattr(os, "fchmod"):
            os.fchmod(descriptor, mode)
        try:
            os.fsync(descriptor)
        except OSError as error:
            if error.errno not in _FSYNC_UNSUPPORTED:
                raise
        os.close(descriptor)
        descriptor = -1
        replace_with_retry(temp, target)
    except BaseException:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def atomic_write_text(path: os.PathLike[str] | str, text: str, *, mode: int = 0o600,
                      follow_symlinks: bool = True) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode, follow_symlinks=follow_symlinks)


def make_private_dirs(directory: os.PathLike[str] | str) -> None:
    """Create ``directory`` and any missing parents, each new level 0700."""
    missing: list[Path] = []
    current = Path(directory)
    while not current.exists() and current.parent != current:
        missing.append(current)
        current = current.parent
    for level in reversed(missing):
        try:
            level.mkdir(mode=0o700)
        except FileExistsError:
            pass


def atomic_write_json(path: os.PathLike[str] | str, data: Any) -> None:
    """Write JSON atomically: the file 0600, the directory Codex Swap owns 0700 (POSIX).

    The 0700 hardening applies to the link's own directory, never to a symlink target's
    directory, which may belong to something else.
    """
    path = Path(path)
    make_private_dirs(path.parent)
    target = publish_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(path.parent, 0o700)
    atomic_write_text(target, json.dumps(data, indent=2))
