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

The menu bar's service layer reaches outside any HOME: launchctl addresses the user's real login
session (`gui/<uid>`) and the wrapper app goes to the absolute `/Applications`. So the hook refuses
to start `launchctl`, `sfltool`, `osascript`, `open`, `defaults` and `killall`, refuses any exec, and
protects the real `~/Library/LaunchAgents`, `/Applications`, `~/Applications`, the menu bar's logs
and an `Info.plist` beside this interpreter. Every test runs with a fake launchd that refuses any
change (launch_agent.RUNNER), a temporary applications directory (app_bundle.APPLICATIONS_DIR) and a
menu bar command runner (menubar.RUNNER, for `osascript` and `open`) that fails the test when called.
Every refusal is recorded and fails the test, even when the code under test swallows the error.

The menu bar's GUI never starts in a test: an import statement for the real rumps or PyObjC
(`rumps`, `AppKit`, `Foundation`, `objc`, `PyObjCTools`; menubar.run imports them so) fails as if the
extra were not installed, so a test that wants the app injects a fake module into sys.modules
(tests/rumps_fake.py), which no import machinery reaches. (`importlib.import_module` raises no
audit event, so it is not covered; nothing imports these that way.)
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
    # The menu bar's service layer: launchd's per-user agents, the applications folders the wrapper
    # app may go to, its logs, and the Info.plist ensure_notification_identity writes beside an
    # interpreter (this one and the base one behind a venv).
    roots += [home / "Library" / "LaunchAgents", Path("/Applications"), home / "Applications",
              home / "Library" / "Logs" / "com.codexswap.menubar.log",
              home / "Library" / "Logs" / "com.codexswap.menubar.err",
              Path(sys.executable).parent / "Info.plist",
              Path(os.path.realpath(getattr(sys, "_base_executable", None) or sys.executable)).parent / "Info.plist"]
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
# The menu bar's GUI modules: never the real ones in a test (rumps_fake.py stands in).
GUI_MODULES = {"rumps", "AppKit", "Foundation", "objc", "PyObjCTools", "Cocoa"}
# Commands that act on the user's real login session whatever HOME says. No test starts them, not
# even a fake of the same name.
SERVICE_COMMANDS = {"launchctl", "sfltool", "osascript", "open", "defaults", "killall"}
_TEMP_ROOT = Path(os.path.realpath(tempfile.gettempdir()))

# What the hook refused in this test. A refusal raises PermissionError, an OSError that code under
# test may swallow (a best-effort read, the uninstall's bundle error), so the test fails on it anyway.
REFUSED: list[str] = []


def _refuse(message: str) -> None:
    REFUSED.append(message)
    raise PermissionError(message)


def _command_name(program: object) -> str | None:
    if isinstance(program, (bytes, os.PathLike)):
        program = os.fsdecode(program)
    if not isinstance(program, str):
        return None
    name = os.path.basename(program).lower()
    for ext in (".exe", ".cmd", ".bat"):
        name = name.removesuffix(ext)
    return name


def _refuse_service_command(program: object) -> None:
    name = _command_name(program)
    if name in SERVICE_COMMANDS:
        _refuse(f"test tried to run a system service command: {name}")


def _command_words(command_line: str) -> list[str]:
    """A command line's words, double quotes grouping (subprocess.list2cmdline's quoting)."""
    words: list[str] = []
    word: list[str] = []
    quoted = started = False
    for char in command_line:
        if char == '"':
            quoted, started = not quoted, True
        elif char in " \t" and not quoted:
            if started:
                words.append("".join(word))
            word, started = [], False
        else:
            word.append(char)
            started = True
    if started:
        words.append("".join(word))
    return words


def _refuse_real_package_manager(args: tuple) -> None:
    """A `uv` or `pipx` started by a test must resolve to a fake under the temporary directory."""
    executable, argv = args[0], args[1]
    if isinstance(argv, (str, bytes)):
        # Windows audits the whole command line as one string, not POSIX's list.
        argv = _command_words(os.fsdecode(argv))
    program = executable if executable is not None else (argv[0] if isinstance(argv, (list, tuple)) and argv else argv)
    _refuse_service_command(program)
    if isinstance(argv, (list, tuple)) and argv:
        _refuse_service_command(argv[0])
        # shell=True arrives as [shell, "-c", command] (Windows: cmd /c "command"): the command's
        # first word is what runs.
        if len(argv) > 2 and argv[1] in ("-c", "/c") and isinstance(argv[2], (str, bytes)):
            words = _command_words(os.fsdecode(argv[2]))
            _refuse_service_command(words[0] if words else None)
    name = _command_name(program)
    if isinstance(program, (bytes, os.PathLike)):
        program = os.fsdecode(program)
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
        _refuse(f"test tried to run a real package manager: {found}")


