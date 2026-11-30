"""Test safety: never touch real account storage, settings or caches.

An audit hook refuses any write, rename, removal or directory change under the real Codex
home, codex-multi-auth directory, Codex Swap data root (every platform's layout) or the old
config directory, resolved before any test can change the environment. Every test also runs
with HOME, CODEX_HOME, CODEX_MULTI_AUTH_DIR, XDG_CONFIG_HOME and XDG_DATA_HOME pointed at a
fresh temporary home, and leaves no log handler behind. A usage request to anything but a loopback
fake fails the test: `list`, `status` and the switch strategies fetch through the usage store now,
and a fixture token with real-looking claims must never reach chatgpt.com. So does a token refresh
sent anywhere but a loopback fake: a live auto-switch engine refreshes expired candidates, and a
fixture refresh token must never reach auth.openai.com. `coswap upgrade` runs the package manager, so
the hook also refuses to start a `uv` or `pipx` that is not a fake under the temporary directory,
the installed tool (uv's tool directory and its commands) is protected like the account storage,
and every test points uv's and pipx's tool directories at its temporary home.
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
import urllib.parse
from pathlib import Path

import pytest


def _protected_roots() -> list[Path]:
    home = Path(os.path.expanduser("~"))
    # The data root on every platform's layout (data_paths.py), and the old preferences directory.
    roots = [home / ".codex", home / ".config" / "codex-swap", home / ".codex-swap",
             home / ".local" / "share" / "codex-swap"]
    for variable in ("CODEX_HOME", "CODEX_MULTI_AUTH_DIR"):
        if os.environ.get(variable):
            roots.append(Path(os.environ[variable]))
    if os.environ.get("XDG_CONFIG_HOME"):
        roots.append(Path(os.environ["XDG_CONFIG_HOME"]) / "codex-swap")
    if os.environ.get("APPDATA"):
        roots.append(Path(os.environ["APPDATA"]) / "codex-swap")
    if os.environ.get("XDG_DATA_HOME"):
        roots.append(Path(os.path.expanduser(os.environ["XDG_DATA_HOME"])) / "codex-swap")
    # The installed tool that `coswap upgrade` would rebuild, and its commands.
    roots += [home / ".local" / "share" / "uv" / "tools" / "codex-swap-tui", home / ".local" / "bin" / "coswap",
              home / ".local" / "bin" / "codex-swap"]
    if os.environ.get("UV_TOOL_DIR"):
        roots.append(Path(os.environ["UV_TOOL_DIR"]) / "codex-swap-tui")
    if os.environ.get("PIPX_HOME"):
        roots.append(Path(os.environ["PIPX_HOME"]) / "venvs" / "codex-swap-tui")
    return [Path(os.path.realpath(root)) for root in roots]


PROTECTED = _protected_roots()
REAL_HOME = Path(os.path.realpath(os.path.expanduser("~")))
_WRITE_MODES = set("wax+")
_PATH_EVENTS = {"os.rename": (0, 1), "os.replace": (0, 1), "os.remove": (0,), "os.unlink": (0,),
                "os.rmdir": (0,), "os.mkdir": (0,), "os.chmod": (0,), "shutil.rmtree": (0,),
                "shutil.move": (0, 1), "shutil.copyfile": (1,), "os.truncate": (0,), "os.link": (0, 1),
                "os.symlink": (1,)}


def _is_protected(target: object) -> bool:
    if isinstance(target, int) or target is None:
        return False
    try:
        path = Path(os.path.realpath(os.fsdecode(target)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return any(path == root or root in path.parents for root in PROTECTED)


_PACKAGE_MANAGERS = {"uv", "pipx"}
_TEMP_ROOT = Path(os.path.realpath(tempfile.gettempdir()))


def _refuse_real_package_manager(args: tuple) -> None:
    """A `uv` or `pipx` started by a test must resolve to a fake under the temporary directory."""
    executable, argv = args[0], args[1]
    program = executable if executable is not None else (argv[0] if isinstance(argv, (list, tuple)) and argv else argv)
    if isinstance(program, (bytes, os.PathLike)):
        program = os.fsdecode(program)
    if not isinstance(program, str):
        return
    name = os.path.basename(program).lower()
    for ext in (".exe", ".cmd", ".bat"):
        name = name.removesuffix(ext)
    if name not in _PACKAGE_MANAGERS:
        return
    env = args[3] if len(args) > 3 else None
    search = None
    if env is not None:
        search = env.get("PATH", env.get(b"PATH")) if hasattr(env, "get") else None
        search = os.fsdecode(search) if search is not None else os.defpath
    found = shutil.which(program, path=search)
    if found is None:
        return  # Nothing would start: the command fails with FileNotFoundError.
    if _TEMP_ROOT not in Path(os.path.realpath(found)).parents:
        raise PermissionError(f"test tried to run a real package manager: {found}")


def _guard(event: str, args: tuple) -> None:
    if event == "subprocess.Popen":
        _refuse_real_package_manager(args)
    elif event == "open":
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
        "APPDATA": home / "AppData", "XDG_DATA_HOME": home / ".local" / "share",
        # Where uv and pipx keep tools, should anything here ever reach one.
        "UV_TOOL_DIR": home / "uv-tools", "UV_TOOL_BIN_DIR": home / "uv-bin", "PIPX_HOME": home / "pipx-home",
        "PIPX_BIN_DIR": home / "pipx-bin",
    }.items():
        monkeypatch.setenv(variable, str(value))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    # A test run started from inside a `coswap run` session must not inherit its run-session guard.
    monkeypatch.delenv("CODEX_SWAP_SESSION", raising=False)
    return home


@pytest.fixture(autouse=True)
def no_leftover_log_handlers() -> object:
    """main() attaches a file handler to the "codex-swap" logger; close it so no test keeps
    another test's temporary log file open."""
    yield
    logger = logging.getLogger("codex-swap")
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)


@pytest.fixture(autouse=True)
def no_real_usage_requests(monkeypatch: pytest.MonkeyPatch) -> object:
    """Refuse (and fail the test on) a usage request whose base is not a loopback fake."""
    from codex_swap import usage
    real = usage.fetch_usage
    refused: list[str] = []

    def guarded(account: dict, *, base: str = usage.CHATGPT_BASE, **options: object) -> object:
        host = urllib.parse.urlsplit(base).hostname or ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            refused.append(host)
            raise AssertionError(f"test tried a real usage request to {host}")
        return real(account, base=base, **options)

    monkeypatch.setattr(usage, "fetch_usage", guarded)
    yield
    assert not refused, f"unstubbed usage request(s) to {sorted(set(refused))}"


@pytest.fixture(autouse=True)
def no_real_token_requests(monkeypatch: pytest.MonkeyPatch) -> object:
    """Refuse (and fail the test on) a token refresh sent anywhere but a loopback fake."""
    from codex_swap.auth import refresh
    real = refresh._post_refresh
    refused: list[str] = []

    def guarded(refresh_token: str, auth_base: str, timeout: float) -> object:
        host = urllib.parse.urlsplit(auth_base).hostname or ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            refused.append(host)
            raise AssertionError(f"test tried a real token refresh at {host}")
        return real(refresh_token, auth_base, timeout)

    monkeypatch.setattr(refresh, "_post_refresh", guarded)
    yield
    assert not refused, f"unstubbed token refresh(es) at {sorted(set(refused))}"
