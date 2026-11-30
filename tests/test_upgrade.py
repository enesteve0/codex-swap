"""`coswap upgrade` (alias `update`), ported from Claude Swap 1.2.0's update_check.py and cli.py.

The package manager is always a fake: a script on a temporary PATH that records its argv and can
swap the fixture install's dist-info for another, as uv or pipx rewriting the tool directory
would. The install is a fixture prefix (`sys.prefix`) with a uv receipt, and a fixture
site-packages that the identity read (a real fresh interpreter) is pointed at. conftest's audit
hook refuses any `uv` or `pipx` that is not such a fake.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from codex_swap import autoswitch, cli as cli_module, data_paths, launch_agent, sessions, upgrade
from codex_swap.cli import main
from codex_swap.local import LocalBackend
from codex_swap.pool import paths
from launchd_fakes import FakeLaunchd
from test_cli import has_line, write_pool

POSIX_FAKES = pytest.mark.skipif(sys.platform == "win32", reason="the fake package manager is a #! script")
UV_COMMAND = ["uv", "tool", "upgrade", "--reinstall", "codex-swap-tui"]
PIPX_COMMAND = ["pipx", "upgrade", "codex-swap-tui"]

FAKE_MANAGER = """#!{python}
import json, shutil, sys
from pathlib import Path
here = Path(__file__).resolve().parent
with (here / "calls.jsonl").open("a") as log:
    log.write(json.dumps([Path(sys.argv[0]).name, *sys.argv[1:]]) + "\\n")
plan = json.loads((here / "plan.json").read_text()) if (here / "plan.json").exists() else {{}}
if plan.get("staged"):
    site = Path(plan["site"])
    for old in site.glob("*.dist-info"):
        shutil.rmtree(old)
    for new in Path(plan["staged"]).iterdir():
        shutil.copytree(new, site / new.name)
print("fake " + Path(sys.argv[0]).name + " ran")
sys.exit(plan.get("exit", 0))
"""


def dist_info(target: Path, version: str = "0.2.0.dev0", *, files: dict[str, str] | None = None,
              direct_url: dict | None = None, metadata_extra: str = "", installer: dict[str, str] | None = None,
              script: str = "script") -> None:
    """A codex-swap-tui dist-info in ``target``: METADATA, direct_url.json, the installer's own
    records (and any other dist-info file in ``installer``) and a RECORD naming them, the script
    (hash ``script``) and ``files`` (package path -> RECORD hash)."""
    info = target / f"codex_swap_tui-{version}.dist-info"
    info.mkdir(parents=True)
    written = {"METADATA": f"Metadata-Version: 2.4\nName: codex-swap-tui\nVersion: {version}\n{metadata_extra}",
               "INSTALLER": "uv", "uv_cache.json": '{"timestamp": 1}', **(installer or {})}
    if direct_url is not None:
        written["direct_url.json"] = json.dumps(direct_url)
    files = files if files is not None else {"codex_swap/__init__.py": "sha256=init", "codex_swap/cli.py": "sha256=cli1"}
    rows = [["../../../bin/coswap", f"sha256={script}-{version}", "344"],
            *([path, digest, "10"] for path, digest in files.items()), [f"{info.name}/RECORD", "", ""]]
    for name, text in written.items():
        (info / name).write_text(text)
        rows.append([f"{info.name}/{name}", "sha256=" + hashlib.sha256(text.encode()).hexdigest(), str(len(text))])
    with (info / "RECORD").open("w", newline="") as record:
        csv.writer(record).writerows(rows)


def directory_url(path: Path) -> dict:
    return {"url": path.as_uri(), "dir_info": {}}


def git_url(commit: str) -> dict:
    return {"url": "https://example.test/codex-swap.git", "vcs_info": {"vcs": "git", "commit_id": commit}}


class Install:
    """A fixture install: its prefix and receipt, its site-packages, and the fake package managers."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str = "uv") -> None:
        layout = ("uv", "tools") if method == "uv" else ("pipx", "venvs")
        self.prefix = tmp_path / "install" / layout[0] / layout[1] / "codex-swap-tui"
        self.site = self.prefix / "lib" / "site-packages"
        self.site.mkdir(parents=True)
        self.bin = tmp_path / "pm-bin"
        self.bin.mkdir()
        self.staged = tmp_path / "staged"
        self.checkout = tmp_path / "checkout"
        self.checkout.mkdir()
        for name in ("uv", "pipx"):
            script = self.bin / name
            script.write_text(FAKE_MANAGER.format(python=sys.executable))
            script.chmod(0o755)
        monkeypatch.setattr(sys, "prefix", str(self.prefix))
        monkeypatch.setattr(upgrade, "METADATA_PATH", [str(self.site)])
        monkeypatch.setenv("PATH", str(self.bin))
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.delenv("PIPX_HOME", raising=False)

    def receipt(self, text: str | None = None, **requirement: str) -> None:
        if text is None:
            # json.dumps quotes and escapes as a TOML basic string needs (a Windows path's backslashes).
            fields = ", ".join(f"{key} = {json.dumps(value)}"
                               for key, value in {"name": "codex-swap-tui", **requirement}.items())
            text = f"[tool]\nrequirements = [{{ {fields} }}]\n"
        (self.prefix / "uv-receipt.toml").write_text(text)

    def installed(self, **options: Any) -> None:
        dist_info(self.site, **options)

    def then(self, *, exit: int = 0, **options: Any) -> None:
        """What the next package-manager run does: exit with ``exit``, and with ``options`` leave
        this dist-info in place of the installed one."""
        plan: dict[str, Any] = {"exit": exit}
        if options:
            dist_info(self.staged, **options)
            plan.update(site=str(self.site), staged=str(self.staged))
        (self.bin / "plan.json").write_text(json.dumps(plan))

    @property
    def calls(self) -> list[list[str]]:
        log = self.bin / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Install:
    return Install(tmp_path, monkeypatch)


