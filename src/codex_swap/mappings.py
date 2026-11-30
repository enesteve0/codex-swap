"""Directory to account mappings for ``coswap run`` with no account: ``<data root>/mappings.json``.

Ported from Claude Swap's mappings.py (realiti4/claude-swap, MIT). A mapping keys a normalized
absolute directory to an account identity (``model.identity``, the key ``accounts.json`` uses), never
to a slot, because ``swap``, ``move``, ``add --slot`` and removals renumber slots. Claude Swap stores
(email, organizationUuid); here the identity plays that part, and the email is kept beside it for
display only ("Mapped account <email> no longer exists", "(account removed)").

``coswap run`` with no account resolves the current directory to its nearest mapped ancestor.
Like ``accounts.json``, reads are forgiving (a missing, corrupt or other-version file reads as no
mappings) and writes are strict: a read-modify-write under ``<data root>/.mappings.lock``, published
atomically (0600) through ``fsutil``, that refuses to replace a corrupt or other-version file.
This module never imports the switcher; callers resolve an identity to its current slot.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import data_paths
from .backend import BackendError
from .fsutil import atomic_write_json, publish_target, read_text_with_retry
from .locking import FileLock

SCHEMA_VERSION = 1
LOCK_NAME = ".mappings.lock"


def normalize_path(p: str | os.PathLike[str]) -> str:
    """A stable, comparable mapping key: ``~`` expanded, absolute, symlinks resolved, and
    ``os.path.normcase`` applied (case-folded on Windows, unchanged on POSIX)."""
    return os.path.normcase(str(Path(p).expanduser().resolve()))


def _timestamp() -> str:
    """Claude Swap's get_timestamp: the current UTC time in ISO format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MappingStore:
    """Reads and writes ``mappings.json``; reads take no lock (writes are atomic replaces)."""

    def __init__(self, path: Path | None = None, lock_timeout: float = 10.0) -> None:
        self.path = path or data_paths.mappings_path()
        self.lock_timeout = lock_timeout

    def load(self) -> dict[str, dict[str, Any]]:
        """The normalized-path to entry map; empty when the file is missing, corrupt or another version."""
        try:
            raw = json.loads(read_text_with_retry(self.path))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
            return {}
        mappings = raw.get("mappings")
        if not isinstance(mappings, dict):
            return {}
        return {key: entry for key, entry in mappings.items()
                if isinstance(entry, dict) and isinstance(entry.get("account"), str)}

    def all(self) -> dict[str, dict[str, Any]]:
        """Public alias for the full mapping table."""
        return self.load()

    def get(self, path: str | os.PathLike[str]) -> dict[str, Any] | None:
        """Exact-match lookup for a normalized path (no ancestor walk)."""
        return self.load().get(normalize_path(path))

    def set(self, path: str | os.PathLike[str], account_key: str, email: str) -> None:
        """Map ``path`` to an account (its identity, with its email for display) and save."""
        key = normalize_path(path)

        def apply(mappings: dict[str, Any]) -> bool:
            mappings[key] = {"account": account_key, "email": email, "added": _timestamp()}
            return True

        self._update(apply)

    def remove(self, path: str | os.PathLike[str]) -> bool:
        """Delete the mapping for ``path``; return whether one was removed."""
        key = normalize_path(path)
        if key not in self.load():
            return False
        return self._update(lambda mappings: mappings.pop(key, None) is not None)

    def prune_account(self, account_key: str) -> int:
        """Drop every mapping that points at ``account_key``. Returns how many were removed."""
        if not any(entry["account"] == account_key for entry in self.load().values()):
            return 0  # Nothing to prune; taking the lock would create the data root.
        removed: list[str] = []

        def apply(mappings: dict[str, Any]) -> bool:
            doomed = [key for key, entry in mappings.items()
                      if isinstance(entry, dict) and entry.get("account") == account_key]
            for key in doomed:
                del mappings[key]
            removed.extend(doomed)
            return bool(doomed)

        self._update(apply)
        return len(removed)

    def resolve(self, cwd: str | os.PathLike[str]) -> tuple[str, dict[str, Any]] | None:
        """The (key, entry) of the longest mapped ancestor of ``cwd``, itself included.

        Every candidate lies on the one chain from the root to ``cwd``, so the longest key is the
        deepest match and nested folders inherit the closest mapping."""
        target = Path(normalize_path(cwd))
        best: tuple[str, dict[str, Any]] | None = None
        for key, entry in self.load().items():
            candidate = Path(key)
            if (candidate == target or candidate in target.parents) and (best is None or len(key) > len(best[0])):
                best = (key, entry)
        return best

    # Writing

    def _read_for_write(self) -> dict[str, Any]:
        """The write path's read: a corrupt or other-version file is an error, never {} (which would
        replace it)."""
        if not os.path.lexists(self.path):
            return {"schemaVersion": SCHEMA_VERSION, "mappings": {}}
        try:
            text = read_text_with_retry(self.path)
        except FileNotFoundError:  # A dangling symlink: the write lands where it points.
            return {"schemaVersion": SCHEMA_VERSION, "mappings": {}}
        except (OSError, UnicodeDecodeError) as error:
            raise BackendError(f"could not read {self.path}: {type(error).__name__}") from error
        try:
            raw = json.loads(text)
        except ValueError as error:
            raise BackendError(f"{self.path} is not valid JSON; fix or delete it before changing mappings") from error
        if not isinstance(raw, dict) or not isinstance(raw.get("mappings", {}), dict):
            raise BackendError(f"{self.path} is not a mappings file; fix or delete it before changing mappings")
        version = raw.get("schemaVersion", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise BackendError(f"{self.path} was written by another version of Codex Swap (schemaVersion "
                               f"{version}); it was left unchanged")
        raw["schemaVersion"] = SCHEMA_VERSION
        raw.setdefault("mappings", {})
        return raw

    def _update(self, mutate: Callable[[dict[str, Any]], bool]) -> bool:
        """Run ``mutate`` on the stored mappings under the lock and save when it returns True."""
        lock = FileLock(self.path.parent / LOCK_NAME, timeout=self.lock_timeout)
        if not lock.acquire():
            raise BackendError("Another Codex Swap process is changing directory mappings. Try again.")
        try:
            raw = self._read_for_write()
            if not mutate(raw["mappings"]):
                return False
            try:
                atomic_write_json(self.path, raw)
            except OSError as error:
                raise BackendError(f"could not write {publish_target(self.path)}: "
                                   f"{error.strerror or type(error).__name__}") from error
            return True
        finally:
            lock.release()
