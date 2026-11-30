"""Reads of Codex Swap's own files survive Windows' transient sharing failures.

Every file in the data root is written by an atomic replace, and on Windows a read that meets the
replace fails for a moment (ERROR_ACCESS_DENIED while the old file is delete-pending, or a sharing
violation). fsutil.read_text_with_retry retries those, and only those, and only on Windows. Each
reader below must go through it: a load path would otherwise fall back to defaults (the engine's
state file to "no engine running"), and a write path would fail with "could not read".

These run on every platform: `fsutil._transient` is made to answer as on Windows, and
Path.read_text fails once for the file under test, as a read meeting a replace does.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from codex_swap import autoswitch, fsutil, sessions, settings
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.mappings import MappingStore
from codex_swap.menubar import MenuBarSettings


def windows_error(winerror: int) -> PermissionError:
    error = PermissionError(13, "Access is denied")
    error.winerror = winerror  # type: ignore[attr-defined]  # What Windows sets; POSIX errors have none.
    return error


@pytest.fixture
def as_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fsutil, "_transient", lambda error: getattr(error, "winerror", None) in fsutil._TRANSIENT_WIN_ERRORS)
    monkeypatch.setattr(fsutil.time, "sleep", lambda seconds: None)


def fail_reads(monkeypatch: pytest.MonkeyPatch, target: Path, *errors: OSError) -> list[OSError]:
    """Path.read_text raises ``errors`` in turn for ``target``, then reads it; returns what is left."""
    real = Path.read_text
    pending = list(errors)

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if pending and Path(self) == target:
            raise pending.pop(0)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return pending


# read_text_with_retry


def test_a_transient_windows_failure_is_retried(tmp_path: Path, as_on_windows: None,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    left = fail_reads(monkeypatch, path, windows_error(5), windows_error(32), windows_error(33))
    assert fsutil.read_text_with_retry(path) == "{}" and left == []


def test_only_windows_retries_and_only_its_transient_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    left = fail_reads(monkeypatch, path, windows_error(5))
    if sys.platform == "win32":
        assert fsutil.read_text_with_retry(path) == "{}"  # The real rule, on the platform it is for.
    else:
        with pytest.raises(PermissionError):
            fsutil.read_text_with_retry(path)  # Never retried outside Windows.
    assert left == []
    monkeypatch.setattr(fsutil, "_transient", lambda error: getattr(error, "winerror", None) in fsutil._TRANSIENT_WIN_ERRORS)
    left = fail_reads(monkeypatch, path, windows_error(2), windows_error(5))
    with pytest.raises(PermissionError):
        fsutil.read_text_with_retry(path)  # ERROR_FILE_NOT_FOUND is not transient.
    assert len(left) == 1


def test_a_failure_that_lasts_raises_after_the_last_attempt(tmp_path: Path, as_on_windows: None,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    left = fail_reads(monkeypatch, path, *[windows_error(32) for _ in range(11)])
    with pytest.raises(PermissionError):
        fsutil.read_text_with_retry(path)
    assert len(left) == 1


# Every reader of the data root's files


def _state(path: Path) -> Any:
    path.write_text(json.dumps({"schemaVersion": 1, "owner": {"account": "a"}}), encoding="utf-8")
    return lambda: autoswitch._read_state_file(path), {"schemaVersion": 1, "owner": {"account": "a"}}


def _session(path: Path) -> Any:
    path.write_text(json.dumps({"pid": 7, "cwd": "/w"}), encoding="utf-8")
    return lambda: sessions._entry(path), {"pid": 7, "cwd": "/w"}


def _menubar(path: Path) -> Any:
    path.write_text(json.dumps({"refresh_interval": 30}), encoding="utf-8")
    return lambda: MenuBarSettings.load(path).refresh_interval, 30


def _settings(path: Path) -> Any:
    path.write_text(json.dumps({"schemaVersion": 1, "ui": {"theme": "light"}}), encoding="utf-8")
    return lambda: settings._read_existing(path), {"schemaVersion": 1, "ui": {"theme": "light"}}


def _settings_write(path: Path) -> Any:
    path.write_text(json.dumps({"schemaVersion": 1, "ui": {"theme": "light"}}), encoding="utf-8")
    return lambda: settings._read_raw_for_write(path), {"schemaVersion": 1, "ui": {"theme": "light"}}


def _accounts(path: Path) -> Any:
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": {"k": {"alias": "dev"}}}), encoding="utf-8")
    return lambda: AccountsMeta(path).load(["k"])["k"].alias, "dev"


def _accounts_write(path: Path) -> Any:
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": {"k": {"alias": "dev"}}}), encoding="utf-8")
    return lambda: AccountsMeta(path)._read_for_write(), {"schemaVersion": 1, "accounts": {"k": {"alias": "dev"}}}


def _mappings(path: Path) -> Any:
    entry = {"account": '["r", "w"]', "email": "a@example.test", "updatedAt": "2026-11-30T00:00:00Z"}
    path.write_text(json.dumps({"schemaVersion": 1, "mappings": {"/w": entry}}), encoding="utf-8")
    return lambda: list(MappingStore(path).load()), ["/w"]


def _mappings_write(path: Path) -> Any:
    path.write_text(json.dumps({"schemaVersion": 1, "mappings": {}}), encoding="utf-8")
    return lambda: MappingStore(path)._read_for_write(), {"schemaVersion": 1, "mappings": {}}


READERS: dict[str, Callable[[Path], Any]] = {
    "autoswitch state": _state, "session entry": _session, "menu bar settings": _menubar, "settings": _settings,
    "settings (write)": _settings_write, "accounts": _accounts, "accounts (write)": _accounts_write,
    "mappings": _mappings, "mappings (write)": _mappings_write,
}


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS.keys())
def test_each_reader_waits_out_a_read_that_meets_a_replace(reader: Callable[[Path], Any], tmp_path: Path,
                                                           as_on_windows: None, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "file.json"
    read, expected = reader(path)
    assert read() == expected, "the fixture reads back"
    left = fail_reads(monkeypatch, path, windows_error(5))
    assert read() == expected and left == []
