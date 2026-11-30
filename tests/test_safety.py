"""The audit hook must block writes to real account storage before any test can touch it."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import GUI_MODULES, PROTECTED, REAL_HOME, REFUSED, SERVICE_COMMANDS, _guard, _refuse_real_package_manager


def test_writes_under_real_codex_home_are_refused() -> None:
    probe = PROTECTED[0] / "codex-swap-audit-probe"
    try:
        with pytest.raises(PermissionError, match="real account storage"):
            open(probe, "x").close()
        with pytest.raises(PermissionError, match="real account storage"):
            os.rename(os.devnull, probe)
    finally:
        if probe.exists():  # Only reachable if the hook failed; clean up the stray probe.
            probe.unlink()
    REFUSED.clear()  # The refusals this test provoked on purpose.


def test_the_installed_tool_is_protected() -> None:
    tool = next(root for root in PROTECTED if root.name == "codex-swap-tui")
    probe = tool / "codex-swap-audit-probe"
    try:
        with pytest.raises(PermissionError, match="real account storage"):
            open(probe, "x").close()
    finally:
        if probe.exists():  # Only reachable if the hook failed.
            probe.unlink()
    REFUSED.clear()


def test_a_real_package_manager_is_never_started() -> None:
    """`coswap upgrade` runs uv or pipx: a test may start only a fake under the temporary directory."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    with pytest.raises(PermissionError, match="real package manager"):
        subprocess.run(["uv", "--version"], capture_output=True, check=False)
    with pytest.raises(PermissionError, match="real package manager"):
        subprocess.run([shutil.which("uv"), "--version"], capture_output=True, check=False, env={"PATH": ""})
    assert len(REFUSED) == 2
    REFUSED.clear()


def test_a_windows_command_line_is_read_too() -> None:
    """Windows audits Popen's command line as one string (list2cmdline's quoting), not as a list."""
    real = shutil.which("uv")
    if real is None:
        pytest.skip("uv is not on PATH")
    for command_line in ("uv --version", f'"{real}" --version', subprocess.list2cmdline([real, "--version"])):
        with pytest.raises(PermissionError, match="real package manager"):
            _refuse_real_package_manager((None, command_line, None, None))
    with pytest.raises(PermissionError, match="system service command: launchctl$"):
        _refuse_real_package_manager(("C:\\Windows\\system32\\cmd.exe",
                                      'C:\\Windows\\system32\\cmd.exe /c "launchctl print"', None, None))
    assert len(REFUSED) == 4
    REFUSED.clear()


# The menu bar's service layer reaches the user's real login session (launchctl's gui/<uid>) and the
# absolute /Applications whatever HOME says. These proofs call the hook directly for the real places,
# and start only fakes, so a broken hook would run a harmless fake (leaving a marker), never the
# real command or a real write.


