"""Codex Swap's only own file: the theme preference (same path as the TypeScript app)."""
from __future__ import annotations

import json
import os
import sys
import uuid

from .backend import THEMES, Theme


def preferences_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or (sys.platform == "win32" and os.environ.get("APPDATA")) \
        or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "codex-swap", "preferences.json")


def load_theme() -> Theme:
    try:
        with open(preferences_path(), encoding="utf-8") as handle:
            theme = json.load(handle).get("theme")
    except (OSError, ValueError, AttributeError):
        return "System"
    return theme if theme in THEMES else "System"


def save_theme(theme: Theme) -> None:
    if theme not in THEMES:
        raise ValueError(f"unknown theme {theme!r}")
    path = preferences_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    temp = os.path.join(os.path.dirname(path), f".preferences-{uuid.uuid4()}.tmp")
    try:
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"theme": theme}) + "\n")
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
