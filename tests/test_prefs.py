"""The theme preference is Codex Swap's only own file."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from codex_swap import prefs


def test_defaults_to_system_and_round_trips(temp_home: Path) -> None:
    assert prefs.load_theme() == "System"
    prefs.save_theme("Dark")
    path = Path(prefs.preferences_path())
    assert path == temp_home / ".config" / "codex-swap" / "preferences.json"
    assert json.loads(path.read_text()) == {"theme": "Dark"}
    assert prefs.load_theme() == "Dark"
    assert [p.name for p in path.parent.iterdir()] == ["preferences.json"]
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_invalid_files_and_values_fall_back(temp_home: Path) -> None:
    path = Path(prefs.preferences_path())
    path.parent.mkdir(parents=True)
    for content in ["{bad", '{"theme": "Neon"}', "[]"]:
        path.write_text(content)
        assert prefs.load_theme() == "System"
    with pytest.raises(ValueError):
        prefs.save_theme("Neon")  # type: ignore[arg-type]