@pytest.fixture
def pipx_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Install:
    return Install(tmp_path, monkeypatch, "pipx")


def cli(capfd: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), LocalBackend())
    out, err = capfd.readouterr()
    return code, out, err


# Install method (Claude Swap's _detect_install_method)


@pytest.mark.parametrize(("prefix", "expected"), [
    ("/home/u/.local/share/uv/tools/codex-swap-tui", "uv"),
    ("C:/Users/u/AppData/Roaming/UV/Tools/codex-swap-tui", "uv"),
    ("/home/u/.local/pipx/venvs/codex-swap-tui", "pipx"),
    ("/home/u/.local/share/pipx/venvs/codex-swap-tui", "pipx"),
    ("/home/u/work/codex-swap/.venv", None),
    ("/opt/tools/codex-swap-tui", None),
    ("/home/u/uv/codex-swap-tui", None),
])
def test_the_install_method_is_read_from_the_prefix(monkeypatch: pytest.MonkeyPatch, prefix: str,
                                                    expected: str | None) -> None:
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("PIPX_HOME", raising=False)
    monkeypatch.setattr(sys, "prefix", prefix)
    assert upgrade._detect_install_method() == expected


@pytest.mark.parametrize(("variable", "expected"), [("UV_TOOL_DIR", "uv"), ("PIPX_HOME", "pipx")])
def test_a_tool_directory_override_counts_only_when_the_prefix_is_under_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, expected: str) -> None:
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("PIPX_HOME", raising=False)
    root = tmp_path / "custom-tools"
    monkeypatch.setattr(sys, "prefix", str(root / "codex-swap-tui"))
    assert upgrade._detect_install_method() is None
    monkeypatch.setenv(variable, str(tmp_path / "elsewhere"))
    assert upgrade._detect_install_method() is None
    monkeypatch.setenv(variable, str(root))
    assert upgrade._detect_install_method() == expected


# The uv receipt


