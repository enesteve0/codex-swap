"""Runs the menu bar (menubar.run) in a child process for its signal tests (test_menubar_app.py).

The parent's audit hook, fake launchd and request guards do not reach a child, so this sets up its
own before anything runs: an audit hook that refuses every exec, spawn and subprocess and the real
rumps and PyObjC, a launchd runner and a menu bar command runner that refuse everything, no bundle
hop (prepare_process would exec into a wrapper app and write an Info.plist beside this interpreter),
a usage request that fails with an HTTP 500 and a token refresh that fails as a network error. The
parent points HOME, CODEX_HOME, CODEX_MULTI_AUTH_DIR and XDG_DATA_HOME at its temporary home, which
holds the fixture pool, the seeded usage and menubar_settings.json with auto-switch on.

The app is the fake rumps (rumps_fake.py). MENUBAR_CHILD_MAIN says what its main thread does once
the menu is up: "blocked" stays in C with SIGTERM, SIGHUP and SIGINT masked, as a main thread inside
Cocoa's run loop that never returns to Python; "python" fires the sync timer in a Python loop.
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time

GUI = {"rumps", "AppKit", "Foundation", "objc", "PyObjCTools", "Cocoa"}


def _guard(event: str, args: tuple) -> None:
    if event in ("os.exec", "os.posix_spawn", "os.spawn", "os.system", "subprocess.Popen", "os.fork"):
        raise PermissionError(f"the menu bar child refuses {event}: {args[:1]!r}")
    if event == "import" and isinstance(args[0], str) and args[0].split(".")[0] in GUI:
        raise ModuleNotFoundError(f"No module named {args[0]!r} (the child never loads the real GUI)")


sys.addaudithook(_guard)

_PARENT = os.getppid()


def _exit_with_the_parent() -> None:
    """A test run killed before its teardown (a timeout kills pytest, not its children) must not leave
    this menu bar running for hours: exit once the parent test process has gone."""
    while True:
        time.sleep(0.5)
        parent = os.getppid()
        if parent != _PARENT or parent == 1:
            os._exit(1)


threading.Thread(target=_exit_with_the_parent, name="menubar-child-parent-watch", daemon=True).start()

import rumps_fake  # noqa: E402
from codex_swap import launch_agent, menubar, usage_store  # noqa: E402
from codex_swap.auth import refresh  # noqa: E402
from codex_swap.local import LocalBackend  # noqa: E402
from codex_swap.model import key, ref  # noqa: E402
from codex_swap.usage import FetchOutcome  # noqa: E402


def _no_usage_requests(accounts: list, *_: object, **__: object) -> dict:
    return {key(ref(row)): FetchOutcome(error="http-500") for row in accounts}


def _no_refresh(*_: object, **__: object) -> dict:
    return {"type": "failed", "reason": "network_error", "message": "token refresh is disabled in this test child"}


def _refuse(argv: object, timeout: object = None) -> object:
    raise PermissionError(f"the menu bar child refuses {argv!r}")


usage_store.fetch_outcomes = _no_usage_requests  # type: ignore[assignment]
refresh._refresh = _no_refresh  # type: ignore[assignment]
launch_agent.RUNNER = _refuse  # type: ignore[assignment]
menubar.RUNNER = _refuse  # type: ignore[assignment]
menubar.prepare_process = lambda data_dir, **_: None  # type: ignore[assignment]

state = rumps_fake.FakeRumps()
rumps, appkit = rumps_fake.build(state)
sys.modules["rumps"] = rumps
sys.modules["AppKit"] = appkit


def on_run(app: object) -> None:
    print("READY", flush=True)
    if os.environ.get("MENUBAR_CHILD_MAIN") == "python":
        sync = state.timers[1]
        while not state.quit_calls:
            time.sleep(0.05)
            sync.fire()
        return
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
    threading.Event().wait()


state.on_run = on_run

if __name__ == "__main__":
    sys.exit(menubar.run(LocalBackend()))
