"""The audit hook must block writes to real account storage before any test can touch it."""
from __future__ import annotations

import os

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