@pytest.mark.parametrize(("requirement", "expected"), [
    ({"name": "codex-swap-tui", "directory": "/work/codex-swap"}, ("directory", "/work/codex-swap", False)),
    ({"name": "codex-swap-tui", "editable": "/work/codex-swap"}, ("directory", "/work/codex-swap", True)),
    ({"name": "codex-swap-tui", "git": "https://example.test/codex-swap.git"},
     ("git", "https://example.test/codex-swap.git", False)),
    ({"name": "codex-swap-tui"}, ("index", None, False)),
    ({"name": "codex-swap-tui", "specifier": ">=0.2"}, ("index", None, False)),
    ({"name": "codex-swap-tui", "url": "https://example.test/codex_swap_tui-0.2.0-py3-none-any.whl"},
     ("archive", "https://example.test/codex_swap_tui-0.2.0-py3-none-any.whl", False)),
    ({"name": "codex-swap-tui", "path": "/dl/codex_swap_tui-0.2.0.tar.gz"},
     ("archive", "/dl/codex_swap_tui-0.2.0.tar.gz", False)),
    ({"name": "Codex_Swap.TUI", "directory": "/work/codex-swap"}, ("directory", "/work/codex-swap", False)),
    ({"name": "something-else", "directory": "/work/other"}, ("unknown", None, False)),
])
def test_the_receipt_names_the_source(requirement: dict, expected: tuple) -> None:
    assert tuple(upgrade.receipt_source({"requirements": [requirement]})) == expected


@pytest.mark.parametrize("receipt", [{}, {"requirements": "codex-swap-tui"}, {"requirements": [["codex-swap-tui"]]}])
def test_a_receipt_without_usable_requirements_is_unknown(receipt: dict) -> None:
    assert upgrade.receipt_source(receipt).kind == "unknown"


def test_the_receipt_is_read_from_the_prefix(install: Install) -> None:
    assert upgrade._read_receipt() == {}, "no receipt"
    install.receipt("[tool\nrequirements = ")
    assert upgrade._read_receipt() == {}, "corrupt"
    install.receipt("tool = 3\n")
    assert upgrade._read_receipt() == {}, "not a table"
    install.receipt(directory=str(install.checkout))
    assert upgrade.receipt_source(upgrade._read_receipt()) == ("directory", str(install.checkout), False)


# The command, the exit status and the checks before it


@POSIX_FAKES
@pytest.mark.parametrize("source", ["directory", "editable", "git", "index", "no-receipt", "corrupt-receipt"])
def test_uv_reinstalls_for_every_source(capfd, install: Install, source: str) -> None:
    if source in ("directory", "editable"):
        install.receipt(**{source: str(install.checkout)})
    elif source == "git":
        install.receipt(git="https://example.test/codex-swap.git")
    elif source == "index":
        install.receipt()
    elif source == "corrupt-receipt":
        install.receipt("[tool")
    install.installed()
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (0, "")
    assert install.calls == [UV_COMMAND]
    assert out.splitlines()[0] == "fake uv ran"


@POSIX_FAKES
def test_pipx_upgrades_by_name(capfd, pipx_install: Install) -> None:
    pipx_install.installed()
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (0, "")
    assert pipx_install.calls == [PIPX_COMMAND]


@POSIX_FAKES
@pytest.mark.parametrize("key", ["directory", "editable"])
def test_a_checkout_that_is_gone_is_refused_before_anything_runs(capfd, install: Install, key: str) -> None:
    gone = install.checkout / "moved-away"
    install.receipt(**{key: str(gone)})
    install.installed(direct_url=directory_url(gone))
    code, out, err = cli(capfd, "upgrade")
    assert (code, out) == (1, "")
    assert err == (f"codex-swap was installed from {gone}, which no longer exists.\n"
                   "Run `uv tool install --force --reinstall .` from your codex-swap checkout to install it again.\n")
    assert install.calls == []


