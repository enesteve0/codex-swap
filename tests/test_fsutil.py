"""Reads of Codex Swap's own files survive Windows' transient sharing failures.

Every file in the data root is written by an atomic replace, and on Windows a read that meets the
replace fails for a moment (the old file is delete-pending, or the file is open without sharing).
fsutil.read_text_with_retry retries those, and only those, and only on Windows. Each reader below
must go through it: a load path would otherwise fall back to defaults (the engine's state file to
"no engine running"), and a write path would fail with "could not read".

The two shapes Windows raises differ: os.replace's OSError carries the Windows error code
(``winerror``, "[WinError 5]"), while open() reports only the C runtime's errno ("[Errno 13]",
EACCES, no ``winerror``). These run on every platform: ``fsutil._WINDOWS`` is set, and
Path.read_text fails for the file under test as a read meeting a replace does.
"""
from __future__ import annotations

import errno
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from codex_swap import autoswitch, fsutil, sessions, settings
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.mappings import MappingStore
from codex_swap.menubar import MenuBarSettings


def open_error() -> PermissionError:
    """What open() raises on Windows for a sharing violation or a delete-pending file."""
    return PermissionError(errno.EACCES, "Permission denied")


def windows_error(winerror: int) -> OSError:
    """What os.replace raises on Windows: the Windows error code beside the mapped errno."""
    error = OSError(errno.EACCES, "Access is denied")
    error.winerror = winerror  # type: ignore[attr-defined]  # What Windows sets; POSIX errors have none.
    return error


@pytest.fixture
def as_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fsutil, "_WINDOWS", True)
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


# read_text_with_retry and replace_with_retry


def test_transient_windows_failures_of_both_shapes_are_retried(tmp_path: Path, as_on_windows: None,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    left = fail_reads(monkeypatch, path, open_error(), windows_error(5), windows_error(32), windows_error(33))
    assert fsutil.read_text_with_retry(path) == "{}" and left == []


def test_other_failures_raise_at_once(tmp_path: Path, as_on_windows: None, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    for error in (windows_error(2), FileNotFoundError(errno.ENOENT, "No such file"), OSError(errno.EIO, "I/O")):
        left = fail_reads(monkeypatch, path, error, open_error())
        with pytest.raises(type(error)):
            fsutil.read_text_with_retry(path)
        assert len(left) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX rule")
def test_posix_never_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    left = fail_reads(monkeypatch, path, open_error(), windows_error(5))
    with pytest.raises(PermissionError):
        fsutil.read_text_with_retry(path)
    assert len(left) == 1


def test_a_failure_that_lasts_raises_after_the_last_attempt(tmp_path: Path, as_on_windows: None,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    left = fail_reads(monkeypatch, path, *[open_error() for _ in range(11)])
    with pytest.raises(PermissionError):
        fsutil.read_text_with_retry(path)
    assert len(left) == 1


def test_a_replace_is_retried_past_a_windows_sharing_failure(tmp_path: Path, as_on_windows: None,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = tmp_path / "new", tmp_path / "f.json"
    source.write_text("new", encoding="utf-8")
    real, failures = os.replace, [windows_error(32), windows_error(5)]

    def replace(src: Any, dst: Any) -> None:
        if failures:
            raise failures.pop(0)
        real(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", replace)
    fsutil.replace_with_retry(source, target)
    assert target.read_text(encoding="utf-8") == "new" and failures == []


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
    left = fail_reads(monkeypatch, path, open_error())
    assert read() == expected and left == []
