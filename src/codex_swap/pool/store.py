"""Read and write the shared pool the way codex-multi-auth's storage transaction does.

A write takes the shared lock, re-reads the pool inside it, applies the change, then
writes a journal (WAL), a temp file, and renames it into place (storage.js:2037-2196,
storage/account-save.js). Reads honor the reset marker, fall back to the journal only when
the pool file is missing, and overlay rotated credentials that the router could not save.
"""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import secrets
import shutil
import time
from typing import Any, Callable

from . import paths
from ._js import is_number, js_trim
from .lock import pool_lock
from .schema import normalize, serialize

Pool = dict[str, Any]

BACKUP_DEPTH = 3
BACKUP_MIN_INTERVAL_MS = 30_000


class PoolUnreadable(Exception):
    """The pool exists but cannot be read; nothing was saved (upstream EACCOUNTSUNREADABLE)."""


def wal_path(path: str) -> str:
    return path + ".wal"


def reset_marker_path(path: str) -> str:
    return path + ".reset-intent"


def pending_auth_path(path: str) -> str:
    return path + ".pending-auth.json"


def backup_path(path: str, index: int = 0) -> str:
    return path + ".bak" + (f".{index}" if index > 0 else "")


def empty_pool() -> Pool:
    return {"version": 3, "accounts": [], "activeIndex": 0, "activeIndexByFamily": {}}


def _now_ms() -> int:
    return int(time.time() * 1000)


def parse_json(text: str) -> Any:
    """json.loads with JSON.parse's strictness: NaN and Infinity literals are invalid."""
    def reject(literal: str) -> Any:
        raise ValueError(f"invalid JSON literal {literal}")
    return json.loads(text, parse_constant=reject)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _temp_path(path: str) -> str:
    return f"{path}.{os.getpid()}.{_now_ms()}.{secrets.token_hex(4)}.tmp"


def retry_transient(operation: Callable[[], Any], attempts: int = 5, base_ms: int = 10) -> Any:
    """Retry transient Windows sharing errors (EPERM/EBUSY), as upstream does around renames."""
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except OSError as error:
            transient = isinstance(error, PermissionError) or error.errno in (errno.EPERM, errno.EBUSY)
            if not transient or attempt == attempts:
                raise
            time.sleep(base_ms * 2 ** (attempt - 1) / 1000)


