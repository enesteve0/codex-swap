"""`coswap menubar` and its flags, ported from Claude Swap 1.2.0's cli.py (the verb, its help lines,
--install-service, --uninstall-service, --service-status, --foreground, --auto-switch/--no-auto-switch,
their guards, the non-macOS refusal, and the dispatch that recognises launchd's worker by pid), plus
purge's removal of the menu bar, which boots the menu bar out (so a live engine hands its pin back)
before the data root goes.

The service is a FakeLaunchd (launch_agent.RUNNER) on the temporary HOME's LaunchAgents and the
temporary data root; conftest's audit hook refuses the real launchctl. ``built`` is a Mac with the
extra (rumps) installed; without it, `menubar` and `--install-service` name the extra before launchd
is asked anything.
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from codex_swap import app_bundle, cli as cli_module, data_paths, launch_agent, menubar, sessions, upgrade
from codex_swap.cli import main
from codex_swap.local import LocalBackend
from launchd_fakes import FakeLaunchd
from test_cli import Terminal, has_line
from test_launch_agent import assert_no_claude_names

PROGRAM = ["/opt/codex/bin/coswap"]
IDENTITY = {"version": "0.2.0", "source": None, "directory": "/work/codex-swap", "editable": False, "build": "a" * 64}
OFF = ("  auto-switch: off -- the menu bar shows usage but will not switch accounts; turn it on from the menu, or "
       "re-run with --auto-switch\n")
OFF_STATUS = ("  auto-switch: off -- the menu bar shows usage but will not switch accounts; turn it on from the menu, "
              "or run `coswap menubar --auto-switch`\n")


def cli(capfd: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), LocalBackend())
    out, err = capfd.readouterr()
    return code, out, err


@pytest.fixture
def launchd(monkeypatch: pytest.MonkeyPatch) -> FakeLaunchd:
    fake = FakeLaunchd()
    monkeypatch.setattr(launch_agent, "RUNNER", fake)
    monkeypatch.setattr(launch_agent, "_UNLOAD_POLL_SECONDS", 0.001)
    monkeypatch.setattr(launch_agent, "resolve_program", lambda *a, **k: list(PROGRAM))
    monkeypatch.setattr(upgrade, "install_identity", lambda: dict(IDENTITY))
    monkeypatch.setattr(menubar, "framework_build_warning", lambda *a, **k: None)
    return fake


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch, launchd: FakeLaunchd) -> FakeLaunchd:
    """A Mac with the menu bar's extra (rumps) installed."""
    monkeypatch.setattr(cli_module, "_rumps_installed", lambda: True)
    return launchd


def login_plist(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / "com.codexswap.menubar.plist"


def settings() -> dict | None:
    path = data_paths.menubar_settings_path()
    return json.loads(path.read_text()) if path.exists() else None


def stamp(pid: int, **build: Any) -> None:
    path = data_paths.menubar_worker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "started_at": 1.0, **IDENTITY, **build}))


# The verb, its help and its guards


def test_help_lists_the_menu_bar_after_watch(capfd) -> None:
    code, out, _ = cli(capfd, "help")
    assert code == 0
    assert has_line(out, r"  coswap menubar\s+macOS menu bar app, kept running by launchd")
    assert has_line(out, r"  coswap menubar --service-status\s+is it running\? does it start at login\?")
    commands = [line[2:36].strip() for line in out.splitlines() if line.startswith("  coswap ")]
    start = commands.index("coswap watch")
    assert commands[start:start + 5] == ["coswap watch", "coswap menubar", "coswap menubar --service-status",
                                         "coswap upgrade", "coswap purge"]


