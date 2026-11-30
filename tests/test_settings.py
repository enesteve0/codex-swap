"""settings.json: strict writes, forgiving reads, unknown keys, and the one-time theme migration."""
from __future__ import annotations

import json
import logging
import os
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from codex_swap import data_paths, settings
from codex_swap.backend import BackendError
from codex_swap.local import LocalBackend
from codex_swap.settings import AutoSwitchSettings, ConfigError, UiSettings, UpdateSettings


def path() -> Path:
    return data_paths.settings_path()


def write(raw: object) -> None:
    path().parent.mkdir(parents=True, exist_ok=True)
    path().write_text(raw if isinstance(raw, str) else json.dumps(raw))


def saved() -> dict:
    return json.loads(path().read_text())


def preferences(theme: object) -> Path:
    legacy = settings.legacy_preferences_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({"theme": theme}))
    return legacy


# Defaults, strict writes and the file format


def test_defaults_without_a_file_and_nothing_is_created(temp_home: Path) -> None:
    assert settings.load_settings() == AutoSwitchSettings(90.0, None, 60.0, 300.0, 10.0, "best", 3)
    assert settings.load_ui_settings() == UiSettings("auto", "auto")
    assert settings.load_update_settings() == UpdateSettings(True)
    assert settings.unrecognized_keys() == []
    assert not data_paths.data_root().exists()


def test_set_writes_only_that_key_with_private_modes(temp_home: Path) -> None:
    assert settings.set_setting("autoswitch.threshold", "85") == 85.0
    assert saved() == {"schemaVersion": 1, "autoswitch": {"threshold": 85.0}}
    assert settings.load_settings().threshold == 85.0
    assert settings.load_settings().cooldown_seconds == 300.0  # Defaults are never frozen into the file.
    settings.set_setting("ui.theme", "light")
    settings.set_setting("updates.check", "no")
    assert saved() == {"schemaVersion": 1, "autoswitch": {"threshold": 85.0}, "ui": {"theme": "light"},
                       "updates": {"check": False}}
    assert [p.name for p in path().parent.iterdir()] == ["settings.json"]  # No temp file left behind.
    if os.name != "nt":
        assert path().stat().st_mode & 0o777 == 0o600
        assert path().parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(("key", "value", "message"), [
    ("autoswitch.threshold", "49.9", "autoswitch.threshold must be between 50 and 99.9"),
    ("autoswitch.threshold", "100", "autoswitch.threshold must be between 50 and 99.9"),
    ("autoswitch.threshold", "nan", "autoswitch.threshold must be between 50 and 99.9"),
    ("autoswitch.weeklyThreshold", "lots", "autoswitch.weeklyThreshold expects a number, got 'lots'; use "
                                           "'codex-swap config unset autoswitch.weeklyThreshold' to clear it"),
    ("autoswitch.intervalSeconds", "14", "autoswitch.intervalSeconds must be between 15 and 3600"),
    ("autoswitch.cooldownSeconds", "86401", "autoswitch.cooldownSeconds must be between 0 and 86400"),
    ("autoswitch.hysteresisPct", "51", "autoswitch.hysteresisPct must be between 0 and 50"),
    ("autoswitch.unhealthyTicks", "2.5", "autoswitch.unhealthyTicks expects an integer, got '2.5'"),
    ("autoswitch.unhealthyTicks", "0", "autoswitch.unhealthyTicks must be between 1 and 100"),
    ("autoswitch.strategy", "fastest", "autoswitch.strategy must be one of: best, weekly-first, consume-first, "
                                       "priority-consume-first"),
    ("ui.theme", "system", "ui.theme must be one of: dark, light, auto"),
    ("ui.orgTag", "always", "ui.orgTag must be one of: auto, on, off"),
    ("updates.check", "maybe", "updates.check expects true or false (or 1/0, yes/no), got 'maybe'"),
])
def test_set_is_strict_and_writes_nothing_on_a_bad_value(temp_home: Path, key: str, value: str, message: str) -> None:
    with pytest.raises(ConfigError) as error:
        settings.set_setting(key, value)
    assert str(error.value) == message
    assert not path().exists()


