"""menubar.py's P8a parts, ported from Claude Swap 1.2.0's menubar.py: the settings file, the
notification identity, the framework-build warning, the steps before AppKit (prepare_process), and
run()'s error when the extra is missing. The app itself (P8b) is tested in test_menubar_app.py.

MenuBarSettings.load, ensure_notification_identity and framework_build_warning are compared with
what Claude Swap's own functions returned for the same inputs (tests/data). Every Info.plist is
written beside a fixture interpreter, never beside this one (the audit hook refuses that).
"""
from __future__ import annotations

import json
import os
import plistlib
import stat
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from codex_swap import app_bundle, launch_agent, menubar, upgrade
from codex_swap.backend import BackendError
from codex_swap.menubar import MenuBarSettings

GOLDEN = json.loads((Path(__file__).parent / "data" / "claude_swap_1.2.0_menubar.json").read_text(encoding="utf-8"))


def without_title_scoped(values: dict) -> dict:
    """Claude Swap's settings minus ``title_scoped`` (per-model windows; Codex reports none)."""
    return {key: value for key, value in values.items() if key != "title_scoped"}


# MenuBarSettings


def test_the_defaults_are_claude_swaps() -> None:
    assert asdict(MenuBarSettings()) == without_title_scoped(GOLDEN["constants"]["MenuBarSettings"])
    assert list(menubar.REFRESH_CHOICES) == GOLDEN["constants"]["REFRESH_CHOICES"]
    assert list(menubar.TITLE_PCT_CHOICES) == GOLDEN["constants"]["TITLE_PCT_CHOICES"]


@pytest.mark.parametrize("case", sorted(GOLDEN["menubar_settings"]))
def test_load_matches_claude_swaps(case: str, tmp_path: Path) -> None:
    golden = GOLDEN["menubar_settings"][case]
    path = tmp_path / "menubar_settings.json"
    if golden["text"] is not None:
        path.write_text(golden["text"], encoding="utf-8")
    assert asdict(MenuBarSettings.load(path)) == without_title_scoped(golden["loaded"])


def test_a_title_scoped_key_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "menubar_settings.json"
    path.write_text(json.dumps({"title_scoped": True, "refresh_interval": 300}))
    assert asdict(MenuBarSettings.load(path)) == {**asdict(MenuBarSettings()), "refresh_interval": 300}


def test_load_drops_mistyped_values_and_keeps_the_rest(tmp_path: Path) -> None:
    """Claude Swap's only check: a value whose type differs from the default's is dropped. Nothing is
    clamped; a bool passes as an int (bool is an int in Python), as it does in Claude Swap."""
    path = tmp_path / "menubar_settings.json"
    path.write_text(json.dumps({"show_account_name": 0, "title_pct": None, "refresh_interval": 5,
                                "auto_switch_enabled": True}))
    assert MenuBarSettings.load(path) == MenuBarSettings(refresh_interval=5, auto_switch_enabled=True)


def test_save_is_private_atomic_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "data-root" / "menubar_settings.json"
    MenuBarSettings(show_account_name=False, refresh_interval=30, auto_switch_enabled=True).save(path)
    golden = GOLDEN["menubar_settings_saved"]
    assert json.loads(path.read_text()) == without_title_scoped(json.loads(golden["text"]))
    assert path.read_text() == json.dumps(without_title_scoped(json.loads(golden["text"])), indent=2)
    if sys.platform != "win32":
        assert oct(stat.S_IMODE(path.stat().st_mode)) == golden["mode"] == "0o600"
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert MenuBarSettings.load(path) == MenuBarSettings(show_account_name=False, refresh_interval=30,
                                                         auto_switch_enabled=True)
    assert [p.name for p in path.parent.iterdir()] == ["menubar_settings.json"]  # no temp file left


# The notification identity


@pytest.mark.parametrize("case", sorted(GOLDEN["notification_identity"]))
def test_the_notification_identity_matches_claude_swaps(case: str, tmp_path: Path) -> None:
    golden = GOLDEN["notification_identity"][case]
    bindir = tmp_path / "venv" / "bin"
    bindir.mkdir(parents=True)
    if golden["existing"] is not None:
        (bindir / "Info.plist").write_bytes(golden["existing"].encode("utf-8"))
    returned = menubar.ensure_notification_identity(bindir / "python", platform="darwin")
    assert (returned.name if returned else None) == golden["returned"]
    expected = {key: value.replace("com.claude-swap.menubar", "com.codex-swap.menubar").replace("claude-swap", "codex-swap")
                if isinstance(value, str) else value for key, value in golden["after"].items()}
    assert plistlib.loads((bindir / "Info.plist").read_bytes()) == expected


