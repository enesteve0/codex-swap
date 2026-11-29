"""The data root follows Claude Swap's layout rules, and test runs never reach the real one."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import conftest
from codex_swap import data_paths


@pytest.mark.parametrize("platform", ["darwin", "win32", "freebsd14"])
def test_macos_windows_and_other_platforms_use_a_dot_directory_in_home(temp_home: Path, platform: str,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert data_paths.data_root() == Path.home() / ".codex-swap"


def test_linux_follows_xdg_data_home(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(temp_home / "data"))
    assert data_paths.data_root() == temp_home / "data" / "codex-swap"
    monkeypatch.setenv("XDG_DATA_HOME", "~/xdg")  # No shell expansion in unit files: ~ is expanded here.
    assert data_paths.data_root() == Path(os.path.expanduser("~/xdg")) / "codex-swap"
    for ignored in ("", "relative/data"):  # Unset, empty or relative values are ignored (XDG spec).
        monkeypatch.setenv("XDG_DATA_HOME", ignored)
        assert data_paths.data_root() == Path.home() / ".local" / "share" / "codex-swap"
    monkeypatch.delenv("XDG_DATA_HOME")
    assert data_paths.data_root() == Path.home() / ".local" / "share" / "codex-swap"


def test_files_live_under_the_root_and_follow_the_environment(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    root = temp_home / ".codex-swap"
    assert {
        "settings": data_paths.settings_path(), "accounts": data_paths.accounts_path(),
        "mappings": data_paths.mappings_path(), "menubar": data_paths.menubar_settings_path(),
        "autoswitch": data_paths.autoswitch_state_path(), "usage": data_paths.usage_cache_path(),
        "update": data_paths.update_check_path(), "sessions": data_paths.sessions_dir(), "log": data_paths.log_path(),
    } == {
        "settings": root / "settings.json", "accounts": root / "accounts.json", "mappings": root / "mappings.json",
        "menubar": root / "menubar_settings.json", "autoswitch": root / "autoswitch_state.json",
        "usage": root / "cache" / "usage.json", "update": root / "cache" / "update_check.json",
        "sessions": root / "sessions", "log": root / "codex-swap.log",
    }
    other = temp_home / "elsewhere"
    monkeypatch.setenv("HOME", str(other))
    monkeypatch.setenv("USERPROFILE", str(other))
    assert data_paths.settings_path() == other / ".codex-swap" / "settings.json"  # Resolved per call.


def test_the_real_data_root_is_protected_on_every_layout() -> None:
    real_home = conftest.REAL_HOME  # Resolved before temp_home pointed HOME at a temporary directory.
    for root in (real_home / ".codex-swap", real_home / ".local" / "share" / "codex-swap"):
        assert conftest._is_protected(root / "settings.json")
    assert not conftest._is_protected(real_home / ".codex-swap-other" / "settings.json")