def _guard(event: str, args: tuple) -> None:
    if event == "import" and isinstance(args[0], str) and args[0].split(".")[0] in GUI_MODULES:
        # Fired only for a module not already in sys.modules, so a fake one never gets here.
        raise ModuleNotFoundError(f"No module named {args[0]!r} (tests never load the real GUI)", name=args[0])
    if event == "subprocess.Popen":
        _refuse_real_package_manager(args)
    elif event == "os.system":
        words = os.fsdecode(args[0]).split() if isinstance(args[0], (bytes, str)) else []
        _refuse_service_command(words[0] if words else None)
    elif event in ("os.posix_spawn", "os.spawn"):
        _refuse_service_command(args[0] if event == "os.posix_spawn" else args[1])
    elif event == "os.exec":
        # Replacing the test process (the menu bar's hop into its wrapper app does) is never right.
        _refuse(f"test tried to exec: {args[0]!r}")
    elif event == "open":
        target, mode = args[0], args[1]
        writing = isinstance(mode, str) and bool(_WRITE_MODES & set(mode))
        writing = writing or (isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        if writing and _is_protected(target):
            _refuse(f"test tried to write real account storage: {target}")
    elif event in _PATH_EVENTS:
        for index in _PATH_EVENTS[event]:
            if index < len(args) and _is_protected(args[index]):
                _refuse(f"test tried to modify real account storage: {args[index]}")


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


@pytest.fixture
def off_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the test as on a platform other than macOS. Only a macOS host needs faking (as Linux); a
    Linux or Windows host already is one, and faking Linux on Windows would send it down POSIX-only
    paths: `os.geteuid` does not exist there, and `os.kill(pid, 0)` is CTRL_C_EVENT, which interrupts
    the whole console, pytest included."""
    if sys.platform == "darwin":
        monkeypatch.setattr(sys, "platform", "linux")


@pytest.fixture(autouse=True)
def no_refused_operations() -> object:
    """Fail a test on anything the audit hook refused, even when the code swallowed the error."""
    REFUSED.clear()
    yield
    refused, REFUSED[:] = list(REFUSED), []
    assert not refused, f"the audit hook refused: {refused}"


class NoCommands:
    """menubar.RUNNER in every test: `osascript` (Add account) and `open` (Open full log) act on the
    real desktop, so any call fails the test; tests of those items pass a recording runner."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: object, timeout: float | None = None) -> object:
        self.calls.append(list(argv))  # type: ignore[call-overload]
        raise AssertionError(f"a test reached the menu bar's command runner without a fake: {argv}")


@pytest.fixture(autouse=True)
def no_real_menubar_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    """A fake launchd that refuses any change, a temporary applications directory, and a menu bar
    command runner that refuses everything, in every test. Tests of the service layer install a
    FakeLaunchd of their own; tests of Add account and Open full log pass a recording runner."""
    from codex_swap import app_bundle, launch_agent, menubar
    from launchd_fakes import FakeLaunchd
    fake = FakeLaunchd(allow_changes=False)
    applications = tmp_path / "Applications"
    applications.mkdir()
    commands = NoCommands()
    monkeypatch.setattr(launch_agent, "RUNNER", fake)
    monkeypatch.setattr(app_bundle, "APPLICATIONS_DIR", applications)
    monkeypatch.setattr(menubar, "RUNNER", commands)
    yield fake
    assert not fake.violations, f"launchd changes without a fake launchd: {fake.violations}"
    assert not commands.calls, f"menu bar commands without a fake runner: {commands.calls}"


@pytest.fixture(autouse=True)
def fresh_printer() -> object:
    """printer caches its color decision for the process: a test that fakes a terminal must not leave
    colors on for the next test in the same worker."""
    from codex_swap import printer
    printer.reset()
    yield
    printer.reset()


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