def _fake(path: Path, marker: Path) -> Path:
    path.write_text(f'#!/bin/sh\necho "$0" >> "{marker}"\n')
    path.chmod(0o755)
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="the fakes are #! scripts")
def test_service_commands_are_never_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refused by name, even as a fake: launchctl, sfltool, osascript, open, defaults, killall."""
    bindir, marker = tmp_path / "bin", tmp_path / "ran"
    bindir.mkdir()
    names = sorted(SERVICE_COMMANDS)
    assert names == ["defaults", "killall", "launchctl", "open", "osascript", "sfltool"]
    for name in names:
        _fake(bindir / name, marker)
    monkeypatch.setenv("PATH", str(bindir))
    for name in names:
        message = f"system service command: {name}$"
        with pytest.raises(PermissionError, match=message):
            subprocess.run([name, "print"], check=False)
        with pytest.raises(PermissionError, match=message):
            subprocess.run([str(bindir / name)], check=False, env={"PATH": ""})
        with pytest.raises(PermissionError, match=message):
            subprocess.run(f"{name} print", shell=True, check=False)
        with pytest.raises(PermissionError, match=message):
            os.system(f"  {name} print")
    assert not marker.exists()
    assert len(REFUSED) == 4 * len(names)
    REFUSED.clear()


def test_spawning_or_exec_is_refused_by_name_and_exec_always() -> None:
    for event, args in (("os.posix_spawn", ("/bin/launchctl", ["launchctl"], {})),
                        ("os.spawn", (os.P_WAIT, "/usr/bin/sfltool", ["sfltool"], {}))):
        with pytest.raises(PermissionError, match="system service command"):
            _guard(event, args)
    _guard("os.posix_spawn", ("/bin/echo", ["echo"], {}))
    with pytest.raises(PermissionError, match="test tried to exec"):
        _guard("os.exec", ("/bin/echo", ["echo"], None))
    assert len(REFUSED) == 3
    REFUSED.clear()


_BASE_PYTHON = Path(os.path.realpath(getattr(sys, "_base_executable", None) or sys.executable))


@pytest.mark.parametrize("target", [
    REAL_HOME / "Library" / "LaunchAgents" / "com.codexswap.menubar.plist",
    REAL_HOME / "Library" / "LaunchAgents" / "com.cswap.menubar.plist",
    Path("/Applications/codex-swap Menubar.app/Contents/Info.plist"),
    Path("/Applications/codex-swap Menubar.app"),
    REAL_HOME / "Applications" / "codex-swap Menubar.app",
    REAL_HOME / "Library" / "Logs" / "com.codexswap.menubar.log",
    REAL_HOME / "Library" / "Logs" / "com.codexswap.menubar.err",
    Path(sys.executable).parent / "Info.plist",
    _BASE_PYTHON.parent / "Info.plist",
], ids=["launch-agent", "claude-swaps-launch-agent", "bundle-info-plist", "bundle", "home-applications", "log",
        "err-log", "venv-info-plist", "base-python-info-plist"])
def test_the_menu_bars_real_places_are_protected(target: Path) -> None:
    for event, args in (("open", (str(target), "w", 0)), ("open", (str(target), None, os.O_WRONLY | os.O_CREAT)),
                        ("os.replace", (os.devnull, str(target))), ("os.rename", (str(target), os.devnull)),
                        ("os.symlink", ("/elsewhere", str(target))), ("shutil.rmtree", (str(target),)),
                        ("os.mkdir", (str(target), 0o777, -1)), ("os.unlink", (str(target), -1)),
                        ("os.chmod", (str(target), 0o644, -1))):
        with pytest.raises(PermissionError, match="real account storage"):
            _guard(event, (*args,))
    assert len(REFUSED) == 9
    REFUSED.clear()


def test_the_temporary_service_places_are_not_protected(tmp_path: Path) -> None:
    from codex_swap import app_bundle
    for target in (app_bundle.APPLICATIONS_DIR / "codex-swap Menubar.app", tmp_path / "home" / "Library" / "LaunchAgents"
                   / "com.codexswap.menubar.plist", tmp_path / "venv" / "bin" / "Info.plist"):
        _guard("open", (str(target), "w", 0))
        _guard("shutil.rmtree", (str(target),))
    assert REFUSED == []


@pytest.mark.skipif(sys.platform == "win32", reason="launchd's gui/<uid> target needs os.getuid")
def test_every_test_has_a_fake_launchd_and_a_temporary_applications_folder(no_real_menubar_service,
                                                                           tmp_path: Path) -> None:
    from codex_swap import app_bundle, launch_agent
    from launchd_fakes import FakeLaunchd
    assert isinstance(launch_agent.RUNNER, FakeLaunchd) and launch_agent.RUNNER is no_real_menubar_service
    assert app_bundle.APPLICATIONS_DIR == tmp_path / "Applications"
    assert launch_agent.service_pid() is None and not launch_agent.is_loaded()
    assert launch_agent.switched_off_in_system_settings() is False
    with pytest.raises(AssertionError, match="without a fake launchd of its own"):
        launch_agent.kickstart()
    assert [argv[1] for argv in no_real_menubar_service.violations] == ["kickstart"]
    no_real_menubar_service.violations.clear()


def test_the_menu_bars_commands_need_a_fake_runner() -> None:
    from codex_swap import menubar
    from conftest import NoCommands
    assert isinstance(menubar.RUNNER, NoCommands)
    with pytest.raises(AssertionError, match="without a fake"):
        menubar.RUNNER(["osascript", "-e", "beep"], 1.0)
    assert menubar.RUNNER.calls == [["osascript", "-e", "beep"]]
    menubar.RUNNER.calls.clear()


@pytest.mark.parametrize("name", sorted(GUI_MODULES))
def test_the_real_gui_modules_never_load_even_when_installed(name: str, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """A module of that name on sys.path (as an installed extra would be) is still refused by an
    import statement, the way menubar.run imports rumps and AppKit, as if it were missing; a fake in
    sys.modules (what the menu bar's tests use) is reached without an import."""
    import importlib
    import types
    (tmp_path / f"{name}.py").write_text("raise SystemExit('the real module ran')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    importlib.invalidate_caches()
    with pytest.raises(ModuleNotFoundError, match="tests never load the real GUI"):
        exec(f"import {name}", {})
    with pytest.raises(ModuleNotFoundError, match="tests never load the real GUI"):
        exec(f"from {name} import anything", {})
    fake = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, fake)
    scope: dict = {}
    exec(f"import {name} as found", scope)
    assert scope["found"] is fake
