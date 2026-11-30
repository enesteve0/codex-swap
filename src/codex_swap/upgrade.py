"""`upgrade` (alias `update`): rebuild or upgrade this install through the package manager that made it.

Ported from Claude Swap's update_check.py (realiti4/claude-swap, MIT): `_detect_install_method`,
`_read_receipt`, the build identity (`install_identity`, `describe_identity`) and
`run_self_upgrade`, with its Windows branch, its manual instructions and its rule that the
before/after check is best effort and never masks the package manager's exit status.

Codex Swap has no update check: no release lookup, cache or "newer version" notice, so
`updates.check` has no effect. Differences, for a package installed from a checkout rather than
from PyPI (docs/PYTHON-PORT.md):
- uv runs `uv tool upgrade --reinstall codex-swap-tui`, which rebuilds a directory install from its
  checkout; a checkout that no longer exists is refused before anything runs. Nothing here pulls,
  fetches or otherwise contacts a remote: the user updates the checkout.
- Both sides of the before/after report are read from disk in a fresh interpreter by one
  stdlib-only script, and compare a build identity: the version, the commit of a git install, and
  for a directory install a digest of the installed files' RECORD rows, since a rebuild from a
  checkout keeps its version string.
- The menu bar step (`_restart_menubar_if_rebuilt`, macOS) compares the same identity, so a rebuild
  from a checkout restarts a running menu bar too; an identity that could not be read restarts
  nothing.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, NamedTuple

from .printer import accent, error, warning

DIST_NAME = "codex-swap-tui"

# Where the identity read looks for the installed distribution: None means the interpreter's own
# sys.path (the install that is running). Tests point it at a fixture site-packages directory.
METADATA_PATH: list[str] | None = None

COMMANDS: dict[str, list[str]] = {
    "uv": ["uv", "tool", "upgrade", "--reinstall", DIST_NAME],
    "pipx": ["pipx", "upgrade", DIST_NAME],
}

# Run from a checkout to install it again. `--reinstall` makes uv rebuild a directory whose files
# changed; a plain `uv tool install --force .` can reuse the build it cached.
_REINSTALL_HINTS = {"uv": "uv tool install --force --reinstall .", "pipx": "pipx install --force ."}

# The identity of the installed build, printed as JSON (null when the distribution is not found).
# Stdlib only and run in a fresh interpreter (-I: no PYTHONPATH, user site or working directory),
# so the before and after reads see what is on disk and share one definition. Extra arguments
# are the metadata search path. The digest covers the installed files and the METADATA and
# entry points, not the scripts (they name the interpreter) or the installer's own records
# (uv_cache.json holds source mtimes).
_IDENTITY_SCRIPT = r"""
import csv, hashlib, io, json, sys
from importlib import metadata
from urllib.parse import urlsplit
from urllib.request import url2pathname

def identity():
    options = {"name": "codex-swap-tui"}
    if len(sys.argv) > 1:
        options["path"] = sys.argv[1:]
    dist = next(iter(metadata.distributions(**options)), None)
    if dist is None:
        return None
    try:
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
    except ValueError:
        direct = {}
    direct = direct if isinstance(direct, dict) else {}
    vcs = direct.get("vcs_info")
    commit = vcs.get("commit_id") if isinstance(vcs, dict) else None
    dir_info = direct.get("dir_info")
    url = direct.get("url")
    directory = None
    if isinstance(dir_info, dict) and isinstance(url, str) and url.startswith("file:"):
        directory = url2pathname(urlsplit(url).path)
    rows = []
    for row in csv.reader(io.StringIO(dist.read_text("RECORD") or "")):
        if not row or not row[0]:
            continue
        top, _, rest = row[0].partition("/")
        if top == ".." or (top.endswith(".dist-info") and rest not in ("METADATA", "entry_points.txt")):
            continue
        rows.append(row[0] + "," + (row[1] if len(row) > 1 else ""))
    return {
        "version": dist.version,
        "source": commit if isinstance(commit, str) and commit else None,
        "directory": directory,
        "editable": bool(isinstance(dir_info, dict) and dir_info.get("editable")),
        "build": hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest() if rows else None,
    }

print(json.dumps(identity()))
"""


def _detect_install_method() -> str | None:
    """Return 'uv', 'pipx', or None if we can't tell."""
    prefix = Path(sys.prefix)
    parts = tuple(p.lower() for p in prefix.parts)
    pairs = list(zip(parts, parts[1:]))

    if ("uv", "tools") in pairs:
        return "uv"
    if ("pipx", "venvs") in pairs:
        return "pipx"

    # Env-var override: only trust if sys.prefix is actually under it.
    for env_var, name in (("UV_TOOL_DIR", "uv"), ("PIPX_HOME", "pipx")):
        root = os.environ.get(env_var)
        if root:
            try:
                if prefix.is_relative_to(Path(root)):
                    return name
            except (ValueError, OSError):
                pass
    return None