def test_unknown_keys_raise_with_the_valid_list() -> None:
    with pytest.raises(ConfigError) as error:
        settings.set_setting("autoswitch.treshold", "80")
    assert str(error.value).startswith("unknown setting 'autoswitch.treshold'\nValid keys: autoswitch.threshold, ")
    assert isinstance(error.value, BackendError)  # Shown to the user as is by the CLI.


@pytest.mark.parametrize(("word", "value"), [("true", True), ("1", True), ("YES", True), (" yes ", True),
                                             ("false", False), ("0", False), ("No", False)])
def test_booleans_accept_true_1_yes_and_false_0_no(temp_home: Path, word: str, value: bool) -> None:
    assert settings.set_setting("updates.check", word) is value
    assert settings.load_update_settings().check is value


def test_every_key_and_default_matches_the_plan() -> None:
    expected = {
        "autoswitch.threshold": (90.0, 50.0, 99.9), "autoswitch.weeklyThreshold": (None, 50.0, 99.9),
        "autoswitch.intervalSeconds": (60.0, 15.0, 3600.0), "autoswitch.cooldownSeconds": (300.0, 0.0, 86400.0),
        "autoswitch.hysteresisPct": (10.0, 0.0, 50.0), "autoswitch.strategy": ("best", None, None),
        "autoswitch.unhealthyTicks": (3, 1, 100), "ui.theme": ("auto", None, None), "ui.orgTag": ("auto", None, None),
        "updates.check": (True, None, None),
    }
    assert {key: (spec.default, spec.lo, spec.hi) for key, spec in settings.SETTING_SPECS.items()} == expected


# Forgiving reads


def test_out_of_range_and_mistyped_values_are_clamped_or_defaulted_on_load(temp_home: Path, caplog) -> None:
    write('{"autoswitch": {"threshold": 120, "weeklyThreshold": 10, "intervalSeconds": "fast", '
          '"cooldownSeconds": NaN, "hysteresisPct": -4, "strategy": "random", "unhealthyTicks": 7.9}, '
          '"ui": {"theme": "neon", "orgTag": "on"}, "updates": {"check": "false"}}')
    with caplog.at_level(logging.WARNING, logger="codex-swap"):
        assert settings.load_settings() == AutoSwitchSettings(99.9, 50.0, 60.0, 300.0, 0.0, "best", 7)
        assert settings.load_ui_settings() == UiSettings("auto", "on")
        assert settings.load_update_settings() == UpdateSettings(True)
    assert "unsupported autoswitch.strategy 'random'" in caplog.text
    assert "unsupported ui.theme 'neon'" in caplog.text


@pytest.mark.parametrize("content", ["{broken", "[]", '"text"'])
def test_a_corrupt_file_reads_as_defaults_but_is_never_replaced(temp_home: Path, content: str) -> None:
    write(content)
    assert settings.load_settings() == AutoSwitchSettings()
    with pytest.raises(ConfigError, match="fix or delete it before changing settings"):
        settings.set_setting("ui.theme", "dark")
    with pytest.raises(ConfigError, match="fix or delete it before changing settings"):
        settings.unset_setting("ui.theme")
    assert path().read_text() == content