def test_help_describes_the_flags(capfd) -> None:
    out = re.sub(r"\s+", " ", cli(capfd, "--help")[1])
    for text in ("--install-service With 'menubar': register the menu bar to start at login and (re)start it now; "
                 "plain 'coswap menubar' does this on first use (macOS)",
                 "--uninstall-service With 'menubar': stop the menu bar and remove its LaunchAgent (macOS)",
                 "--service-status With 'menubar': report whether the menu bar service is installed, running and set "
                 "to start at login",
                 "--foreground With 'menubar': run the menu bar attached to this terminal instead of as the "
                 "background service",
                 "--auto-switch With 'menubar' or 'menubar --install-service': turn the menu bar's auto-switch on (it "
                 "defaults to off)",
                 "--no-auto-switch With 'menubar' or 'menubar --install-service': turn the menu bar's auto-switch off"):
        assert text in out


SERVICE_ONLY = "--install-service, --uninstall-service, --service-status and --foreground can only be used with 'menubar'"
AUTO_ONLY = "--auto-switch/--no-auto-switch can only be used with 'menubar' or 'menubar --install-service'"


@pytest.mark.parametrize(("argv", "message"), [
    (["list", "--install-service"], SERVICE_ONLY),
    (["status", "--uninstall-service"], SERVICE_ONLY),
    (["tui", "--service-status"], SERVICE_ONLY),
    (["switch", "--foreground"], SERVICE_ONLY),
    (["list", "--foreground", "--auto-switch"], SERVICE_ONLY),
    (["list", "--auto-switch"], AUTO_ONLY),
    (["upgrade", "--no-auto-switch"], AUTO_ONLY),
    (["menubar", "--uninstall-service", "--auto-switch"], AUTO_ONLY),
    (["menubar", "--service-status", "--no-auto-switch"], AUTO_ONLY),
    (["menubar", "--foreground", "--auto-switch"], AUTO_ONLY),
    (["menubar", "--install-service", "--uninstall-service"],
     "argument --uninstall-service: not allowed with argument --install-service"),
    (["menubar", "--foreground", "--service-status"], "argument --service-status: not allowed with argument --foreground"),
    (["menubar", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["menubar", "--service-status", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["menubar", "--yes"], "--yes can only be used with 'add', 'remove' or 'purge'"),
    (["menubar", "--slot", "2"], "--slot can only be used with 'add'"),
    (["menubar", "--force"], "--force can only be used with 'import' or 'switch <num|email>'"),
    (["menubar", "now"], "unrecognized arguments: now"),
    (["menubar", "--list"], "argument --list: not allowed with argument --menubar"),
])
def test_the_flags_guards(capfd, no_real_menubar_service: FakeLaunchd, argv: list[str], message: str) -> None:
    code, out, err = cli(capfd, *argv)
    assert (code, out) == (1, "")
    assert err.splitlines()[0].startswith("usage: coswap") and err.splitlines()[-1] == f"coswap: error: {message}"
    assert no_real_menubar_service.calls == [] and settings() is None


def test_json_mode_is_refused_as_plain_text(capfd) -> None:
    """menubar has no JSON output, so its refusal is the plain usage error (not the JSON envelope)."""
    code, out, err = cli(capfd, "menubar", "--json")
    assert code == 1 and out == "" and "--json can only be used" in err


@pytest.mark.parametrize("argv", [["menubar"], ["menubar", "--auto-switch"], ["menubar", "--install-service"],
                                  ["menubar", "--uninstall-service"], ["menubar", "--service-status"],
                                  ["menubar", "--foreground"], ["--menubar"]])
def test_off_macos_the_menu_bar_is_refused(capfd, off_macos: None, no_real_menubar_service: FakeLaunchd,
                                           argv: list[str]) -> None:
    assert cli(capfd, *argv) == (1, "", "The menu bar is only available on macOS.\n")
    assert no_real_menubar_service.calls == [] and settings() is None


@pytest.mark.skipif(sys.platform == "win32", reason="the root guard is POSIX's")
def test_root_is_refused(capfd, monkeypatch: pytest.MonkeyPatch, no_real_menubar_service: FakeLaunchd) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cli_module, "running_in_container", lambda: False)
    code, _, err = cli(capfd, "menubar", "--service-status")
    assert (code, err) == (1, "Error: Do not run this script as root (unless running in a container)\n")
    assert no_real_menubar_service.calls == []


# The P8a refusal is gone (P8b)


EXTRA = ("Error: The menu bar needs the 'menubar' extra. Install it from your codex-swap checkout with: "
         "uv tool install --force --reinstall '.[menubar]'\n")


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
@pytest.mark.parametrize("argv", [["menubar"], ["menubar", "--auto-switch"], ["--menubar"],
                                  ["menubar", "--install-service"], ["menubar", "--install-service", "--auto-switch"]])
def test_starting_or_installing_without_the_extra_names_it_before_launchd(capfd, temp_home: Path,
                                                                          no_real_menubar_service: FakeLaunchd,
                                                                          monkeypatch: pytest.MonkeyPatch,
                                                                          argv: list[str]) -> None:
    """Plain `menubar` asks launchd for the service's pid first (launchd's own worker is recognised by
    it); `--install-service` asks launchd nothing. Neither saves the toggle or writes a plist."""
    monkeypatch.setattr(cli_module, "_rumps_installed", lambda: False)
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: "uv")
    code, out, err = cli(capfd, *argv)
    assert (code, out, err) == (1, "", EXTRA.removeprefix("Error: "))
    assert no_real_menubar_service.changes() == [] and set(no_real_menubar_service.verbs()) <= {"print"}
    assert settings() is None and not login_plist(temp_home).exists() and not data_paths.data_root().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