@POSIX_FAKES
def test_a_pipx_install_whose_checkout_is_gone_is_refused(capfd, pipx_install: Install) -> None:
    gone = pipx_install.checkout / "moved-away"
    pipx_install.installed(direct_url=directory_url(gone))
    code, out, err = cli(capfd, "upgrade")
    assert (code, out) == (1, "")
    assert err == (f"codex-swap was installed from {gone}, which no longer exists.\n"
                   "Run `pipx install --force .` from your codex-swap checkout to install it again.\n")
    assert pipx_install.calls == []


@POSIX_FAKES
@pytest.mark.parametrize("status", [1, 2, 3, 101])
def test_the_package_managers_failure_is_the_exit_status(capfd, install: Install, status: int) -> None:
    install.receipt(directory=str(install.checkout))
    install.installed(direct_url=directory_url(install.checkout))
    install.then(exit=status, version="9.9.9", direct_url=directory_url(install.checkout))
    code, out, err = cli(capfd, "upgrade")
    assert (code, out, err) == (status, "fake uv ran\n", "")


@POSIX_FAKES
def test_uv_missing_from_path(capfd, install: Install, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install.receipt()
    install.installed()
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    code, out, err = cli(capfd, "upgrade")
    assert (code, out) == (1, "")
    assert err == ("Detected uv install but `uv` is not on PATH. "
                   "Run the upgrade manually from a shell where it is available.\n")


def test_an_unknown_install_method_prints_the_manual_commands(capfd, monkeypatch: pytest.MonkeyPatch,
                                                              tmp_path: Path) -> None:
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("PIPX_HOME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    ran: list[Any] = []
    monkeypatch.setattr(upgrade.subprocess, "run", lambda *a, **k: ran.append(a))
    code, out, err = cli(capfd, "upgrade")
    assert (code, out, ran) == (1, "", [])
    assert err.splitlines() == [
        "Could not detect install method (looked for uv tool / pipx).",
        f"  sys.prefix:     {tmp_path / 'venv'}",
        f"  sys.executable: {sys.executable}",
        "To upgrade manually, run one of these from your codex-swap checkout:",
        "  uv tool install --force --reinstall .",
        "  pipx install --force .",
        f"  {sys.executable} -m pip install --upgrade .",
        "If you installed with `pip install -e .`, use `git pull` instead.",
    ]


@POSIX_FAKES
@pytest.mark.parametrize(("fixture", "command"), [("install", UV_COMMAND), ("pipx_install", PIPX_COMMAND)])
def test_windows_prints_the_command_instead(capfd, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
                                            fixture: str, command: list[str]) -> None:
    fake: Install = request.getfixturevalue(fixture)
    fake.installed()
    monkeypatch.setattr(upgrade, "_on_windows", lambda: True)
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (1, "")
    assert out == f"To upgrade codex-swap on Windows, run:\n  {' '.join(command)}\n"
    assert fake.calls == []


@POSIX_FAKES
def test_ctrl_c_cancels_the_upgrade(capfd, install: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    install.receipt()
    install.installed()
    real = upgrade.subprocess.run

    def interrupted(command: list[str], *args: Any, **kwargs: Any) -> Any:
        if command[0] == "uv":
            raise KeyboardInterrupt
        return real(command, *args, **kwargs)

    monkeypatch.setattr(upgrade.subprocess, "run", interrupted)
    code, out, err = cli(capfd, "upgrade")
    assert (code, out, err) == (130, "\nUpgrade cancelled\n", "")


# The before/after report


@POSIX_FAKES
@pytest.mark.parametrize("name", ["version", "version-in-a-checkout", "commit", "rebuilt", "rebuilt-metadata",
                                  "rebuilt-entry-points", "unchanged-checkout", "unchanged-scripts", "index-unchanged",
                                  "git-unchanged", "editable"])
def test_the_report_says_what_landed_on_disk(capfd, install: Install, name: str) -> None:
    checkout = str(install.checkout)
    here = directory_url(install.checkout)
    cases: dict[str, tuple[dict, dict, str]] = {
        "version": ({"version": "0.2.0"}, {"version": "0.3.0"}, "codex-swap upgraded: 0.2.0 -> 0.3.0"),
        "version-in-a-checkout": ({"direct_url": here}, {"version": "0.3.0.dev0", "direct_url": here},
                                  "codex-swap upgraded: 0.2.0.dev0 -> 0.3.0.dev0"),
        "commit": ({"version": "0.2.0", "direct_url": git_url("a" * 40)},
                   {"version": "0.2.0", "direct_url": git_url("b" * 40)},
                   "codex-swap upgraded: 0.2.0 (aaaaaaa) -> 0.2.0 (bbbbbbb)"),
        "rebuilt": ({"direct_url": here}, {"direct_url": here, "files": {"codex_swap/__init__.py": "sha256=init",
                                                                         "codex_swap/cli.py": "sha256=cli2"}},
                    f"codex-swap rebuilt from {checkout} (0.2.0.dev0)"),
        "rebuilt-metadata": ({"direct_url": here}, {"direct_url": here, "metadata_extra": "Requires-Dist: rich\n"},
                             f"codex-swap rebuilt from {checkout} (0.2.0.dev0)"),
        "rebuilt-entry-points": ({"direct_url": here, "installer": {"entry_points.txt": "[console_scripts]\ncoswap = a\n"}},
                                 {"direct_url": here, "installer": {"entry_points.txt": "[console_scripts]\ncoswap = b\n"}},
                                 f"codex-swap rebuilt from {checkout} (0.2.0.dev0)"),
        # The installer's own records (uv_cache.json holds source mtimes) are not the build.
        "unchanged-checkout": ({"direct_url": here},
                               {"direct_url": here, "installer": {"uv_cache.json": '{"timestamp": 2}', "REQUESTED": ""}},
                               f"codex-swap is unchanged: 0.2.0.dev0 (built from {checkout}; "
                               "update that checkout first)."),
        # The scripts name the interpreter, which a rebuild under another Python changes.
        "unchanged-scripts": ({"direct_url": here}, {"direct_url": here, "script": "other-python"},
                              f"codex-swap is unchanged: 0.2.0.dev0 (built from {checkout}; "
                              "update that checkout first)."),
        "index-unchanged": ({"version": "0.2.0"}, {"version": "0.2.0"}, "codex-swap is still at 0.2.0."),
        "git-unchanged": ({"version": "0.2.0", "direct_url": git_url("a" * 40)},
                          {"version": "0.2.0", "direct_url": git_url("a" * 40)}, "codex-swap is still at 0.2.0 (aaaaaaa)."),
        "editable": ({"direct_url": {"url": install.checkout.as_uri(), "dir_info": {"editable": True}}},
                     {"direct_url": {"url": install.checkout.as_uri(), "dir_info": {"editable": True}}},
                     f"codex-swap is still at 0.2.0.dev0, running from {checkout} "
                     "(an editable install: changes there apply without an upgrade)."),
    }
    before, after, message = cases[name]
    install.receipt(directory=checkout)
    install.installed(**before)
    install.then(**after)
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (0, "")
    assert out.splitlines() == ["fake uv ran", message]


@POSIX_FAKES
@pytest.mark.parametrize("broken", ["gone-after", "gone-before"])
def test_an_unreadable_install_reports_nothing_and_keeps_the_status(capfd, install: Install, broken: str,
                                                                     tmp_path: Path) -> None:
    install.receipt()
    if broken == "gone-after":
        install.installed()
        (tmp_path / "empty").mkdir()
        (install.bin / "plan.json").write_text(json.dumps({"exit": 0, "site": str(install.site),
                                                           "staged": str(tmp_path / "empty")}))
    else:
        install.then(version="0.3.0")
    code, out, err = cli(capfd, "upgrade")
    assert (code, out, err) == (0, "fake uv ran\n", "")


def test_the_identity_read_finds_the_running_install() -> None:
    from importlib.metadata import distribution
    identity = upgrade.install_identity()
    assert identity is not None and identity["version"] == distribution("codex-swap-tui").version
    assert set(identity) == {"version", "source", "directory", "editable", "build"}


@pytest.mark.parametrize(("before", "after", "expected"), [
    (None, {"version": "1"}, None),
    ({"version": "1"}, None, None),
    ({"version": "1", "directory": "/w", "build": None}, {"version": "1", "directory": "/w", "build": "x"},
     "codex-swap is still at 1."),
])
def test_the_report_stays_honest_when_a_side_is_unknown(before: dict | None, after: dict | None,
                                                        expected: str | None) -> None:
    assert upgrade.upgrade_report(before, after) == expected


@POSIX_FAKES
@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap restarts the menu bar on macOS only")
def test_the_menu_bar_hook_gets_both_builds(capfd, install: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    install.receipt()
    install.installed(version="0.2.0")
    install.then(version="0.3.0")
    seen: list[tuple] = []
    monkeypatch.setattr(upgrade, "_restart_menubar_if_rebuilt", lambda before, after: seen.append((before, after)))
    assert cli(capfd, "upgrade")[0] == 0
    assert [(b["version"], a["version"]) for b, a in seen] == [("0.2.0", "0.3.0")]


# The menu bar restart (Claude Swap's _restart_menubar_if_rebuilt), against a fake launchd


BUILD = {"version": "0.2.0", "source": None, "directory": "/work/codex-swap", "editable": False, "build": "a" * 64}
MENU_BAR = pytest.mark.skipif(sys.platform == "win32", reason="launchd's gui/<uid> target: the menu bar is macOS-only")


@pytest.fixture
def launchd(monkeypatch: pytest.MonkeyPatch) -> FakeLaunchd:
    fake = FakeLaunchd()
    monkeypatch.setattr(launch_agent, "RUNNER", fake)
    return fake


@MENU_BAR
@pytest.mark.parametrize("after", [{**BUILD, "version": "0.3.0"}, {**BUILD, "source": "3fec656deadbeef"},
                                   {**BUILD, "build": "b" * 64}], ids=["version", "commit", "checkout-rebuild"])
def test_a_changed_build_restarts_a_running_menu_bar(capfd, launchd: FakeLaunchd, after: dict) -> None:
    launchd.running(pid=88)
    upgrade._restart_menubar_if_rebuilt(BUILD, after)
    assert launchd.changes() == [["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.codexswap.menubar"]]
    assert capfd.readouterr() == (f"Menu bar restarted onto {launch_agent.describe_build(after)} (was pid 88).\n", "")


@MENU_BAR
@pytest.mark.parametrize(("before", "after"), [(BUILD, dict(BUILD)), (None, BUILD), (BUILD, None), (None, None)],
                         ids=["unchanged", "before-unknown", "after-unknown", "both-unknown"])
def test_an_unchanged_or_unknown_build_restarts_nothing(capfd, launchd: FakeLaunchd, before: dict | None,
                                                        after: dict | None) -> None:
    launchd.running(pid=88)
    upgrade._restart_menubar_if_rebuilt(before, after)
    assert launchd.calls == [] and capfd.readouterr() == ("", "")


@MENU_BAR
def test_a_quit_menu_bar_stays_quit(capfd, launchd: FakeLaunchd) -> None:
    launchd.stopped()
    upgrade._restart_menubar_if_rebuilt(BUILD, {**BUILD, "version": "0.3.0"})
    assert launchd.verbs() == ["print"] and capfd.readouterr() == ("", "")


@POSIX_FAKES
@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap restarts the menu bar on macOS only")
def test_upgrade_restarts_the_running_menu_bar(capfd, install: Install, launchd: FakeLaunchd) -> None:
    install.receipt()
    install.installed(version="0.2.0")
    install.then(version="0.3.0")
    launchd.running(pid=88)
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (0, "")
    assert re.fullmatch(r"fake uv ran\ncodex-swap upgraded: 0\.2\.0 -> 0\.3\.0\n"
                        r"Menu bar restarted onto 0\.3\.0 \(build [0-9a-f]{7}\) \(was pid 88\)\.\n", out)
    assert launchd.changes() == [["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.codexswap.menubar"]]


@POSIX_FAKES
@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap restarts the menu bar on macOS only")
def test_a_failed_menu_bar_restart_never_fails_the_upgrade(capfd, install: Install, launchd: FakeLaunchd) -> None:
    install.receipt()
    install.installed(version="0.2.0")
    install.then(version="0.3.0")
    launchd.running(pid=88)
    launchd.failures["kickstart"] = (1, "Operation not permitted\n")
    assert cli(capfd, "upgrade") == (0, "fake uv ran\ncodex-swap upgraded: 0.2.0 -> 0.3.0\nMenu bar not restarted onto the "
                                        "new build: launchctl kickstart failed (exit 1): Operation not permitted\n", "")


@POSIX_FAKES
@pytest.mark.skipif(sys.platform != "darwin", reason="Claude Swap restarts the menu bar on macOS only")
def test_an_unchanged_upgrade_leaves_the_menu_bar_alone(capfd, install: Install, launchd: FakeLaunchd) -> None:
    install.receipt()
    install.installed(version="0.2.0")
    launchd.running(pid=88)
    assert cli(capfd, "upgrade") == (0, "fake uv ran\ncodex-swap is still at 0.2.0.\n", "")
    assert launchd.calls == []


# The verb, its help and its guards


@POSIX_FAKES
def test_update_is_an_alias(capfd, install: Install) -> None:
    install.receipt()
    install.installed()
    assert cli(capfd, "update")[0] == 0
    assert cli(capfd, "--upgrade")[0] == 0, "the original flag spelling"
    assert install.calls == [UV_COMMAND, UV_COMMAND]


def test_help_lists_upgrade_and_its_alias(capfd) -> None:
    code, out, _ = cli(capfd, "help")
    assert code == 0
    assert has_line(out, r"  coswap upgrade\s+self-upgrade to latest")
    assert has_line(out, r"Aliases: ls=list  rm=remove  update=upgrade")
    lines = out.splitlines()
    assert lines.index(next(line for line in lines if line.startswith("  coswap upgrade"))) + 1 == \
        lines.index(next(line for line in lines if line.startswith("  coswap purge")))


@pytest.mark.parametrize(("argv", "message"), [
    (["upgrade", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["update", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["upgrade", "--slot", "2"], "--slot can only be used with 'add'"),
    (["upgrade", "--alias", "x"], "--alias can only be used with 'add'"),
    (["upgrade", "--account", "1"], "--account can only be used with 'export'"),
    (["upgrade", "--force"], "--force can only be used with 'import' or 'switch <num|email>'"),
    (["upgrade", "--full"], "--full can only be used with 'export'"),
    (["upgrade", "--hold", "5"], "--hold can only be used with 'import-usage'"),
    (["upgrade", "--strategy", "best"], "--strategy can only be used with bare 'switch'"),
    (["upgrade", "--yes"], "--yes can only be used with 'add', 'remove' or 'purge'"),
    (["upgrade", "2"], "unrecognized arguments: 2"),
    (["upgrade", "--list"], "argument --list: not allowed with argument --upgrade"),
])
def test_upgrade_takes_no_account_or_modifier(capfd, monkeypatch: pytest.MonkeyPatch, argv: list[str],
                                              message: str) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(upgrade, "run_self_upgrade", lambda: ran.append(1) or 0)
    code, out, err = cli(capfd, *argv)
    assert (code, out, ran) == (1, "", [])
    assert err.splitlines()[0].startswith("usage: coswap")
    assert err.splitlines()[-1] == f"coswap: error: {message}"


@POSIX_FAKES
def test_root_is_not_refused(capfd, install: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Swap's upgrade runs before its root check."""
    install.receipt()
    install.installed()
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cli_module, "running_in_container", lambda: False)
    assert cli(capfd, "list")[0] == 1, "the root guard is armed"
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (0, "") and install.calls == [UV_COMMAND]


@POSIX_FAKES
def test_a_run_session_does_not_refuse_it(capfd, install: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Swap's upgrade never reaches its session-shell refusal."""
    write_pool()
    install.receipt()
    install.installed()
    sessions.register(os.getcwd(), "fixture-identity", pid=os.getpid())
    monkeypatch.setenv(sessions.SESSION_ENV, str(os.getpid()))
    assert cli(capfd, "switch", "1")[2] == f"Error: {sessions.SESSION_SHELL}\n", "the session guard is armed"
    code, out, err = cli(capfd, "upgrade")
    assert (code, err) == (0, "") and install.calls == [UV_COMMAND]


@POSIX_FAKES
def test_upgrade_leaves_the_pool_and_codex_swaps_files_alone(capfd, install: Install,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()
    before = Path(paths.pool_path()).read_bytes()
    install.receipt(directory=str(install.checkout))
    install.installed(direct_url=directory_url(install.checkout))
    install.then(version="0.3.0", direct_url=directory_url(install.checkout))
    checks: list[int] = []
    monkeypatch.setattr(autoswitch, "recover_dead_owner", lambda **kw: checks.append(1))
    assert cli(capfd, "upgrade")[0] == 0
    assert checks == [1], "the dead-loop check still runs first"
    assert Path(paths.pool_path()).read_bytes() == before
    assert not data_paths.data_root().exists()


# How to install again with an extra, the way this copy was installed (the menu bar's hints)

GIT = "https://example.test/codex-swap.git"


def git_origin(revision: str | None = None) -> dict:
    vcs: dict[str, Any] = {"vcs": "git", "commit_id": "a" * 40}
    if revision:
        vcs["requested_revision"] = revision
    return {"url": GIT, "vcs_info": vcs}


CHECKOUT = {"url": "file:///work/codex-swap", "dir_info": {}}


@pytest.mark.parametrize(("method", "origin", "expected"), [
    ("uv", git_origin(), (f"uv tool install --force --reinstall 'codex-swap-tui[menubar] @ git+{GIT}'", False)),
    ("uv", git_origin("v0.2.0"),
     (f"uv tool install --force --reinstall 'codex-swap-tui[menubar] @ git+{GIT}@v0.2.0'", False)),
    ("pipx", git_origin(), (f"pipx install --force 'codex-swap-tui[menubar] @ git+{GIT}'", False)),
    ("uv", {}, ("uv tool install --force --reinstall 'codex-swap-tui[menubar]'", False)),
    ("pipx", {}, ("pipx install --force 'codex-swap-tui[menubar]'", False)),
    ("uv", CHECKOUT, ("uv tool install --force --reinstall '.[menubar]'", True)),
    ("pipx", CHECKOUT, ("pipx install --force '.[menubar]'", True)),
    (None, {}, ("pip install '.[menubar]'", True)),
], ids=["uv-git", "uv-git-revision", "pipx-git", "uv-index", "pipx-index", "uv-checkout", "pipx-checkout", "unknown"])
def test_the_install_command_follows_where_this_copy_came_from(method: str | None, origin: dict,
                                                               expected: tuple[str, bool]) -> None:
    assert upgrade.install_command("[menubar]", method=method, origin=origin) == expected


def test_the_install_command_reads_this_installs_direct_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrade, "_direct_url", lambda: git_origin())
    monkeypatch.setattr(upgrade, "_detect_install_method", lambda: "uv")
    assert upgrade.install_command("[menubar]", options="--managed-python") == (
        f"uv tool install --managed-python --force --reinstall 'codex-swap-tui[menubar] @ git+{GIT}'", False)
