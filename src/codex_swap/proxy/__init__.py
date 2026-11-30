"""The loopback router behind `codex-swap run` (Phase 2).

`start_proxy` serves Codex on 127.0.0.1 from a background thread with its own event loop,
so the launcher can run Codex as an ordinary blocking child process. It routes each request
to an eligible saved account, re-reading the shared pool every time, and only retries on
another account before any response byte has reached Codex.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import secrets
import socket
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable

from aiohttp import web

from ..pool import paths
from . import wire
from .server import Router

CHATGPT_BASE = "https://chatgpt.com/backend-api"
STOP_TIMEOUT_S = 10.0  # every blocking job is bounded; this only guards against a stuck one

# Codex owns the terminal: the server's own log records go nowhere.
_QUIET = logging.getLogger("codex_swap.proxy")
_QUIET.addHandler(logging.NullHandler())
_QUIET.propagate = False


@dataclass
class ProxyHandle:
    base_url: str  # http://127.0.0.1:<port>, passed to Codex as openai_base_url
    client_key: str  # random secret; Codex may present it as a bearer token
    _stop: Callable[[], None] = field(repr=False, default=lambda: None)

    def stop(self) -> None:
        """Stop serving and join the background thread. Safe to call twice."""
        self._stop()


def _check_upstream(base: str) -> None:
    """Bearer tokens go wherever this names: HTTPS, or plain HTTP to a numeric loopback test server."""
    parts = urllib.parse.urlsplit(base)
    if not (parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1"))):
        raise ValueError("The router only forwards credentials over HTTPS or to a loopback test server.")


def start_proxy(*, upstream_base: str = CHATGPT_BASE, pool_path: str | None = None,
                codex_home: str | None = None, session_account: str | None = None) -> ProxyHandle:
    """Start the router and return once it is accepting connections.

    ``session_account`` (an account identity, ``model.identity``) routes every request to that account
    only, over the stored pin, and never writes the selection: upstream's ephemeral forced pin. It is
    passed here, never through the environment."""
    _check_upstream(upstream_base)
    # Resolved once, so the router never follows a later change of environment.
    router = Router(upstream_base, pool_path or paths.pool_path(), codex_home or paths.codex_home(),
                    secrets.token_urlsafe(32), session_account)
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda _loop, _context: None)
    started: concurrent.futures.Future[str] = concurrent.futures.Future()
    # An Event rather than loop.stop(): a stop that arrives while startup is still finishing
    # must not be lost.
    stopping = asyncio.Event()

    async def serve() -> None:
        runner = None
        try:
            await router.open()
            app = web.Application(client_max_size=wire.MAX_BODY_BYTES)
            app.router.add_route("*", "/{tail:.*}", router.handle)
            # Request bodies stay as sent (the router decodes them); a Codex disconnect cancels
            # the handler and with it the upstream request.
            runner = web.AppRunner(app, access_log=None, logger=_QUIET, auto_decompress=False,
                                   handler_cancellation=True, shutdown_timeout=1.0)
            await runner.setup()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            await web.SockSite(runner, sock).start()
            started.set_result(f"http://127.0.0.1:{sock.getsockname()[1]}")
            await stopping.wait()
        finally:
            if runner:
                await runner.cleanup()
            await router.close()

    def run() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(serve())
        except BaseException as error:  # noqa: BLE001 - reported to the caller
            if not started.done():
                started.set_exception(error)
        finally:
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    thread = threading.Thread(target=run, name="codex-swap-router", daemon=True)
    thread.start()
    try:
        base_url = started.result()
    except BaseException:
        thread.join()
        raise
    lock = threading.Lock()
    stopped = False

    def stop() -> None:
        nonlocal stopped
        with lock:
            if stopped:
                return
            stopped = True
        try:
            loop.call_soon_threadsafe(stopping.set)
        except RuntimeError:
            pass  # the loop already ended on its own
        thread.join(STOP_TIMEOUT_S)

    return ProxyHandle(base_url=base_url, client_key=router.client_key, _stop=stop)