@pytest.mark.parametrize("argv", [["menubar"], ["menubar", "--install-service"]])
def test_starting_or_installing_with_the_extra_reaches_launchd(capfd, temp_home: Path, built: FakeLaunchd,
                                                               argv: list[str]) -> None:
    code, out, _ = cli(capfd, *argv)
    assert code == 0 and re.match(r"Menu bar (started \(pid 4242\)|service installed \(com\.codexswap\.menubar\))\.\n",
                                  out)
    assert "bootstrap" in built.verbs() and login_plist(temp_home).exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_the_foreground_app_without_the_extra_says_what_to_install(capfd, temp_home: Path,
                                                                   no_real_menubar_service: FakeLaunchd,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """run() itself: rumps cannot be imported (conftest), as on a Mac without the extra."""
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: "uv")
    assert cli(capfd, "menubar", "--foreground") == (1, "", EXTRA)
    assert no_real_menubar_service.verbs() == ["print"]
    assert settings() is None and not data_paths.data_root().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_uninstall_and_status_with_nothing_installed(capfd, temp_home: Path, launchd: FakeLaunchd) -> None:
    assert cli(capfd, "menubar", "--service-status") == (
        0, "Menu bar service is not installed.\nStart it with: coswap menubar\n", "")
    assert cli(capfd, "menubar", "--uninstall-service") == (0, "Menu bar service was not installed.\n", "")
    assert launchd.changes() == []


