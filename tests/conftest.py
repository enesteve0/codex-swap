"""Test safety: never touch real account storage or preferences.

An audit hook refuses any write, rename, removal or directory change under the real Codex
home, codex-multi-auth directory, or Codex Swap config directory, resolved before any test
can change the environment. Every test also runs with HOME, CODEX_HOME and
CODEX_MULTI_AUTH_DIR pointed at a fresh temporary home.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


def _protected_roots() -> list[Path]:
    home = Path(os.path.expanduser("~"))
    roots = [home / ".codex", home / ".config" / "codex-swap"]
    for variable in ("CODEX_HOME", "CODEX_MULTI_AUTH_DIR"):
        if os.environ.get(variable):
            roots.append(Path(os.environ[variable]))
    if os.environ.get("XDG_CONFIG_HOME"):
        roots.append(Path(os.environ["XDG_CONFIG_HOME"]) / "codex-swap")
    if os.environ.get("APPDATA"):
        roots.append(Path(os.environ["APPDATA"]) / "codex-swap")
    return [Path(os.path.realpath(root)) for root in roots]


PROTECTED = _protected_roots()
_WRITE_MODES = set("wax+")
_PATH_EVENTS = {"os.rename": (0, 1), "os.replace": (0, 1), "os.remove": (0,), "os.unlink": (0,),
                "os.rmdir": (0,), "os.mkdir": (0,), "os.chmod": (0,), "shutil.rmtree": (0,),
                "shutil.move": (0, 1), "shutil.copyfile": (1,), "os.truncate": (0,)}


def _is_protected(target: object) -> bool:
    if isinstance(target, int) or target is None:
        return False
    try:
        path = Path(os.path.realpath(os.fsdecode(target)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return any(path == root or root in path.parents for root in PROTECTED)


def _guard(event: str, args: tuple) -> None:
    if event == "open":
        target, mode = args[0], args[1]
        writing = isinstance(mode, str) and bool(_WRITE_MODES & set(mode))
        writing = writing or (isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        if writing and _is_protected(target):
            raise PermissionError(f"test tried to write real account storage: {target}")
    elif event in _PATH_EVENTS:
        for index in _PATH_EVENTS[event]:
            if index < len(args) and _is_protected(args[index]):
                raise PermissionError(f"test tried to modify real account storage: {args[index]}")


sys.addaudithook(_guard)


@pytest.fixture(autouse=True)
def temp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".codex" / "multi-auth").mkdir(parents=True)
    for variable, value in {
        "HOME": home, "USERPROFILE": home, "CODEX_HOME": home / ".codex",
        "CODEX_MULTI_AUTH_DIR": home / ".codex" / "multi-auth", "XDG_CONFIG_HOME": home / ".config",
        "APPDATA": home / "AppData",
    }.items():
        monkeypatch.setenv(variable, str(value))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    return home