def write_private(path: str, content: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _copy_private(source: str, target: str) -> None:
    """Copy ``source`` into a new file ``target`` that only its owner can read (0600, like the pool).

    A backup holds every saved login's refresh token. Upstream's fs.copyFile keeps the pool's mode;
    shutil.copyfile would create the copy with the umask's (0644 under the common 022). O_BINARY keeps
    Windows from translating line endings in the copy."""
    with open(source, "rb") as reader:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(descriptor, "wb") as writer:
            shutil.copyfileobj(reader, writer)


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _read_journal(path: str) -> Pool | None:
    """The pool recorded in the WAL, if its checksum matches (storage.js:1746-1798)."""
    if os.path.exists(reset_marker_path(path)):
        return None
    try:
        with open(wal_path(path), encoding="utf-8") as handle:
            entry = parse_json(handle.read())
        if os.path.exists(reset_marker_path(path)):
            return None
        content = entry["content"]
        if not isinstance(content, str) or _sha256(content) != entry.get("checksum"):
            return None
        return normalize(parse_json(content))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _valid_pending_entry(entry: object) -> bool:
    """storage/pending-auth.js entrySchema. Any invalid entry makes upstream ignore the whole journal."""
    if not isinstance(entry, dict):
        return False
    prior, record_id = entry.get("prior"), entry.get("recordId", "absent")
    return (isinstance(prior, str) and len(prior) == 64 and all(c in "0123456789abcdef" for c in prior)
            and all(isinstance(entry.get(k), str) and entry[k] for k in ("refreshToken", "accessToken"))
            and all(is_number(entry.get(k)) for k in ("expiresAt", "at"))
            # Optional means absent: null is invalid. The value is trimmed and must stay non-empty.
            and (record_id == "absent" or (isinstance(record_id, str) and js_trim(record_id) != "")))


def apply_pending_auth(path: str, pool: Pool | None) -> Pool | None:
    """Overlay credentials the router rotated but could not save (storage/pending-auth.js)."""
    if not pool:
        return pool
    try:
        with open(pending_auth_path(path), encoding="utf-8") as handle:
            data = parse_json(handle.read())
        entries = data["entries"]
        version_ok = is_number(data.get("version")) and data["version"] == 1  # z.literal(1); true is not 1
        if not version_ok or not isinstance(entries, list) or not all(map(_valid_pending_entry, entries)):
            return pool
    except FileNotFoundError:
        return pool
    except (OSError, ValueError, KeyError, TypeError):
        return pool  # Upstream logs and keeps the stored credentials.
    for account in pool["accounts"]:
        token = account.get("refreshToken")
        entry = next((e for e in entries if token and e["prior"] == _sha256(token)), None)
        if not entry:
            continue
        if account.get("recordId") is None and "recordId" in entry:
            account["recordId"] = js_trim(entry["recordId"])
        account.update(refreshToken=entry["refreshToken"], accessToken=entry["accessToken"], expiresAt=entry["expiresAt"])
        account.pop("authInvalidatedAt", None)
        account.pop("authInvalidationErrorCode", None)
        if account.get("cooldownReason") == "auth-failure":
            account.pop("coolingDownUntil", None)
            account.pop("cooldownReason", None)
    return pool


def _load_primary(path: str) -> Pool:
    """The in-lock read: fail closed on anything but a missing file (storage.js:2162-2189)."""
    if os.path.exists(reset_marker_path(path)):
        return empty_pool()
    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return apply_pending_auth(path, _read_journal(path)) or empty_pool()
    except OSError as error:
        raise PoolUnreadable(f"Account storage could not be read ({error.errno}); nothing was saved.") from error
    try:
        pool = normalize(parse_json(raw))
    except ValueError as error:
        raise PoolUnreadable("Account storage could not be read; nothing was saved.") from error
    if pool is None:
        raise PoolUnreadable("Account storage could not be read; nothing was saved.")
    return apply_pending_auth(path, pool) or pool


def read_pool(path: str | None = None) -> Pool | None:
    """A read-only snapshot for display. None when no pool exists yet."""
    path = path or paths.pool_path()
    if not os.path.exists(path) and not os.path.exists(wal_path(path)):
        return None
    return _load_primary(path)


def _credential_signature(accounts: list[Any]) -> tuple[int, frozenset[str]]:
    tokens = {a["refreshToken"] for a in accounts if isinstance(a, dict) and isinstance(a.get("refreshToken"), str) and a["refreshToken"]}
    return len(accounts), frozenset(tokens)


def _backup_min_interval_ms() -> int:
    raw = os.environ.get("CODEX_AUTH_STORAGE_BACKUP_MIN_INTERVAL_MS", "").strip()
    try:
        return max(0, int(raw)) if raw else BACKUP_MIN_INTERVAL_MS
    except ValueError:
        return BACKUP_MIN_INTERVAL_MS


def _rotate_backups(path: str, next_accounts: list[Any]) -> None:
    """Keep .bak, .bak.1, .bak.2 like upstream, skipping rotation inside the throttle window
    when the credentials on disk are unchanged (storage.js:217-394). Best effort. Every copy is
    staged owner-only, then renamed into place."""
    try:
        age_ms = _now_ms() - os.stat(backup_path(path)).st_mtime * 1000
    except OSError:
        age_ms = None
    if age_ms is not None and max(0, age_ms) < _backup_min_interval_ms():
        try:
            with open(path, encoding="utf-8") as handle:
                on_disk = json.load(handle).get("accounts", [])
            if _credential_signature(on_disk) == _credential_signature(next_accounts):
                return
        except (OSError, ValueError, AttributeError):
            pass
    nonce = f"{os.getpid()}.{_now_ms()}.{secrets.token_hex(4)}"
    staged: list[tuple[str, str]] = []
    try:
        for index in range(BACKUP_DEPTH - 1, 0, -1):
            previous = backup_path(path, index - 1)
            if os.path.exists(previous):
                target = backup_path(path, index)
                stage = f"{target}.rotate.{nonce}.slot-{index}.tmp"
                _copy_private(previous, stage)
                staged.append((stage, target))
        latest = backup_path(path)
        stage = f"{latest}.rotate.{nonce}.latest.tmp"
        _copy_private(path, stage)
        staged.append((stage, latest))
        for stage, target in staged:
            retry_transient(lambda: os.replace(stage, target))
    finally:
        for stage, _ in staged:
            _unlink_quietly(stage)


def _save(path: str, pool: Pool) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    content = serialize(pool)
    if os.path.exists(path):
        try:
            _rotate_backups(path, pool.get("accounts", []))
        except OSError:
            pass  # Upstream logs a warning and still saves.
    journal = {"version": 1, "createdAt": _now_ms(), "path": path, "checksum": _sha256(content), "content": content}
    retry_transient(lambda: write_private(wal_path(path), json.dumps(journal, ensure_ascii=False, separators=(",", ":"))))
    temp = _temp_path(path)
    try:
        retry_transient(lambda: write_private(temp, content))
        if os.path.getsize(temp) == 0:
            raise OSError(errno.EIO, "File written but size is 0", temp)
        retry_transient(lambda: os.replace(temp, path))
    except BaseException:
        _unlink_quietly(temp)
        raise
    _unlink_quietly(reset_marker_path(path))
    _unlink_quietly(wal_path(path))


def transaction(change: Callable[[Pool], Pool | None], path: str | None = None, timeout: float = 10.0) -> Pool:
    """Apply `change` to the pool under the shared lock and save its result.

    `change` receives a private copy of the current pool and returns the pool to save, or
    None to save nothing. Never do network work inside `change`: the router waits on this lock.
    """
    path = path or paths.pool_path()
    with pool_lock(path, timeout=timeout):
        current = _load_primary(path)
        revised = change(copy.deepcopy(current))
        if revised is None:
            return current
        _save(path, revised)
        return revised