def test_a_complete_identity_is_not_rewritten(tmp_path: Path) -> None:
    info = tmp_path / "Info.plist"
    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.keep", "CFBundleName": "keep"}))
    before = info.stat().st_ino
    assert menubar.ensure_notification_identity(tmp_path / "python", platform="darwin") == info
    assert info.stat().st_ino == before


def test_off_macos_no_identity_is_written(tmp_path: Path) -> None:
    bindir = tmp_path / "venv" / "bin"
    bindir.mkdir(parents=True)
    assert menubar.ensure_notification_identity(bindir / "python", platform="linux") is None
    assert GOLDEN["notification_identity_off_macos"] == {"returned": None, "wrote": False}
    assert list(bindir.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="POSIX permissions")
def test_an_identity_that_cannot_be_written_is_logged_not_raised(tmp_path: Path, caplog) -> None:
    locked = tmp_path / "bin"
    locked.mkdir(mode=0o555)
    try:
        assert menubar.ensure_notification_identity(locked / "python", platform="darwin") is None
    finally:
        locked.chmod(0o755)
    assert "Could not prepare menu-bar notification identity: PermissionError" in caplog.text


# The framework-build warning


@pytest.mark.parametrize("case", sorted(GOLDEN["framework_build_warning"]))
def test_the_framework_warning_fires_where_claude_swaps_does(case: str) -> None:
    framework, mac_ver, method = case.split("|")
    golden = GOLDEN["framework_build_warning"][case]
    text = menubar.framework_build_warning(framework="" if framework == "none" else framework,
                                           install_method=method, mac_ver=mac_ver)
    assert (text is None) == (golden is None)
    if text is not None:
        assert text.split("\n")[0] == golden.split("\n")[0]


@pytest.mark.parametrize(("method", "remedy"), [
    ("uv", ["  From your codex-swap checkout: uv tool install --managed-python --force --reinstall '.[menubar]'"]),
    ("pipx", ["  Reinstall against a non-framework interpreter, e.g. one from `uv python install 3.13`, from your "
              "codex-swap checkout:", "  pipx install --force --python <that python> '.[menubar]'"]),
    (None, ["  Reinstall against a non-framework interpreter (uv-managed ones are; Homebrew and python.org are not)."]),
])
def test_the_framework_warnings_remedy_reinstalls_from_the_checkout(method: str | None, remedy: list[str],
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: method)
    text = menubar.framework_build_warning(framework="Python", mac_ver="26.1")
    assert text.split("\n") == ["This is a framework build of Python, which on macOS 26 has been observed not to draw "
                                "the menu bar icon: the process runs and logs nothing, but no status item appears.",
                                *remedy]


def test_the_macos_major_version() -> None:
    assert [menubar._macos_major(v) for v in ("26.0.1", "15", "", "x.1")] == [26, 15, None, None]
    assert menubar.MIN_AFFECTED_MACOS == GOLDEN["constants"]["MIN_AFFECTED_MACOS"]


# run() and the steps before AppKit


@pytest.mark.parametrize("method, remedy", [("uv", "uv tool install --force --reinstall '.[menubar]'"),
                                            ("pipx", "pipx install --force '.[menubar]'"),
                                            (None, "pip install '.[menubar]'")])
def test_run_without_rumps_names_the_extra_before_touching_anything(no_real_menubar_service, monkeypatch,
                                                                   method: str | None, remedy: str) -> None:
    """rumps is not importable in tests (conftest), as on a Mac without the extra: run() says what to
    install, before the bundle hop, the stamp or launchd."""
    from codex_swap import data_paths
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: method)
    with pytest.raises(BackendError) as raised:
        menubar.run(object())
    assert str(raised.value) == ("The menu bar needs the 'menubar' extra. Install it from your codex-swap "
                                 f"checkout with: {remedy}")
    assert no_real_menubar_service.calls == [] and list(app_bundle.APPLICATIONS_DIR.iterdir()) == []
    assert not data_paths.data_root().exists()


def test_the_p8a_refusal_is_gone() -> None:
    from codex_swap import cli
    assert not hasattr(menubar, "APP_READY") and not hasattr(menubar, "APP_NOT_BUILT")
    assert not hasattr(cli, "_menubar_app_missing")


class Recorded:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, path: str, argv: list[str]) -> None:
        self.calls.append((path, argv))


