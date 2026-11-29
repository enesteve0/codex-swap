"""The loopback router behind `codex-swap run` (Phase 2).

`start_proxy` serves Codex on 127.0.0.1 from a background thread with its own event loop,
so the launcher can run Codex as an ordinary blocking child process. It routes each request
to an eligible saved account, re-reading the shared pool every time, and only retries on
another account before any response byte has reached Codex.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

CHATGPT_BASE = "https://chatgpt.com/backend-api"


@dataclass
class ProxyHandle:
    base_url: str  # http://127.0.0.1:<port>, passed to Codex as openai_base_url
    client_key: str  # random secret; Codex may present it as a bearer token
    _stop: Callable[[], None] = field(repr=False, default=lambda: None)

    def stop(self) -> None:
        """Stop serving and join the background thread. Safe to call twice."""
        self._stop()


def start_proxy(*, upstream_base: str = CHATGPT_BASE, pool_path: str | None = None,
                codex_home: str | None = None) -> ProxyHandle:
    """Start the router and return once it is accepting connections."""
    raise NotImplementedError
