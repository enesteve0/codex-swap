"""macOS menu bar app for Codex Swap (``coswap menubar``): the parts phase P8a needs.

Ported from Claude Swap's menubar.py (realiti4/claude-swap, MIT): ``ensure_notification_identity``,
``MenuBarSettings`` (without ``title_scoped``: Codex's usage endpoint reports no per-model windows),
``framework_build_warning``, and the steps ``run()`` takes before AppKit (``prepare_process``: the
bundle hop, the notification identity, the worker stamp and the framework warning). These are
import-safe without rumps and tested on every platform.

The menu itself (the rumps app, the menu model, the engine thread, notifications) arrives in phase
P8b, which replaces :func:`run`. Until then ``run()`` refuses, and ``coswap menubar`` and
``--install-service`` refuse with the same message before launchd is asked anything (``APP_READY``),
so no build of this branch can hand launchd a worker that would fail at every login.

When it arrives, the menu bar with auto-switch on is a live auto-switch engine: like ``coswap auto``,
it owns the pins it writes and hands them back on every stop path (Quit, the toggle going off, a
SIGTERM from launchd's ``kickstart -k`` or ``bootout``); see AGENTS.md.
"""
from __future__ import annotations

import json
import logging
import platform
import plistlib
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from .backend import BackendError
from .fsutil import atomic_write_bytes, atomic_write_json
from .printer import warning

# P8a: the menu bar app is not built yet. P8b sets this True with its run() and removes the CLI's
# refusals that read it (cli._menubar_app_missing).
APP_READY = False
APP_NOT_BUILT = "The menu bar app is not built yet (phase P8b)"

REFRESH_CHOICES: tuple[int, ...] = (30, 60, 300)
AUTO_THRESHOLD_CHOICES: tuple[int, ...] = (80, 90, 95, 98)
TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")
NOTIFICATION_BUNDLE_ID = "com.codex-swap.menubar"
NOTIFICATION_BUNDLE_NAME = "codex-swap"

_logger = logging.getLogger("codex-swap")


def ensure_notification_identity(executable: Path | None = None, *, platform: str = sys.platform) -> Path | None:
    """Ensure rumps can resolve a bundle identifier for notifications.

    Fallback for runs outside the wrapper bundle (``codex_swap.app_bundle``), whose Info.plist
    already carries the identifier: a bare command-line interpreter has no app bundle, so rumps
    looks for an ``Info.plist`` beside it. uv/pipx reinstalls can recreate that environment; repair
    the tiny plist on every launch when needed. ``executable`` defaults to this interpreter, so
    tests always pass one.
    """
    if platform != "darwin":
        return None
    path = (executable or Path(sys.executable)).parent / "Info.plist"
    data: dict = {}
    try:
        if path.exists():
            try:
                loaded = plistlib.loads(path.read_bytes())
            except Exception:  # noqa: BLE001 - unreadable/corrupt: rebuild from scratch
                loaded = None
            if isinstance(loaded, dict):
                data = loaded
        changed = False
        if not data.get("CFBundleIdentifier"):
            data["CFBundleIdentifier"] = NOTIFICATION_BUNDLE_ID
            changed = True
        if not data.get("CFBundleName"):
            data["CFBundleName"] = NOTIFICATION_BUNDLE_NAME
            changed = True
        if changed or not path.exists():
            # Atomic: an interrupted write must not leave a half-written plist.
            atomic_write_bytes(path, plistlib.dumps(data), mode=0o644)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        _logger.warning("Could not prepare menu-bar notification identity: %s", type(exc).__name__)
        return None
    return path