def test_unknown_keys_survive_writes_and_are_reported_with_suggestions(temp_home: Path) -> None:
    write({"schemaVersion": 1, "autoswitch": {"treshold": 80, "interval": 30, "maxThreshold": 1},
           "autoswitch.threshold": 70, "upates": {}, "future": {"x": 1}})
    settings.set_setting("ui.theme", "dark")
    assert saved()["future"] == {"x": 1} and saved()["autoswitch"]["treshold"] == 80
    found = settings.unrecognized_keys()
    assert [(item.dotted, item.suggestion) for item in found] == [
        ("autoswitch.treshold", "autoswitch.threshold"), ("autoswitch.interval", "autoswitch.intervalSeconds"),
        ("autoswitch.maxThreshold", None), ("autoswitch.threshold", "autoswitch.threshold"), ("upates", "updates"),
        ("future", None)]
    assert [item.describe() for item in found[:4]] == [
        "'autoswitch.treshold' is not a key this version reads, so it has no effect; did you mean autoswitch.threshold?",
        "'autoswitch.interval' is not a key this version reads, so it has no effect; did you mean "
        "autoswitch.intervalSeconds?",
        "'autoswitch.maxThreshold' is not a key this version reads, so it has no effect",
        "'autoswitch.threshold' is not a key this version reads, so it has no effect; it belongs inside "
        "'autoswitch' as 'threshold'"]
    assert settings.load_settings().threshold == 90.0  # A misspelled key changes nothing.


def test_unrecognized_keys_are_logged_once_on_request(temp_home: Path, caplog) -> None:
    write({"ui": {"themes": "dark"}})
    with caplog.at_level(logging.WARNING, logger="codex-swap"):
        settings.load_ui_settings()
        assert "themes" not in caplog.text  # The loaders run on every command, so they never log it.
        settings.log_unrecognized_keys()
    assert "settings.json: 'ui.themes' is not a key this version reads, so it has no effect; did you mean ui.theme?" \
        in caplog.text


def test_unset_removes_the_key_and_an_empty_section(temp_home: Path) -> None:
    assert settings.unset_setting("ui.theme") is False and not path().exists()
    settings.set_setting("ui.theme", "light")
    settings.set_setting("autoswitch.weeklyThreshold", "95")
    assert settings.unset_setting("ui.theme") is True
    assert saved() == {"schemaVersion": 1, "autoswitch": {"weeklyThreshold": 95.0}}
    assert settings.unset_setting("ui.theme") is False


def test_effective_settings_mark_what_the_file_sets(temp_home: Path) -> None:
    write({"autoswitch": {"threshold": 90}})
    rows = {spec.dotted: (value, is_set) for spec, value, is_set in settings.effective_settings()}
    assert rows["autoswitch.threshold"] == (90.0, True)  # An explicit default still counts as set.
    assert rows["autoswitch.weeklyThreshold"] == (None, False)
    assert settings.get_setting("ui.orgTag") == "auto"
    assert [settings.format_setting_value(v) for v in (None, True, 90.0, 92.5, "best")] == \
        ["(none)", "true", "90", "92.5", "best"]


def test_command_line_overrides_are_clamped() -> None:
    merged = settings.merged_with_cli(AutoSwitchSettings(), Namespace(threshold=120.0, interval=None, cooldown=5.0))
    assert (merged.threshold, merged.interval_seconds, merged.cooldown_seconds) == (99.9, 60.0, 5.0)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_writes_go_through_a_symlinked_settings_file(temp_home: Path) -> None:
    target = temp_home / "dotfiles" / "codex-swap-settings.json"
    target.parent.mkdir()
    target.write_text('{"ui": {"theme": "dark"}}')
    path().parent.mkdir(parents=True)
    path().symlink_to(target)
    settings.set_setting("ui.orgTag", "off")
    assert path().is_symlink()
    assert json.loads(target.read_text()) == {"ui": {"theme": "dark", "orgTag": "off"}, "schemaVersion": 1}


# The old preferences file


@pytest.mark.parametrize(("old", "new"), [("System", "auto"), ("Dark", "dark"), ("Light", "light")])
def test_the_old_theme_moves_into_settings_once_and_the_old_file_stays(temp_home: Path, old: str, new: str) -> None:
    legacy = preferences(old)
    assert legacy == temp_home / ".config" / "codex-swap" / "preferences.json"
    before = legacy.read_bytes()
    assert settings.load_ui_settings().theme == new
    assert saved() == {"schemaVersion": 1, "ui": {"theme": new}}
    assert legacy.read_bytes() == before
    if os.name != "nt":
        assert path().stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path().parent.iterdir()] == ["settings.json"]


