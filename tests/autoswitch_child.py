"""Runs `coswap` in a child process for the auto-switch signal tests (test_autoswitch_cli.py).

The test's audit hook and request guard do not reach a child, so this stubs every way out of the
machine before handing over to cli.main: a usage request fails with an HTTP 500, and a token
refresh fails as a network error. The parent points HOME, CODEX_HOME, CODEX_MULTI_AUTH_DIR and
XDG_DATA_HOME at its temporary home. test_autoview.py also runs `tui` here, in a pseudo-terminal.
"""
from __future__ import annotations

import os
import sys

if os.environ.get("AUTOSWITCH_CHILD_CTTY"):
    # test_autoview.py starts `tui` in a new session on a pseudo-terminal: make it the controlling
    # terminal, so closing it sends SIGHUP as a real terminal window does.
    import fcntl
    import termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

from codex_swap import usage_store  # noqa: E402
from codex_swap.auth import refresh  # noqa: E402
from codex_swap.model import key, ref  # noqa: E402
from codex_swap.usage import FetchOutcome  # noqa: E402


def _no_usage_requests(accounts: list, *_: object, **__: object) -> dict:
    return {key(ref(row)): FetchOutcome(error="http-500") for row in accounts}


def _no_refresh(*_: object, **__: object) -> dict:
    return {"type": "failed", "reason": "network_error", "message": "token refresh is disabled in this test child"}


usage_store.fetch_outcomes = _no_usage_requests  # type: ignore[assignment]
refresh._refresh = _no_refresh  # type: ignore[assignment]

if __name__ == "__main__":
    from codex_swap.cli import main
    sys.exit(main(sys.argv[1:]))