@pytest.fixture
def process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A fixture interpreter to hop from, its install, and a data root; the identity read is fixed."""
    current = tmp_path / "venv" / "bin" / "python"
    current.parent.mkdir(parents=True)
    current.write_bytes(b"interpreter")
    monkeypatch.setattr(sys, "_base_executable", str(current), raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(sys, "_framework", "", raising=False)
    monkeypatch.setattr(upgrade, "install_identity", lambda: {"version": "0.2.0", "source": None, "build": "b" * 64})
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: None)
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: None)
    monkeypatch.delenv("CODEX_SWAP_NO_BUNDLE", raising=False)
    return {"current": current, "data": tmp_path / "data-root", "applications": app_bundle.APPLICATIONS_DIR}


@pytest.mark.skipif(sys.platform != "darwin", reason="the bundle hop and the identity are macOS's")
def test_prepare_process_hops_into_the_bundle_then_stamps(process: dict, capfd) -> None:
    execv = Recorded()
    stayed = menubar.prepare_process(process["data"], current=process["current"], execv=execv)
    bundled = process["applications"] / "codex-swap Menubar.app" / "Contents" / "MacOS" / "python"
    assert stayed is None and execv.calls[0][0] == str(bundled)
    # A recorded execv returns, so the rest ran as it does when the bundle cannot be used.
    assert plistlib.loads((process["current"].parent / "Info.plist").read_bytes())["CFBundleIdentifier"] == \
        "com.codex-swap.menubar"
    stamp = json.loads((process["data"] / "menubar_worker.json").read_text())
    assert stamp["pid"] == os.getpid() and stamp["build"] == "b" * 64
    assert capfd.readouterr() == ("", "")


@pytest.mark.skipif(sys.platform != "darwin", reason="the bundle hop and the identity are macOS's")
def test_prepare_process_opted_out_stays_and_warns_on_stderr(process: dict, monkeypatch: pytest.MonkeyPatch,
                                                            capfd) -> None:
    monkeypatch.setenv("CODEX_SWAP_NO_BUNDLE", "1")
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: "This is a framework build of Python.")
    execv = Recorded()
    assert menubar.prepare_process(process["data"], current=process["current"], execv=execv) == \
        "CODEX_SWAP_NO_BUNDLE is set"
    assert execv.calls == [] and not (process["applications"] / "codex-swap Menubar.app").exists()
    assert (process["current"].parent / "Info.plist").exists() and (process["data"] / "menubar_worker.json").exists()
    assert capfd.readouterr() == ("", "This is a framework build of Python.\n")


@pytest.mark.skipif(sys.platform != "darwin", reason="the bundle hop and the identity are macOS's")
def test_prepare_process_inside_the_bundle_leaves_its_info_plist(process: dict) -> None:
    python = app_bundle.build(process["data"], executable=process["current"], prefix=process["current"].parent.parent)
    info = python.parent.parent / "Info.plist"
    before = info.read_bytes()
    execv = Recorded()
    assert menubar.prepare_process(process["data"], current=python, execv=execv) == "already in the bundle"
    assert execv.calls == [] and info.read_bytes() == before
    assert not (python.parent / "Info.plist").exists()


def test_a_stamp_that_cannot_be_written_never_fails_the_start(process: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(data_dir: Path) -> Path:
        raise PermissionError("read-only data root")

    monkeypatch.setattr(launch_agent, "write_worker_stamp", refuse)
    monkeypatch.setenv("CODEX_SWAP_NO_BUNDLE", "1")
    assert menubar.prepare_process(process["data"], current=process["current"], execv=Recorded()) in (
        "CODEX_SWAP_NO_BUNDLE is set", "not macOS")


def test_a_github_install_is_told_to_install_the_extra_from_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex: most people install from GitHub, where `'.[menubar]'` has no checkout to run in."""
    origin = {"url": "https://example.test/codex-swap.git", "vcs_info": {"vcs": "git", "commit_id": "a" * 40}}
    spec = "'codex-swap-tui[menubar] @ git+https://example.test/codex-swap.git'"
    monkeypatch.setattr(upgrade, "_direct_url", lambda: origin)
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: "uv")
    assert menubar.missing_extra_message() == ("The menu bar needs the 'menubar' extra. Install it with: "
                                               f"uv tool install --force --reinstall {spec}")
    remedy = menubar.framework_build_warning(framework="Python", mac_ver="26.1").split("\n")[1:]
    assert remedy == [f"  uv tool install --managed-python --force --reinstall {spec}"]
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: "pipx")
    remedy = menubar.framework_build_warning(framework="Python", mac_ver="26.1").split("\n")[1:]
    assert remedy == ["  Reinstall against a non-framework interpreter, e.g. one from `uv python install 3.13`:",
                      f"  pipx install --force --python <that python> {spec}"]