# --foreground and launchd's worker


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_foreground_refuses_beside_a_running_service(capfd, launchd: FakeLaunchd,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(menubar, "run", lambda backend: ran.append(backend) or 0)
    launchd.running(pid=os.getpid() + 1)
    assert cli(capfd, "menubar", "--foreground") == (
        1, "", f"The menu bar is already running as a service (pid {os.getpid() + 1}). Quit it from the menu, or run "
               "'coswap menubar --uninstall-service', before running it in the foreground.\n")
    assert ran == [] and launchd.changes() == []


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
@pytest.mark.parametrize("argv", [["menubar", "--foreground"], ["menubar"]])
def test_launchds_own_worker_runs_the_menu_bar_here(capfd, built: FakeLaunchd, monkeypatch: pytest.MonkeyPatch,
                                                    argv: list[str]) -> None:
    """Recognised by pid, so a plist that says plain `coswap menubar` still runs the app."""
    ran: list[Any] = []
    monkeypatch.setattr(menubar, "run", lambda backend: ran.append(backend) or 0)
    built.running(pid=os.getpid())
    assert cli(capfd, *argv) == (0, "", "")
    assert len(ran) == 1 and built.changes() == []


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_foreground_without_a_service_runs_the_menu_bar(capfd, launchd: FakeLaunchd,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(menubar, "run", lambda backend: ran.append(backend) or 7)
    assert cli(capfd, "menubar", "--foreground")[0] == 7 and len(ran) == 1


# Plain `menubar` (as P8b runs it)


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_first_use_starts_the_service_at_login(capfd, temp_home: Path, built: FakeLaunchd) -> None:
    code, out, err = cli(capfd, "menubar")
    logs = temp_home / "Library" / "Logs"
    assert (code, err) == (0, OFF)
    assert out == ("Menu bar started (pid 4242).\n"
                   "  It keeps running after you close this terminal and starts at login. Settings \u2192 Start at login "
                   "in the menu turns that off; coswap menubar --uninstall-service removes it.\n"
                   f"  plist: {login_plist(temp_home)}\n"
                   f"  logs:  {logs / 'com.codexswap.menubar.err'}\n")
    assert plistlib.loads(login_plist(temp_home).read_bytes())["ProgramArguments"] == [*PROGRAM, "menubar", "--foreground"]
    assert built.bootstrapped == [str(login_plist(temp_home))] and settings() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_running_service_is_reported(capfd, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    stamp(4242)
    built.calls = []
    assert cli(capfd, "menubar") == (0, "Menu bar is already running (pid 4242).\n", OFF)
    assert built.changes() == []


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_quit_service_with_start_at_login_off_lasts_the_session(capfd, temp_home: Path, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    launch_agent.set_start_at_login(False)
    built.stopped()
    assert cli(capfd, "menubar") == (
        0, "Menu bar started (pid 4243).\n  Start at login is off, so this lasts until you log out.\n", OFF)


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_worker_of_an_old_build_is_restarted(capfd, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    stamp(4242, version="0.1.0")
    assert cli(capfd, "menubar") == (0, "Menu bar restarted (pid 4243) so the service runs the current build.\n", OFF)


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_turning_auto_switch_on_restarts_the_running_menu_bar(capfd, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    stamp(4242)
    assert cli(capfd, "menubar", "--auto-switch") == (
        0, "Menu bar restarted (pid 4243) to apply the auto-switch setting.\n  auto-switch: on\n", "")
    assert settings() == {"show_account_name": True, "title_pct": "both", "refresh_interval": 60,
                          "auto_switch_enabled": True}
    stamp(4243)
    built.calls = []
    assert cli(capfd, "menubar", "--auto-switch") == (0, "Menu bar is already running (pid 4243).\n  auto-switch: on\n", "")
    assert built.changes() == []
    assert cli(capfd, "menubar", "--no-auto-switch") == (
        0, "Menu bar restarted (pid 4244) to apply the auto-switch setting.\n", OFF)
    assert settings()["auto_switch_enabled"] is False


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_failed_start_puts_the_toggle_back(capfd, built: FakeLaunchd) -> None:
    built.failures["bootstrap"] = (5, "Bootstrap failed: 5: Input/output error\n")
    assert cli(capfd, "menubar", "--auto-switch") == (
        1, "", "Error: launchctl bootstrap failed (exit 5): Bootstrap failed: 5: Input/output error\n")
    assert settings()["auto_switch_enabled"] is False


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_start_switched_off_in_system_settings_says_so(capfd, built: FakeLaunchd) -> None:
    built.disabled = True
    code, _, err = cli(capfd, "menubar")
    assert code == 0 and err == (
        "  Switched off under System Settings \u2192 General \u2192 Login Items & Extensions \u2192 Allow in the "
        "Background: it runs now because you asked, but macOS will not start it at login until you turn that back "
        "on.\n" + OFF)


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_framework_build_is_warned_about_after_the_start(capfd, built: FakeLaunchd,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(menubar, "framework_build_warning", lambda *a, **k: "This is a framework build.")
    code, _, err = cli(capfd, "menubar")
    assert code == 0 and err == OFF + "This is a framework build.\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
@pytest.mark.parametrize(("layout", "remedy"), [
    (("uv", "tools"), "uv tool install --force --reinstall '.[menubar]'"),
    (("pipx", "venvs"), "pipx install --force '.[menubar]'"),
    (("opt", "env"), "pip install '.[menubar]'"),
])
@pytest.mark.parametrize("argv", [["menubar"], ["menubar", "--install-service", "--auto-switch"]])
def test_the_missing_extra_is_named_before_launchd(capfd, built: FakeLaunchd, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Path, layout: tuple[str, str], remedy: str,
                                                   argv: list[str]) -> None:
    monkeypatch.setattr(cli_module, "_rumps_installed", lambda: False)
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("PIPX_HOME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path.joinpath(*layout, "codex-swap-tui")))
    assert cli(capfd, *argv) == (1, "", "The menu bar needs the 'menubar' extra. Install it from your codex-swap "
                                        f"checkout with: {remedy}\n")
    assert built.changes() == [] and settings() is None


def test_the_extra_is_found_by_its_module() -> None:
    import importlib.util
    assert cli_module._rumps_installed() is (importlib.util.find_spec("rumps") is not None)


# --install-service (as P8b runs it)


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_install_service(capfd, temp_home: Path, built: FakeLaunchd) -> None:
    code, out, err = cli(capfd, "menubar", "--install-service")
    assert (code, err) == (0, OFF)
    assert out == ("Menu bar service installed (com.codexswap.menubar).\n"
                   f"  plist: {login_plist(temp_home)}\n"
                   f"  logs:  {temp_home / 'Library' / 'Logs' / 'com.codexswap.menubar.err'}\n"
                   "It starts at login from now on; plain `coswap menubar` is enough to start it again. Re-run this "
                   "after a coswap upgrade to point launchd at the new build.\n")
    assert built.verbs() == ["print", "bootstrap"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_install_service_from_another_profile_warns(capfd, built: FakeLaunchd, monkeypatch: pytest.MonkeyPatch,
                                                    temp_home: Path) -> None:
    cli(capfd, "menubar", "--install-service", "--auto-switch")
    assert settings()["auto_switch_enabled"] is True
    monkeypatch.setenv("CODEX_HOME", "/profiles/other")
    code, out, err = cli(capfd, "menubar", "--install-service")
    assert code == 0 and "  auto-switch: on\n" in out
    assert err == f"  now follows CODEX_HOME=/profiles/other (was {temp_home / '.codex'}); the service manages that " \
                  "profile from now on\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_failed_install_puts_the_toggle_back(capfd, built: FakeLaunchd) -> None:
    built.failures["bootstrap"] = (5, "boom\n")
    assert cli(capfd, "menubar", "--install-service", "--auto-switch")[0:2] == (1, "")
    assert settings()["auto_switch_enabled"] is False


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_install_service_on_a_framework_build_says_to_reinstall_it(capfd, built: FakeLaunchd,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(menubar, "framework_build_warning", lambda *a, **k: "This is a framework build.")
    code, _, err = cli(capfd, "menubar", "--install-service")
    assert code == 0 and err == OFF + "This is a framework build.\n  Then run: coswap menubar --install-service\n"


# --uninstall-service and --service-status


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_uninstall_service(capfd, temp_home: Path, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    stamp(4242)
    built.disabled = True
    bundle = app_bundle.APPLICATIONS_DIR / app_bundle.BUNDLE_DIRNAME
    bundle.mkdir()
    code, out, err = cli(capfd, "menubar", "--uninstall-service")
    assert (code, err) == (0, "")
    assert out == ("Menu bar service removed.\n"
                   f"  removed {login_plist(temp_home)}\n"
                   f"  removed {data_paths.menubar_worker_path()}\n"
                   f"  removed {bundle}\n"
                   "  cleared its switch under Login Items & Extensions\n")
    assert not built.loaded and not bundle.exists()
    assert cli(capfd, "menubar", "--uninstall-service") == (0, "Menu bar service was not installed.\n", "")


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_an_app_that_cannot_be_removed_is_a_warning(capfd, built: FakeLaunchd, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(data_dir: Path, applications: Path | None = None) -> list[Path]:
        raise PermissionError(13, "Permission denied", "/Applications/codex-swap Menubar.app")

    monkeypatch.setattr(app_bundle, "remove", refuse)
    built.running()
    code, out, err = cli(capfd, "menubar", "--uninstall-service")
    assert (code, out) == (0, "Menu bar service removed.\n")
    assert err == ("  the wrapper app could not be removed: [Errno 13] Permission denied: "
                   "'/Applications/codex-swap Menubar.app'\n")


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_service_status(capfd, temp_home: Path, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    stamp(4242)
    assert cli(capfd, "menubar", "--service-status") == (
        0, f"Menu bar service: running (pid 4242)\n  starts at login: yes\n  plist: {login_plist(temp_home)}\n"
           "  build: 0.2.0 (build aaaaaaa)\n", OFF_STATUS)
    launch_agent.set_start_at_login(False)
    built.stopped()
    cli(capfd, "menubar", "--no-auto-switch")
    stamp(4243, version="0.1.0")
    built.disabled = True
    code, out, err = cli(capfd, "menubar", "--service-status")
    session = data_paths.data_root() / "com.codexswap.menubar.plist"
    assert (code, out) == (0, f"Menu bar service: running (pid 4243)\n  starts at login: no\n  plist: {session}\n"
                              "  build: 0.1.0 (build aaaaaaa)\n")
    assert err == ("  installed build is 0.2.0 (build aaaaaaa); plain `coswap menubar` restarts it onto that\n" + OFF_STATUS
                   + "  switched off under System Settings \u2192 General \u2192 Login Items & Extensions \u2192 Allow "
                     "in the Background; macOS will not start it at login until you turn that back on\n")


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_service_status_of_a_loaded_job_without_a_plist(capfd, built: FakeLaunchd) -> None:
    built.stopped()
    built.state = None
    _set = cli_module._set_menubar_auto_switch(True)
    assert _set is False
    assert cli(capfd, "menubar", "--service-status") == (
        0, "Menu bar service: loaded\n  starts at login: no\n"
           f"  plist: {launch_agent.plist_path()}\n  auto-switch: on\nlaunchd still has it loaded, but the plist is gone.\n",
        "")


# purge removes the menu bar too


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_purge_removes_the_menu_bar_service(capfd, temp_home: Path, built: FakeLaunchd) -> None:
    cli(capfd, "menubar")
    built.calls = []
    code, out, _ = cli(capfd, "purge", "--yes")
    assert code == 0 and out.endswith("Purge complete.\nRemoved the menu bar service, its app bundle and logs.\n")
    assert not built.loaded and not login_plist(temp_home).exists()
    # The worker's pid (whose pin hand-back purge waits for), then Claude Swap's uninstall.
    assert built.verbs() == ["print", "print", "bootout", "print-disabled"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_a_cancelled_or_refused_purge_leaves_the_menu_bar(capfd, temp_home: Path, built: FakeLaunchd,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Swap removes the menu bar after a cancelled purge too; Codex Swap only after one that
    went ahead."""
    cli(capfd, "menubar")
    built.calls = []
    terminal = Terminal(monkeypatch)
    terminal.answers = ["n"]
    code, out, _ = cli(capfd, "purge")
    assert code == 0 and out.endswith("Cancelled\n")
    entry = sessions.register(str(temp_home))
    code, _, err = cli(capfd, "purge", "--yes")
    assert code == 1 and "Live coswap run session(s) found" in err
    sessions.unregister(entry)
    assert built.calls == [] and built.loaded and login_plist(temp_home).exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_purge_with_nothing_installed_says_nothing_more(capfd, no_real_menubar_service: FakeLaunchd) -> None:
    code, out, _ = cli(capfd, "purge", "--yes")
    assert code == 0 and out.endswith("Purge complete.\n")
    assert no_real_menubar_service.verbs() == ["print", "print", "print-disabled"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_a_menu_bar_that_cannot_be_removed_after_purge_is_a_warning(capfd, built: FakeLaunchd) -> None:
    built.running()
    built.failures["bootout"] = (1, "Boot-out failed: 1: Operation not permitted\n")
    code, out, err = cli(capfd, "purge", "--yes")
    assert code == 0 and out.endswith("Purge complete.\n")
    assert err == ("Menu bar service not removed: launchctl bootout failed (exit 1): Boot-out failed: 1: Operation not "
                   "permitted\n")


class BootoutHandsBack(FakeLaunchd):
    """A fake launchd whose bootout plays the worker's SIGTERM: ``on_bootout`` runs with the job."""

    def __init__(self, on_bootout: Any) -> None:
        super().__init__()
        self.on_bootout = on_bootout

    def __call__(self, argv: Any, timeout: float | None = None) -> Any:
        if list(argv)[:2] == ["launchctl", "bootout"]:
            self.on_bootout()
        return super().__call__(argv, timeout)


def live_menubar_engine(monkeypatch: pytest.MonkeyPatch, on_bootout: Any) -> BootoutHandsBack:
    """The pool pinned at b by a live menu bar engine (this process plays the worker: its pid, and an
    engine id it counts as live), before which the pool was in automatic mode."""
    from autoswitch_fixtures import write_pool
    from codex_swap import autoswitch
    from codex_swap.fsutil import atomic_write_json
    from test_autoswitch_owner import owner_record
    write_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    record = owner_record("b", before={"mode": "automatic"}, pid=os.getpid(), beat=time.time())
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "owner": record})
    with autoswitch._LIVE_IDS_LOCK:
        autoswitch._LIVE_IDS.add(record["id"])
    fake = BootoutHandsBack(on_bootout)
    fake.running(pid=os.getpid())
    monkeypatch.setattr(launch_agent, "RUNNER", fake)
    monkeypatch.setattr(cli_module, "MENUBAR_PURGE_WAIT_S", 2.0)
    return fake


def forget_live_engine() -> None:
    from codex_swap import autoswitch
    with autoswitch._LIVE_IDS_LOCK:
        autoswitch._LIVE_IDS.discard("another-engine")


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_purge_boots_the_menu_bar_out_before_deleting_its_engines_record(capfd, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's hand-back on SIGTERM needs its ownership record: purge boots the menu bar out
    first, waits until the worker no longer owns the pins, and only then deletes the data root."""
    from autoswitch_fixtures import pool
    from codex_swap.autoswitch_pool import PoolSource
    seen: list[Any] = []

    def worker_hands_back() -> None:
        state = json.loads(data_paths.autoswitch_state_path().read_text())
        seen.append(state.get("owner", {}).get("account"))
        PoolSource().restore_automatic([state["owner"]["account"]])  # what its stop does
        data_paths.autoswitch_state_path().write_text(json.dumps({"schemaVersion": 1}))
        forget_live_engine()

    live_menubar_engine(monkeypatch, worker_hands_back)
    try:
        code, out, err = cli(capfd, "purge", "--yes")
    finally:
        forget_live_engine()
    assert (code, err) == (0, "") and out.endswith("Removed the menu bar service, its app bundle and logs.\n")
    from autoswitch_fixtures import keyof
    assert seen == [keyof("b")], "the record was still there at the bootout"
    saved = pool()
    assert "pinnedAccountIndex" not in saved and saved["activeIndex"] == 1
    assert not data_paths.data_root().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_purge_waits_for_a_worker_that_hands_back_after_the_bootout_returns(capfd,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """launchd's bootout can return before the worker has finished its SIGTERM hand-back: purge waits
    until the worker no longer owns the pins before it deletes the data root."""
    import threading
    from autoswitch_fixtures import pool
    from codex_swap.autoswitch_pool import PoolSource
    order: list[str] = []

    def hand_back_later() -> None:
        def later() -> None:
            time.sleep(0.3)
            state = json.loads(data_paths.autoswitch_state_path().read_text())
            PoolSource().restore_automatic([state["owner"]["account"]])
            # Marked before the record goes: dropping the owner is what purge waits for, so a mark after
            # it could land after purge's own (this thread preempted in between).
            order.append("handed back")
            data_paths.autoswitch_state_path().write_text(json.dumps({"schemaVersion": 1}))
            forget_live_engine()
        threading.Thread(target=later).start()

    live_menubar_engine(monkeypatch, hand_back_later)
    real_rmtree = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda path, *a, **k: (order.append("deleted"), real_rmtree(path, *a, **k)))
    try:
        code, _, err = cli(capfd, "purge", "--yes")
    finally:
        forget_live_engine()
    assert (code, err) == (0, "") and order == ["handed back", "deleted"]
    saved = pool()
    assert "pinnedAccountIndex" not in saved and saved["activeIndex"] == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_purge_hands_back_the_pin_of_a_worker_that_died_at_the_bootout(capfd, monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker killed before its hand-back (launchd's SIGKILL after its exit timeout) leaves a dead
    owner: purge hands its pin back while the record still exists."""
    from autoswitch_fixtures import pool
    live_menubar_engine(monkeypatch, forget_live_engine)
    try:
        code, out, err = cli(capfd, "purge", "--yes")
    finally:
        forget_live_engine()
    assert (code, err) == (0, "")
    saved = pool()
    assert "pinnedAccountIndex" not in saved and saved["activeIndex"] == 1
    assert not data_paths.data_root().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap's purge removes the menu bar on macOS")
def test_purge_says_so_when_the_worker_never_hands_back(capfd, monkeypatch: pytest.MonkeyPatch) -> None:
    from autoswitch_fixtures import pinned_name
    live_menubar_engine(monkeypatch, lambda: None)
    monkeypatch.setattr(cli_module, "MENUBAR_PURGE_WAIT_S", 0.2)
    try:
        code, out, err = cli(capfd, "purge", "--yes")
    finally:
        forget_live_engine()
    assert code == 0 and err == ("The menu bar's auto-switch engine did not hand its pin back in time; run `coswap "
                                 "auto on` to return to automatic selection.\n")
    assert pinned_name() == "b" and not data_paths.data_root().exists()


def test_off_macos_purge_never_asks_launchd(capfd, off_macos: None, no_real_menubar_service: FakeLaunchd) -> None:
    assert cli(capfd, "purge", "--yes")[0] == 0
    assert no_real_menubar_service.calls == []


# Nothing the menu bar commands print names another tool


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_no_other_tools_name_in_the_menu_bar_commands_output(capfd, built: FakeLaunchd, tmp_path: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = [cli(capfd, "help"), cli(capfd, "--help"), cli(capfd, "menubar", "--install-service", "--auto-switch"),
               cli(capfd, "menubar"), cli(capfd, "menubar", "--service-status")]
    built.disabled = True
    stamp(4242, version="0.0.1")
    outputs += [cli(capfd, "menubar", "--service-status"), cli(capfd, "menubar", "--no-auto-switch"),
                cli(capfd, "menubar", "--foreground"), cli(capfd, "menubar", "--uninstall-service")]
    monkeypatch.setattr(cli_module, "_rumps_installed", lambda: False)
    outputs.append(cli(capfd, "menubar"))
    outputs.append(cli(capfd, "menubar", "--install-service"))
    monkeypatch.setattr(sys, "platform", "linux")
    outputs.append(cli(capfd, "menubar"))
    monkeypatch.undo()
    for method in ("uv", "pipx", None):
        outputs.append(menubar.framework_build_warning(framework="Python", install_method=method, mac_ver="26.0"))
    assert all(code in (0, 1) for code, _, _ in outputs[:12])
    assert_no_claude_names(*outputs, built.calls, temp=tmp_path)
