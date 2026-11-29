"""Where the shared pool lives (codex-multi-auth runtime-paths.js and storage/paths.js).

Resolution must match upstream exactly: a different answer shows an empty pool, or writes
a second pool that the user's router never reads.
"""
from __future__ import annotations

import ntpath
import os
import posixpath
import sys

from ._js import js_trim

ACCOUNTS_FILE = "openai-codex-accounts.json"
_ACCOUNT_FILES = (ACCOUNTS_FILE, "codex-accounts.json")
_SIGNALS = (*_ACCOUNT_FILES, "settings.json", "config.json", "dashboard-settings.json")
_WINDOWS = sys.platform == "win32"


def _join(*parts: str) -> str:
    """Node's path.join: join, then normalize."""
    if _WINDOWS:
        return ntpath.normpath(ntpath.join(*parts))
    joined = posixpath.normpath(posixpath.join(*parts))
    # Node collapses a leading "//" that POSIX normpath keeps.
    return "/" + joined.lstrip("/") if joined.startswith("//") else joined


def _first_non_empty(*values: str | None) -> str | None:
    for value in values:
        trimmed = js_trim(value or "")
        if trimmed:
            return trimmed
    return None


def user_home() -> str:
    fallback = os.path.expanduser("~")
    if _WINDOWS:
        drive, path = js_trim(os.environ.get("HOMEDRIVE", "")), js_trim(os.environ.get("HOMEPATH", ""))
        drive_home = ntpath.normpath(ntpath.join(drive + "\\", path)) if drive and path else None
        return _first_non_empty(os.environ.get("USERPROFILE"), os.environ.get("HOME"), drive_home, fallback) or fallback
    return _first_non_empty(os.environ.get("HOME"), fallback) or fallback


def codex_home() -> str:
    return js_trim(os.environ.get("CODEX_HOME", "")) or _join(user_home(), ".codex")


def _dedupe(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for candidate in paths:
        trimmed = js_trim(candidate)
        key = trimmed.lower() if _WINDOWS else trimmed
        if trimmed and key not in seen:
            seen.add(key)
            result.append(trimmed)
    return result


def _same_path(a: str, b: str) -> bool:
    def norm(value: str) -> str:
        trimmed = js_trim(value)
        if _WINDOWS:
            normalized = ntpath.normpath(trimmed)
            drive, root, _ = ntpath.splitroot(normalized)
            return (normalized if normalized == drive + root else normalized.rstrip("\\/")).lower()
        normalized = posixpath.normpath(trimmed) if trimmed else "."
        return "/" if normalized == "/" else normalized.rstrip("/")
    return norm(a) == norm(b)


def _has_signals(directory: str) -> bool:
    return any(os.path.exists(_join(directory, name)) for name in _SIGNALS) or os.path.exists(_join(directory, "projects"))


def _has_accounts(directory: str) -> bool:
    for name in _ACCOUNT_FILES:
        if os.path.exists(_join(directory, name)) or os.path.exists(_join(directory, name + ".wal")):
            return True
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return False
    for entry in entries:
        try:
            is_file = entry.is_file()
        except OSError:
            continue
        if not is_file:
            continue
        for name in _ACCOUNT_FILES:
            if entry.name.startswith(name + ".") and not entry.name.endswith(".tmp") and ".rotate." not in entry.name:
                return True
    return False


def multi_auth_dir() -> str:
    """The codex-multi-auth directory: env override, explicit CODEX_HOME, or the first that has accounts."""
    from_env = js_trim(os.environ.get("CODEX_MULTI_AUTH_DIR", ""))
    if from_env:
        return from_env
    home = user_home()
    codex_home_env = js_trim(os.environ.get("CODEX_HOME", ""))
    explicit_non_default = bool(codex_home_env) and not _same_path(codex_home_env, _join(home, ".codex"))
    primary = _join(codex_home(), "multi-auth")
    legacy = _join(home, ".codex")
    fallback_homes = _dedupe([codex_home(), _join(home, "DevTools", "config", "codex"), _join(home, ".codex")])
    fallbacks = _dedupe([*(_join(directory, "multi-auth") for directory in fallback_homes), legacy])
    if explicit_non_default:
        return primary
    for candidate in _dedupe([primary, *fallbacks]):
        if _has_accounts(candidate):
            return candidate
    if _has_signals(primary):
        return primary
    for candidate in fallbacks:
        if candidate != primary and _has_signals(candidate):
            return candidate
    return primary


def pool_path() -> str:
    return _join(multi_auth_dir(), ACCOUNTS_FILE)
