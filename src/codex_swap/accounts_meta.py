"""Per-account metadata (alias, switch-away threshold, priority) in ``<data root>/accounts.json``.

The validators and ``AccountPolicy`` are ported from Claude Swap's models.py and the read rules
from its switcher._policy_from_data (realiti4/claude-swap, MIT). Claude Swap keeps these fields on
its own account records; Codex Swap cannot, because codex-multi-auth strips unknown row keys from
the shared pool. So they live in Codex Swap's own file, keyed by ``model.key(model.ref(account))``,
the record identity and workspace the usage store also uses. A key survives token refreshes and
pool reorders, so nothing here is remapped on a ``swap`` or ``move``.

Reading is forgiving: a missing, corrupt or future-schema file reads as empty, and a hand-edited
value that is out of range or mistyped reads as its default (no alias, the global threshold,
priority 0). Writing is strict: values are validated before the file is touched, a corrupt or
future-schema file is refused rather than replaced, and every write is a read-modify-write under
``<data root>/.accounts.lock``, published atomically (0600) through ``fsutil``.

Keys are never pruned for accounts missing from the current pool: the pool's location can change
(``CODEX_MULTI_AUTH_DIR``) while the data root does not. A key is dropped only when Codex Swap
removes that account. Alias uniqueness is judged against the current pool's accounts only.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import data_paths
from .backend import BackendError
from .fsutil import atomic_write_json, publish_target, read_text_with_retry
from .locking import FileLock

SCHEMA_VERSION = 1
LOCK_NAME = ".accounts.lock"

_logger = logging.getLogger("codex-swap")
_warned: set[str] = set()

# Alias validation: letters/digits/-/_/., non-empty, not purely digits (so an alias can never
# collide with a slot number), and not leading with '-' (argparse would read it as an option,
# making the alias impossible to pass back into any command once set).
_ALIAS_RE = re.compile(r"^[a-z0-9_.-]+$")

# Per-account switch-away threshold bounds, in binding-window percent used. Mirrors
# settings.SETTING_SPECS["autoswitch.threshold"]; tests assert the two agree.
ACCOUNT_THRESHOLD_MIN = 50.0
ACCOUNT_THRESHOLD_MAX = 99.9
ACCOUNT_PRIORITY_MAX = 1000


class MetadataError(BackendError):
    """A metadata problem whose message is safe to show as is."""


def normalize_alias(name: str) -> str:
    """Lowercase and validate a proposed alias; raise ValueError if invalid."""
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("alias cannot be empty")
    if normalized.isdigit():
        raise ValueError(f"alias '{name}' cannot be purely numeric (reserved for slot numbers)")
    if normalized.startswith("-"):
        raise ValueError(f"alias '{name}' cannot start with '-' (would be read as a command flag)")
    if not _ALIAS_RE.match(normalized):
        raise ValueError(f"alias '{name}' may only contain letters, digits, '-', '_', and '.'")
    return normalized


def normalize_account_threshold(value: object) -> float:
    """Validate a per-account switch-away threshold; raise ValueError (naming the range) if invalid.

    Accepts int, float and numeric str (the CLI hands over argv strings); rejects bool, NaN and
    infinity by name rather than leaving them to the range test.
    """
    range_text = f"must be between {ACCOUNT_THRESHOLD_MIN:g} and {ACCOUNT_THRESHOLD_MAX:g}"
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"threshold {range_text}, got {value!r}")
    if isinstance(value, str):
        try:
            pct = float(value.strip())
        except ValueError:
            raise ValueError(f"threshold {range_text}, got {value!r}") from None
    else:
        pct = float(value)
    if math.isnan(pct) or math.isinf(pct):
        raise ValueError(f"threshold {range_text}, got {value!r}")
    if not ACCOUNT_THRESHOLD_MIN <= pct <= ACCOUNT_THRESHOLD_MAX:
        raise ValueError(f"threshold {range_text}, got {pct:g}")
    return pct


def normalize_account_priority(value: object) -> int:
    """Validate a priority tier. Higher numbers are preferred; zero is the default."""
    message = f"priority must be an integer between 0 and {ACCOUNT_PRIORITY_MAX}"
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdecimal():
            raise ValueError(message)
        # Avoid converting an arbitrarily long hand-edited integer.
        value = value.lstrip("0") or "0"
        if len(value) > len(str(ACCOUNT_PRIORITY_MAX)):
            raise ValueError(message)
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(message)
    if not 0 <= value <= ACCOUNT_PRIORITY_MAX:
        raise ValueError(message)
    return value


@dataclass(frozen=True)
class AccountPolicy:
    """Per-account auto-switch overrides. ``threshold`` None inherits ``autoswitch.threshold``;
    ``priority`` is read only by the opt-in ``priority-consume-first`` strategy."""

    threshold: float | None = None
    priority: int = 0


@dataclass(frozen=True)
class AccountMeta:
    alias: str = ""
    policy: AccountPolicy = AccountPolicy()


def org_tag_shown(mode: str, email: str, emails: Sequence[str]) -> bool:
    """Whether a per-account listing draws ``email``'s workspace tag under ``ui.orgTag``: ``on``
    always, ``off`` never, ``auto`` only when another saved account has the same email."""
    return mode == "on" or (mode == "auto" and list(emails).count(email) > 1)


def _meta_from_record(record: object) -> AccountMeta:
    """One stored record, degrading every unusable value to its default (never raises)."""
    if not isinstance(record, dict):
        return AccountMeta()
    alias = record.get("alias")
    try:
        alias = normalize_alias(alias) if isinstance(alias, str) else ""
    except ValueError:
        alias = ""
    raw = record.get("threshold")
    try:
        threshold = None if raw is None else normalize_account_threshold(raw)
    except ValueError:
        threshold = None
    try:
        priority = normalize_account_priority(record.get("priority", 0))
    except ValueError:
        priority = 0
    return AccountMeta(alias=alias, policy=AccountPolicy(threshold=threshold, priority=priority))


class AccountsMeta:
    """``accounts.json``: reads take no lock (writes are atomic replaces)."""

    def __init__(self, path: Path | None = None, lock_timeout: float = 10.0) -> None:
        self.path = path or data_paths.accounts_path()
        self.lock_timeout = lock_timeout

    def _records(self) -> dict[str, Any]:
        try:
            raw = json.loads(read_text_with_retry(self.path))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            # Once per process: the dashboard reads this file on every tick.
            if str(self.path) not in _warned:
                _warned.add(str(self.path))
                _logger.warning("Could not read accounts.json (%s); using no per-account settings",
                                type(error).__name__)
            return {}
        if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
            return {}
        records = raw.get("accounts")
        return records if isinstance(records, dict) else {}

    def load(self, keys: Iterable[str] | None = None) -> dict[str, AccountMeta]:
        """The metadata of each key asked for (default: every stored key); absent keys read empty."""
        records = self._records()
        wanted = records.keys() if keys is None else keys
        return {account_key: _meta_from_record(records.get(account_key)) for account_key in wanted}

    def _read_for_write(self) -> dict[str, Any]:
        """The write path's read: a corrupt or future file is an error, never {} (which would replace it)."""
        if not os.path.lexists(self.path):
            return {"schemaVersion": SCHEMA_VERSION, "accounts": {}}
        try:
            text = read_text_with_retry(self.path)
        except FileNotFoundError:  # A dangling symlink: the write lands where it points.
            return {"schemaVersion": SCHEMA_VERSION, "accounts": {}}
        except (OSError, UnicodeDecodeError) as error:
            raise MetadataError(f"could not read {self.path}: {type(error).__name__}") from error
        try:
            raw = json.loads(text)
        except ValueError as error:
            raise MetadataError(f"{self.path} is not valid JSON; fix or delete it before changing account "
                                "settings") from error
        if not isinstance(raw, dict) or not isinstance(raw.get("accounts", {}), dict):
            raise MetadataError(f"{self.path} is not an accounts file; fix or delete it before changing account "
                                "settings")
        version = raw.get("schemaVersion", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise MetadataError(f"{self.path} was written by another version of Codex Swap (schemaVersion "
                                f"{version}); it was left unchanged")
        raw["schemaVersion"] = SCHEMA_VERSION
        raw.setdefault("accounts", {})
        return raw

    def check_writable(self) -> None:
        """Raise MetadataError now when a write would be refused (a corrupt or other-version file),
        for a caller that must refuse before it changes anything else (``coswap import``)."""
        self._read_for_write()

    def update(self, mutate: Callable[[dict[str, dict[str, Any]]], bool]) -> bool:
        """Run ``mutate`` on the stored records under the lock and save when it returns True.

        Empty records are dropped, so clearing the last setting of an account leaves no key behind.
        """
        lock = FileLock(self.path.parent / LOCK_NAME, timeout=self.lock_timeout)
        if not lock.acquire():
            raise MetadataError("Another Codex Swap process is changing account settings. Try again.")
        try:
            raw = self._read_for_write()
            records = {k: dict(v) for k, v in raw["accounts"].items() if isinstance(v, dict)}
            if not mutate(records):
                return False
            raw["accounts"] = {k: v for k, v in records.items() if v}
            try:
                atomic_write_json(self.path, raw)
            except OSError as error:
                raise MetadataError(f"could not write {publish_target(self.path)}: "
                                    f"{error.strerror or type(error).__name__}") from error
            return True
        finally:
            lock.release()

    def set_field(self, account_key: str, field: str, value: object) -> bool:
        """Set one field (``None`` removes it). Returns whether the file changed."""

        def apply(records: dict[str, dict[str, Any]]) -> bool:
            record = records.setdefault(account_key, {})
            if value is None:
                return record.pop(field, None) is not None
            if record.get(field) == value:
                return False
            record[field] = value
            return True

        return self.update(apply)

    def drop(self, account_key: str) -> bool:
        """Forget an account's metadata (after Codex Swap removed it)."""
        if not os.path.lexists(self.path):
            return False  # Nothing to forget; taking the lock would create the data root.
        return self.update(lambda records: records.pop(account_key, None) is not None)