def _direct_url() -> dict[str, Any]:
    """The running install's PEP 610 ``direct_url.json`` (where uv or pipx installed it from), or
    ``{}`` for an install from a package index or when it cannot be read."""
    try:
        from importlib.metadata import PackageNotFoundError, distribution
        raw = distribution(DIST_NAME).read_text("direct_url.json")
        data = json.loads(raw) if raw else {}
    except (PackageNotFoundError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Each installer's command around the caller's options, in Claude Swap's order (uv's `--managed-python`
# before `--force`, pipx's `--python` after it).
_INSTALLERS = {"uv": ("uv tool install", "--force --reinstall"), "pipx": ("pipx install --force", "")}


def install_command(extra: str = "", *, method: str | None = None, options: str = "",
                    origin: dict[str, Any] | None = None) -> tuple[str, bool]:
    """The command that installs codex-swap again, with ``extra`` (``"[menubar]"``), the way this copy
    was installed, and whether it must run from the codex-swap checkout.

    Codex: Claude Swap installs from PyPI; Codex Swap from GitHub (``git+https://...``, optionally at a
    revision), a checkout, or a package index. ``options`` go after the installer's own (uv's
    ``--managed-python``); ``method`` defaults to this install's, ``origin`` to its direct_url.json."""
    import shlex
    method = _detect_install_method() if method is None else method
    head, tail = _INSTALLERS.get(method or "", ("pip install", ""))
    tool = " ".join(part for part in (head, options, tail) if part)
    origin = _direct_url() if origin is None else origin
    vcs = origin.get("vcs_info")
    url = origin.get("url")
    if isinstance(vcs, dict) and vcs.get("vcs") == "git" and isinstance(url, str) and url:
        revision = vcs.get("requested_revision")
        at = f"@{revision}" if isinstance(revision, str) and revision else ""
        return f"{tool} {shlex.quote(f'{DIST_NAME}{extra} @ git+{url}{at}')}", False
    if not origin and method in _INSTALLERS:
        return f"{tool} {shlex.quote(DIST_NAME + extra)}", False
    return f"{tool} '.{extra}'", True


def _read_receipt() -> dict[str, Any]:
    """The ``[tool]`` table of this install's uv tool receipt, or ``{}``."""
    try:
        with (Path(sys.prefix) / "uv-receipt.toml").open("rb") as fh:
            tool = tomllib.load(fh).get("tool", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return tool if isinstance(tool, dict) else {}


class ReceiptSource(NamedTuple):
    """Where uv installed codex-swap from: ``directory`` (a checkout, ``editable`` for ``-e``),
    ``git``, ``archive`` (a wheel or sdist by path or URL), ``index``, or ``unknown`` (no receipt,
    an unreadable one, or one that does not name the package)."""

    kind: str
    location: str | None = None
    editable: bool = False


def _normalize(name: object) -> str:
    return re.sub(r"[-_.]+", "-", name).lower() if isinstance(name, str) else ""


def receipt_source(receipt: dict[str, Any]) -> ReceiptSource:
    """Classify the receipt's requirement for codex-swap (``[tool].requirements``)."""
    requirements = receipt.get("requirements")
    if not isinstance(requirements, list):
        return ReceiptSource("unknown")
    for requirement in requirements:
        if not isinstance(requirement, dict) or _normalize(requirement.get("name")) != DIST_NAME:
            continue
        for key, kind in (("editable", "directory"), ("directory", "directory"), ("git", "git"),
                          ("url", "archive"), ("path", "archive")):
            value = requirement.get(key)
            if isinstance(value, str) and value:
                return ReceiptSource(kind, value, key == "editable")
        return ReceiptSource("index")
    return ReceiptSource("unknown")


def install_identity() -> dict | None:
    """``{"version", "source", "directory", "editable", "build"}`` of the codex-swap on disk.

    ``source`` is the VCS commit for a git install, else None (as Claude Swap's); ``directory`` the
    checkout a directory install was built from; ``build`` a digest of the installed files. Read
    in a fresh interpreter, because after an upgrade this process still has the old build's
    metadata in memory. Best effort: any failure or timeout returns None.
    """
    command = [sys.executable, "-I", "-c", _IDENTITY_SCRIPT, *(METADATA_PATH or [])]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        identity = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    return identity if isinstance(identity, dict) else None


def describe_identity(identity: dict | None) -> str:
    """``1.0.0 (3fec656)`` for a git install, ``1.0.0`` otherwise."""
    if not identity:
        return "unknown"
    source = identity.get("source")
    version = str(identity.get("version") or "unknown")
    return f"{version} ({str(source)[:7]})" if source else version


def upgrade_report(before: dict | None, after: dict | None) -> str | None:
    """What the upgrade changed, or None when either side could not be read (stay silent).

    A new version or commit is an upgrade. A directory install keeps its version across rebuilds,
    so there the build digest tells a rebuild from an unchanged checkout; an editable install runs
    from its checkout and has nothing to rebuild.
    """
    if not before or not after:
        return None
    if (before.get("version"), before.get("source")) != (after.get("version"), after.get("source")):
        return accent(f"codex-swap upgraded: {describe_identity(before)} -> {describe_identity(after)}")
    now = describe_identity(after)
    directory = after.get("directory")
    if directory and after.get("editable"):
        return (f"codex-swap is still at {now}, running from {directory} "
                "(an editable install: changes there apply without an upgrade).")
    if directory and before.get("build") and after.get("build"):
        if before["build"] != after["build"]:
            return accent(f"codex-swap rebuilt from {directory} ({now})")
        return f"codex-swap is unchanged: {now} (built from {directory}; update that checkout first)."
    return f"codex-swap is still at {now}."


def _on_windows() -> bool:
    return sys.platform == "win32"


def _restart_menubar_if_rebuilt(before: dict | None, after: dict | None) -> None:
    """Restart a RUNNING menu bar service when the upgrade changed the build (Claude Swap's).

    launchd keeps the old process until something restarts it. Only a running service is touched: a
    quit one stays quit, which is the user's choice to keep. "Changed" compares the whole identity
    (version, commit and the installed files' digest), so a git install that keeps its version
    string, and a rebuild from a checkout, count. When either side could not be read nothing is
    restarted. Other upgrade routes (``uv tool upgrade`` by hand) are covered by the next plain
    ``coswap menubar``, which compares the worker's build stamp.
    """
    if before is None or after is None or after == before:
        return
    from . import launch_agent
    from .backend import BackendError

    try:
        pid = launch_agent.service_pid()
        if pid is None:
            return
        launch_agent.kickstart(restart=True)
    except (BackendError, OSError) as exc:
        # The upgrade itself succeeded; only the restart did not.
        warning(f"Menu bar not restarted onto the new build: {exc}")
        return
    print(f"Menu bar restarted onto {launch_agent.describe_build(after)} (was pid {pid}).")


def run_self_upgrade() -> int:
    """Run the upgrade command for this install's method and report what changed.

    Returns the package manager's exit status, or 1 when the method is unknown, the checkout a
    directory install was built from is gone, the package manager is missing from PATH, or on
    Windows. After a successful run it reports the build before and after, since a package
    manager can exit 0 without changing anything (uv's "Nothing to upgrade").
    """
    method = _detect_install_method()
    cmd = COMMANDS.get(method or "")
    if method is None or cmd is None:
        error(
            "Could not detect install method (looked for uv tool / pipx).\n"
            f"  sys.prefix:     {sys.prefix}\n"
            f"  sys.executable: {sys.executable}\n"
            "To upgrade manually, run one of these from your codex-swap checkout:\n"
            f"  {_REINSTALL_HINTS['uv']}\n"
            f"  {_REINSTALL_HINTS['pipx']}\n"
            f"  {sys.executable} -m pip install --upgrade .\n"
            "If you installed with `pip install -e .`, use `git pull` instead."
        )
        return 1

    before = install_identity()
    # uv rebuilds from the directory in its receipt; pipx from the one the install came from.
    if method == "uv":
        source = receipt_source(_read_receipt())
        directory = source.location if source.kind == "directory" else None
    else:
        directory = (before or {}).get("directory")
    if directory and not os.path.isdir(directory):
        error(f"codex-swap was installed from {directory}, which no longer exists.\n"
              f"Run `{_REINSTALL_HINTS[method]}` from your codex-swap checkout to install it again.")
        return 1

    # Windows: the running coswap.exe launcher is locked, so an in-process uv/pipx upgrade fails
    # when it tries to replace the executable. coswap exits right after this, which releases the
    # lock, so the user can run the command themselves.
    if _on_windows():
        print(f"To upgrade codex-swap on Windows, run:\n  {accent(' '.join(cmd))}")
        return 1

    try:
        result = subprocess.run(cmd, check=False)
    except FileNotFoundError:
        error(
            f"Detected {method} install but `{cmd[0]}` is not on PATH. "
            "Run the upgrade manually from a shell where it is available."
        )
        return 1

    if result.returncode != 0:
        return result.returncode

    # The package manager can exit 0 without changing anything, so verify what landed on disk
    # and say so rather than trusting its wording. Best effort: a failed read stays silent.
    after = install_identity()
    report = upgrade_report(before, after)
    if report:
        print(report)

    if sys.platform == "darwin":
        _restart_menubar_if_rebuilt(before, after)
    return result.returncode
