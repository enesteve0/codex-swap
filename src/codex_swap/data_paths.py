"""Where Codex Swap keeps its own files (the data root), apart from the shared Codex pool.

Ported from the backup-root rules in Claude Swap's paths.py (realiti4/claude-swap, MIT):

- Linux (including WSL): ``$XDG_DATA_HOME/codex-swap``, default ``~/.local/share/codex-swap``.
  Per the XDG Base Directory Specification ``$XDG_DATA_HOME`` is ignored when unset, empty or not
  absolute; a leading ``~`` is expanded first, since values set in unit files or Dockerfiles get no
  shell expansion.
- macOS, Windows and anything else: ``~/.codex-swap``.

Every path is resolved when it is asked for, never at import, so a test that points HOME elsewhere
(and the CLI started from another environment) always gets the current answer. Nothing here creates
a directory; the writers do that on their first write. The shared account pool is codex-multi-auth's
and is resolved by ``codex_swap.pool.paths``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

DIRNAME = "codex-swap"
LEGACY_LAYOUT_DIRNAME = ".codex-swap"


def data_root() -> Path:
    """The data root for the current platform and environment."""
    if sys.platform.startswith("linux"):
        xdg = os.environ.get("XDG_DATA_HOME", "")
        if xdg:
            candidate = Path(os.path.expanduser(xdg))
            if candidate.is_absolute():
                return candidate / DIRNAME
        return Path.home() / ".local" / "share" / DIRNAME
    return Path.home() / LEGACY_LAYOUT_DIRNAME


def settings_path() -> Path:
    return data_root() / "settings.json"


def accounts_path() -> Path:
    """Per-account metadata (alias, threshold, priority), keyed by account identity (P2)."""
    return data_root() / "accounts.json"


def mappings_path() -> Path:
    """Directory to account defaults for ``run`` (P5)."""
    return data_root() / "mappings.json"


def menubar_settings_path() -> Path:
    """The menu bar's display preferences and its auto-switch toggle (menubar.MenuBarSettings)."""
    return data_root() / "menubar_settings.json"


def menubar_worker_path() -> Path:
    """The running menu bar's pid and build (launch_agent.write_worker_stamp)."""
    return data_root() / "menubar_worker.json"


def autoswitch_state_path() -> Path:
    return data_root() / "autoswitch_state.json"


def cache_dir() -> Path:
    return data_root() / "cache"


def usage_cache_path() -> Path:
    return cache_dir() / "usage.json"


def update_check_path() -> Path:
    return cache_dir() / "update_check.json"


def sessions_dir() -> Path:
    return data_root() / "sessions"


def log_path() -> Path:
    return data_root() / "codex-swap.log"
