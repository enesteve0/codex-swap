"""The audit hook must block writes to real account storage before any test can touch it."""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from conftest import PROTECTED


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


def test_the_installed_tool_is_protected() -> None:
    tool = next(root for root in PROTECTED if root.name == "codex-swap-tui")
    probe = tool / "codex-swap-audit-probe"
    try:
        with pytest.raises(PermissionError, match="real account storage"):
            open(probe, "x").close()
    finally:
        if probe.exists():  # Only reachable if the hook failed.
            probe.unlink()


def test_a_real_package_manager_is_never_started() -> None:
    """`coswap upgrade` runs uv or pipx: a test may start only a fake under the temporary directory."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    with pytest.raises(PermissionError, match="real package manager"):
        subprocess.run(["uv", "--version"], capture_output=True, check=False)
    with pytest.raises(PermissionError, match="real package manager"):
        subprocess.run([shutil.which("uv"), "--version"], capture_output=True, check=False, env={"PATH": ""})