def test_the_migration_never_runs_again_once_settings_exist(temp_home: Path) -> None:
    preferences("Dark")
    assert settings.load_ui_settings().theme == "dark"
    assert settings.unset_setting("ui.theme") is True
    assert settings.load_ui_settings().theme == "auto"  # Unset stays unset: the old file is not read again.
    preferences("Light")
    assert settings.load_ui_settings().theme == "auto"


def test_an_existing_settings_file_without_a_theme_is_not_migrated(temp_home: Path) -> None:
    write({"autoswitch": {"threshold": 80}})
    preferences("Light")
    assert settings.load_ui_settings().theme == "auto"
    assert saved() == {"autoswitch": {"threshold": 80}}


def test_a_first_write_of_another_key_carries_the_old_theme(temp_home: Path) -> None:
    preferences("Light")
    settings.set_setting("ui.orgTag", "on")
    assert saved() == {"schemaVersion": 1, "ui": {"theme": "light", "orgTag": "on"}}


@pytest.mark.parametrize("content", ['{"theme": "Neon"}', "{bad", "[]", '{"theme": 3}'])
def test_an_unusable_old_file_migrates_nothing(temp_home: Path, content: str) -> None:
    legacy = settings.legacy_preferences_path()
    legacy.parent.mkdir(parents=True)
    legacy.write_text(content)
    assert settings.load_ui_settings().theme == "auto"
    assert not path().exists()


def test_windows_reads_the_old_file_under_appdata(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert settings.legacy_preferences_path() == temp_home / "AppData" / "codex-swap" / "preferences.json"
    monkeypatch.delenv("APPDATA")
    assert settings.legacy_preferences_path() == temp_home / ".config" / "codex-swap" / "preferences.json"


def test_a_settings_write_racing_the_migration_is_kept(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = preferences("Dark")

    def raced() -> Path:  # Another process saves settings.json between the check and the migration.
        write({"ui": {"orgTag": "off"}})
        return legacy

    monkeypatch.setattr(settings, "legacy_preferences_path", raced)
    assert settings.load_ui_settings() == UiSettings("auto", "off")
    assert saved() == {"ui": {"orgTag": "off"}}


def test_a_failed_migration_write_keeps_the_theme_for_this_run(temp_home: Path, caplog) -> None:
    preferences("Light")
    root = data_paths.data_root()
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("not a directory")  # Nothing can be written under the data root.
    with caplog.at_level(logging.WARNING, logger="codex-swap"):
        assert settings.load_ui_settings().theme == "light"
    assert "Could not save the migrated theme" in caplog.text
    assert root.read_text() == "not a directory"


# The dashboard's theme names


def test_the_backend_reads_and_saves_claude_swaps_theme_names(temp_home: Path) -> None:
    backend = LocalBackend()
    assert backend.theme() == "auto"
    backend.set_theme("dark")
    assert saved() == {"schemaVersion": 1, "ui": {"theme": "dark"}}
    assert backend.theme() == "dark"
    backend.set_theme("auto")
    assert saved()["ui"]["theme"] == "auto" and backend.theme() == "auto"
    for old in ("Neon", "System", "Dark"):
        with pytest.raises(ValueError):
            backend.set_theme(old)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["system", "System", "SYSTEM"])
def test_a_saved_system_theme_reads_as_auto_without_a_warning(temp_home: Path, caplog: pytest.LogCaptureFixture,
                                                              value: str) -> None:
    write({"schemaVersion": 1, "ui": {"theme": value, "orgTag": "on"}})
    with caplog.at_level(logging.WARNING, logger="codex-swap"):
        assert settings.load_ui_settings() == settings.UiSettings(theme="auto", org_tag="on")
        assert LocalBackend().theme() == "auto"
    assert "unsupported" not in caplog.text
