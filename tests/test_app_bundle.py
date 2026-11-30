"""The menu bar's wrapper app (app_bundle.py), ported from Claude Swap 1.2.0's app_bundle.py.

Every bundle is built into a temporary applications directory (conftest points
app_bundle.APPLICATIONS_DIR at one, and these tests pass their own), from a fixture interpreter and
prefix, and no test execs: maybe_reexec gets a recording ``execv``. The audit hook refuses writes to
the real /Applications and ~/Applications, and any exec.
"""
from __future__ import annotations

import os
import plistlib
import stat
import sys
from pathlib import Path

import pytest

from codex_swap import app_bundle

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="the bundle is macOS's; symlinks and modes are POSIX")


class Interpreter:
    """A fixture base interpreter (bin/python3.13 and lib/libpython3.13.dylib) and an install prefix
    whose lib holds the packages."""

    def __init__(self, root: Path) -> None:
        self.base = root / "base"
        (self.base / "bin").mkdir(parents=True)
        (self.base / "lib").mkdir()
        self.python = self.base / "bin" / "python3.13"
        self.python.write_bytes(b"\xcf\xfa\xed\xfe fixture interpreter")
        self.python.chmod(0o755)
        os.utime(self.python, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        (self.base / "lib" / "libpython3.13.dylib").write_bytes(b"dylib")
        (self.base / "lib" / "python3.13").mkdir()  # the stdlib: not linked, pyvenv.cfg's home finds it
        self.prefix = root / "prefix"
        (self.prefix / "lib" / "python3.13" / "site-packages").mkdir(parents=True)


@pytest.fixture
def interpreter(tmp_path: Path) -> Interpreter:
    return Interpreter(tmp_path)


@pytest.fixture
def apps(tmp_path: Path) -> Path:
    path = tmp_path / "apps"
    path.mkdir()
    return path


@pytest.fixture
def data(tmp_path: Path) -> Path:
    path = tmp_path / "data-root"
    path.mkdir()
    return path


def build(data: Path, apps: Path, interpreter: Interpreter) -> Path:
    return app_bundle.build(data, executable=interpreter.python, prefix=interpreter.prefix, applications=apps)


@POSIX
def test_the_bundle_is_built_in_applications(data: Path, apps: Path, interpreter: Interpreter) -> None:
    python = build(data, apps, interpreter)
    contents = apps / "codex-swap Menubar.app" / "Contents"
    assert python == contents / "MacOS" / "python"
    assert plistlib.loads((contents / "Info.plist").read_bytes()) == {
        "CFBundleIdentifier": "com.codex-swap.menubar", "CFBundleName": "codex-swap", "CFBundleExecutable": "python",
        "CFBundlePackageType": "APPL", "LSUIElement": True}
    assert (contents / "pyvenv.cfg").read_text() == (f"home = {interpreter.python.resolve().parent}\n"
                                                     "include-system-site-packages = false\n")
    lib = contents / "lib"
    assert lib.is_dir() and not lib.is_symlink()
    assert {p.name: os.readlink(p) for p in lib.iterdir()} == {
        "python3.13": str(interpreter.prefix / "lib" / "python3.13"),
        "libpython3.13.dylib": str(interpreter.base.resolve() / "lib" / "libpython3.13.dylib")}
    assert python.read_bytes() == interpreter.python.read_bytes()
    assert python.stat().st_mtime_ns == interpreter.python.stat().st_mtime_ns
    assert stat.S_IMODE(python.stat().st_mode) == 0o755
    for name in ("Info.plist", "pyvenv.cfg"):
        assert stat.S_IMODE((contents / name).stat().st_mode) == 0o644
    assert not (data / "codex-swap Menubar.app").exists()


@POSIX
def test_a_rebuild_touches_only_what_changed(data: Path, apps: Path, interpreter: Interpreter) -> None:
    python = build(data, apps, interpreter)
    contents = python.parent.parent
    before = {name: (contents / name).stat().st_ino for name in ("Info.plist", "pyvenv.cfg", "MacOS/python")}
    build(data, apps, interpreter)
    assert {name: (contents / name).stat().st_ino for name in before} == before
    # A new interpreter (a managed-Python bump) replaces the copy, never writing into the running one.
    interpreter.python.write_bytes(b"\xcf\xfa\xed\xfe a newer interpreter")
    build(data, apps, interpreter)
    assert (contents / "MacOS" / "python").stat().st_ino != before["MacOS/python"]
    assert (contents / "MacOS" / "python").read_bytes().endswith(b"a newer interpreter")
    assert [p.name for p in (contents / "MacOS").iterdir()] == ["python"]


@POSIX
def test_links_that_stopped_matching_are_pruned(data: Path, apps: Path, interpreter: Interpreter) -> None:
    lib = build(data, apps, interpreter).parent.parent / "lib"
    os.rename(interpreter.prefix / "lib" / "python3.13", interpreter.prefix / "lib" / "python3.14")
    (lib / "not-a-link").write_text("kept")
    build(data, apps, interpreter)
    assert sorted(p.name for p in lib.iterdir()) == ["libpython3.13.dylib", "not-a-link", "python3.14"]


@POSIX
def test_the_earlier_lib_symlink_layout_is_replaced(data: Path, apps: Path, interpreter: Interpreter) -> None:
    contents = apps / "codex-swap Menubar.app" / "Contents"
    contents.mkdir(parents=True)
    (contents / "lib").symlink_to(interpreter.prefix / "lib")
    build(data, apps, interpreter)
    assert (contents / "lib").is_dir() and not (contents / "lib").is_symlink()
    assert (interpreter.prefix / "lib" / "python3.13").is_dir()  # the venv's own lib is untouched


@POSIX
def test_a_real_file_where_a_link_belongs_is_an_error(data: Path, apps: Path, interpreter: Interpreter) -> None:
    lib = apps / "codex-swap Menubar.app" / "Contents" / "lib"
    lib.mkdir(parents=True)
    (lib / "python3.13").write_text("not a link")
    with pytest.raises(OSError, match="exists and is not a symlink"):
        build(data, apps, interpreter)


@POSIX
@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root writes anywhere")
def test_an_unwritable_applications_folder_falls_back_to_the_data_root(data: Path, tmp_path: Path,
                                                                       interpreter: Interpreter) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    try:
        assert app_bundle.bundle_dir(data, locked) == data
        assert app_bundle.bundle_dir(data, tmp_path / "missing") == data
        python = build(data, locked, interpreter)
    finally:
        locked.chmod(0o755)
    assert python == data / "codex-swap Menubar.app" / "Contents" / "MacOS" / "python"
    assert app_bundle.bundle_path(data, tmp_path) == tmp_path / "codex-swap Menubar.app"


def test_the_default_applications_folder_is_read_at_call_time(data: Path, tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    assert app_bundle.APPLICATIONS_DIR != Path("/Applications")  # conftest's temporary one
    monkeypatch.setattr(app_bundle, "APPLICATIONS_DIR", tmp_path)
    assert app_bundle.bundle_path(data) == tmp_path / "codex-swap Menubar.app"


def test_remove_tries_both_homes(data: Path, apps: Path) -> None:
    assert app_bundle.remove(data, apps) == []
    for home in (apps, data):
        (home / "codex-swap Menubar.app" / "Contents").mkdir(parents=True)
    (apps / "claude-swap Menubar.app").mkdir()  # another tool's bundle is never ours
    assert app_bundle.remove(data, apps) == [apps / "codex-swap Menubar.app", data / "codex-swap Menubar.app"]
    assert (apps / "claude-swap Menubar.app").is_dir() and not (data / "codex-swap Menubar.app").exists()


@POSIX
def test_in_bundle_needs_our_identifier(data: Path, apps: Path, interpreter: Interpreter, tmp_path: Path) -> None:
    python = build(data, apps, interpreter)
    assert app_bundle.in_bundle(python) is True
    assert app_bundle.in_bundle(interpreter.python) is False
    other = tmp_path / "Other.app" / "Contents"
    (other / "MacOS").mkdir(parents=True)
    for info in (plistlib.dumps({"CFBundleIdentifier": "com.claude-swap.menubar"}), b"corrupt", None):
        if info is None:
            (other / "Info.plist").unlink()
        else:
            (other / "Info.plist").write_bytes(info)
        assert app_bundle.in_bundle(other / "MacOS" / "python") is False
    assert app_bundle.in_bundle(tmp_path / "Contents" / "MacOS" / "python") is False  # no .app around it


@pytest.mark.parametrize(("options", "reason"), [
    ({"platform": "linux", "environ": {}}, "not macOS"),
    ({"platform": "darwin", "environ": {"CODEX_SWAP_NO_BUNDLE": "1"}}, "CODEX_SWAP_NO_BUNDLE is set"),
    ({"platform": "darwin", "environ": {"CODEX_SWAP_NO_BUNDLE": ""}, "framework": "Python"}, "framework build of Python"),
    ({"platform": "darwin", "environ": {"CLAUDE_SWAP_NO_BUNDLE": "1"}, "framework": ""}, None),
])
def test_why_not_to_reexec(options: dict, reason: str | None, tmp_path: Path) -> None:
    assert app_bundle.reexec_reason(**options, executable=tmp_path / "python") == reason


@POSIX
def test_already_in_the_bundle_is_a_reason(data: Path, apps: Path, interpreter: Interpreter) -> None:
    python = build(data, apps, interpreter)
    assert app_bundle.reexec_reason("darwin", {}, framework="", executable=python) == "already in the bundle"


class Exec:
    def __init__(self, error: OSError | None = None) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.error = error

    def __call__(self, path: str, argv: list[str]) -> None:
        self.calls.append((path, argv))
        if self.error is not None:
            raise self.error


def reexec(data: Path, apps: Path, interpreter: Interpreter, execv: Exec, **options) -> str | None:
    return app_bundle.maybe_reexec(data, ["menubar", "--foreground"], applications=apps, executable=interpreter.python,
                                   prefix=interpreter.prefix, current=interpreter.python, platform="darwin",
                                   environ={}, framework="", execv=execv, **options)


@POSIX
def test_maybe_reexec_hops_into_the_bundle(data: Path, apps: Path, interpreter: Interpreter,
                                          monkeypatch: pytest.MonkeyPatch, capfd) -> None:
    checked: list[Path] = []
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: checked.append(python))
    execv = Exec()
    assert reexec(data, apps, interpreter, execv) is None
    python = str(apps / "codex-swap Menubar.app" / "Contents" / "MacOS" / "python")
    assert execv.calls == [(python, [python, "-m", "codex_swap", "menubar", "--foreground"])]
    assert checked == [Path(python)]
    assert capfd.readouterr() == ("", "")


@POSIX
def test_maybe_reexec_defaults_to_this_commands_arguments(data: Path, apps: Path, interpreter: Interpreter,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: None)
    monkeypatch.setattr(sys, "argv", ["/x/coswap", "menubar"])
    execv = Exec()
    app_bundle.maybe_reexec(data, applications=apps, executable=interpreter.python, prefix=interpreter.prefix,
                            current=interpreter.python, platform="darwin", environ={}, framework="", execv=execv)
    assert execv.calls[0][1][1:] == ["-m", "codex_swap", "menubar"]


@pytest.mark.parametrize(("options", "reason"), [
    ({"platform": "linux"}, "not macOS"),
    ({"environ": {"CODEX_SWAP_NO_BUNDLE": "yes"}}, "CODEX_SWAP_NO_BUNDLE is set"),
    ({"framework": "Python"}, "framework build of Python"),
])
def test_maybe_reexec_stays_put_without_building(data: Path, apps: Path, interpreter: Interpreter,
                                                 options: dict, reason: str) -> None:
    execv = Exec()
    arguments = {"platform": "darwin", "environ": {}, "framework": "", **options}
    assert app_bundle.maybe_reexec(data, [], applications=apps, executable=interpreter.python,
                                   prefix=interpreter.prefix, current=interpreter.python, execv=execv,
                                   **arguments) == reason
    assert execv.calls == [] and list(apps.iterdir()) == []


@POSIX
def test_a_bundle_that_cannot_be_built_stays_put_with_a_warning(data: Path, apps: Path, interpreter: Interpreter,
                                                                capfd) -> None:
    lib = apps / "codex-swap Menubar.app" / "Contents" / "lib"
    lib.mkdir(parents=True)
    (lib / "python3.13").write_text("not a link")
    execv = Exec()
    reason = reexec(data, apps, interpreter, execv)
    assert reason.startswith(f"could not build {apps / 'codex-swap Menubar.app'}: ") and execv.calls == []
    out, err = capfd.readouterr()
    assert out == "" and err == (f"Menu bar managers will not see this icon ({reason}); the menu bar itself works as "
                                 "before.\n")


@POSIX
def test_a_bundled_interpreter_that_cannot_start_stays_put(data: Path, apps: Path, interpreter: Interpreter,
                                                           monkeypatch: pytest.MonkeyPatch, capfd) -> None:
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: "Library not loaded: libpython3.13.dylib")
    execv = Exec()
    assert reexec(data, apps, interpreter, execv) == ("the bundled interpreter cannot start: Library not loaded: "
                                                      "libpython3.13.dylib")
    assert execv.calls == [] and "Menu bar managers will not see this icon" in capfd.readouterr().err


