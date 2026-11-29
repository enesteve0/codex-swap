"""`codex-swap run`: launch the official Codex through the loopback router (Phase 2)."""
from __future__ import annotations

from typing import Callable

from .proxy import ProxyHandle, start_proxy


def launch(args: list[str], *, start: Callable[..., ProxyHandle] = start_proxy) -> int:
    """Run an interactive Codex session, resume or fork through the router; return its exit code."""
    raise NotImplementedError