@dataclass
class MenuBarSettings:
    """User-configurable menu bar display behavior, persisted as JSON (``menubar_settings.json``).

    Only display preferences and the auto-switch on/off toggle live here. Auto-switch *policy*
    (threshold, cooldown, hysteresis, ...) is core config, read and written through
    ``codex_swap.settings`` (the ``autoswitch.*`` keys), so the CLI and the menu bar share one
    source of truth.
    """

    show_account_name: bool = True
    title_pct: str = "both"  # one of TITLE_PCT_CHOICES
    refresh_interval: int = 60
    auto_switch_enabled: bool = False

    @classmethod
    def load(cls, path: Path) -> "MenuBarSettings":
        """Load settings, falling back to defaults on any problem.

        Unknown keys are ignored; a value whose type doesn't match the field default is dropped
        (that field keeps its default). A missing or unparseable file yields all-defaults. As in
        Claude Swap, nothing else is checked: a value outside the menu's choices is kept.
        """
        defaults = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in raw and isinstance(raw[f.name], type(getattr(defaults, f.name))):
                kwargs[f.name] = raw[f.name]
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write settings as pretty JSON (0600, in 0700 directories).

        Atomic, because the CLI and the running menu bar both write this file and :meth:`load` reads
        a torn write as all-defaults, which would turn auto-switch off without anyone touching the
        menu.
        """
        atomic_write_json(path, asdict(self))


# macOS 26 stopped drawing status items for processes launched through an exec trampoline, and a
# CPython *framework* build is exactly that: its ``bin/python3.x`` is a stub that posix_spawns into
# ``Python.app`` (Mac/Tools/pythonw.c). Homebrew and python.org ship framework builds; uv-managed
# and most other interpreters do not. Claude Swap measured this on macOS 26.6.2 with rumps 0.4.0:
# Homebrew 3.14.6 and 3.10.21 (framework) drew no status item, uv 3.14.7 and 3.13.15 did. The
# interpreter version is not the variable; the build is.
MIN_AFFECTED_MACOS = 26


def _macos_major(mac_ver: str | None = None) -> int | None:
    """Major version of the running macOS, or None if it cannot be read."""
    raw = platform.mac_ver()[0] if mac_ver is None else mac_ver
    head = raw.split(".")[0]
    return int(head) if head.isdigit() else None


def framework_build_warning(framework: str | None = None, install_method: str | None = None,
                            mac_ver: str | None = None) -> str | None:
    """Text to show when this interpreter cannot draw a status item.

    Returns None wherever the menu bar is known to work. Both halves of the condition matter: the
    evidence is a framework build *on macOS 26*, and framework builds draw fine on earlier releases;
    gating on the build alone would nag every Homebrew user on macOS 14 or 15, on every launch and
    in the service log on every restart.

    Nothing here can fix the incompatibility. The point is that it fails silently, with a healthy
    process and empty logs, so it is worth one line. The remedies reinstall from the codex-swap
    checkout, as Codex Swap is installed.
    """
    fw = getattr(sys, "_framework", "") if framework is None else framework
    if not fw:
        return None

    major = _macos_major(mac_ver)
    if major is None or major < MIN_AFFECTED_MACOS:
        return None

    if install_method is None:
        from .upgrade import _detect_install_method

        install_method = _detect_install_method()

    if install_method == "uv":
        remedy = "  From your codex-swap checkout: uv tool install --managed-python --force --reinstall '.[menubar]'"
    elif install_method == "pipx":
        remedy = ("  Reinstall against a non-framework interpreter, e.g. one from `uv python install 3.13`, "
                  "from your codex-swap checkout:\n"
                  "  pipx install --force --python <that python> '.[menubar]'")
    else:
        remedy = "  Reinstall against a non-framework interpreter (uv-managed ones are; Homebrew and python.org are not)."

    return ("This is a framework build of Python, which on macOS 26 has been observed not to draw the menu bar "
            "icon: the process runs and logs nothing, but no status item appears.\n" + remedy)


def prepare_process(data_dir: Path, *, applications: Path | None = None, current: Path | None = None,
                    execv: Any = None) -> str | None:
    """What ``run()`` does before AppKit is set up (Claude Swap's run, after the rumps import).

    Hop into the wrapper .app, so the status item's owner has a bundle identifier that menu bar
    managers can key on (returns only when staying in this interpreter: already bundled, opted out,
    a framework build, or the bundle could not be built, with that reason). Outside the bundle,
    make sure notifications can resolve an identity. Write this worker's pid and build, so a later
    ``coswap menubar`` or ``coswap upgrade`` can tell an instance of an old build from the installed
    one (never worth failing the start over). Then warn on stderr when this interpreter is known not
    to draw a status item: launchd sends stdout to the .log file, where it would sit in a block
    buffer, and the install output points the user at the .err file.
    """
    from . import app_bundle, launch_agent

    options: dict[str, Any] = {"applications": applications, "current": current}
    if execv is not None:
        options["execv"] = execv
    stayed = app_bundle.maybe_reexec(data_dir, **options)
    if not app_bundle.in_bundle(current):
        ensure_notification_identity(current)
    try:
        launch_agent.write_worker_stamp(data_dir)
    except OSError:
        _logger.debug("could not write the menu bar worker stamp", exc_info=True)
    text = framework_build_warning()
    if text:
        warning(text, file=sys.stderr)
    return stayed


def run(backend: Any = None) -> int:
    """Entry point for ``coswap menubar --foreground`` and launchd's worker. P8b builds the app here;
    until then it refuses before touching anything."""
    raise BackendError(APP_NOT_BUILT)