@POSIX
def test_an_exec_refused_stays_put(data: Path, apps: Path, interpreter: Interpreter,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: None)
    reason = reexec(data, apps, interpreter, Exec(PermissionError(13, "Permission denied")))
    assert reason.startswith("could not exec ") and reason.endswith("Permission denied")


@POSIX
@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root writes anywhere")
def test_an_unwritable_applications_folder_is_said_once(data: Path, tmp_path: Path, interpreter: Interpreter,
                                                        monkeypatch: pytest.MonkeyPatch, capfd) -> None:
    monkeypatch.setattr(app_bundle, "interpreter_error", lambda python: None)
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    try:
        reexec(data, locked, interpreter, Exec())
    finally:
        locked.chmod(0o755)
    assert capfd.readouterr().err == (f"{locked} is not writable, so the menu bar bundle lives in {data}; menu bar "
                                      "managers will hide its icon along with anything else they hide.\n")


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


@POSIX
def test_interpreter_error_reports_the_last_line(tmp_path: Path) -> None:
    assert app_bundle.interpreter_error(script(tmp_path / "ok", 'test "$2" = "import codex_swap"')) is None
    failing = script(tmp_path / "bad", 'echo "Traceback" >&2; echo "ModuleNotFoundError: codex_swap" >&2; exit 1')
    assert app_bundle.interpreter_error(failing) == "ModuleNotFoundError: codex_swap"
    assert app_bundle.interpreter_error(script(tmp_path / "quiet", "exit 6")) == "exit status 6"
    assert app_bundle.interpreter_error(script(tmp_path / "stdout", "echo only-stdout; exit 2")) == "only-stdout"
    assert "No such file" in app_bundle.interpreter_error(tmp_path / "missing")


@pytest.mark.skipif(sys.platform != "darwin", reason="the bundle's interpreter wiring is macOS's")
@pytest.mark.skipif(bool(getattr(sys, "_framework", "")), reason="a framework build never hops into the bundle")
def test_a_bundle_of_this_interpreter_imports_codex_swap(data: Path, apps: Path) -> None:
    """The real wiring: this interpreter copied under Contents/MacOS, pyvenv.cfg and the lib links."""
    python = app_bundle.build(data, prefix=Path(sys.prefix), applications=apps)
    assert app_bundle.in_bundle(python)
    assert app_bundle.interpreter_error(python) is None
