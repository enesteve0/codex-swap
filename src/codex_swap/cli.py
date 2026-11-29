"""Command parsing, script output, dashboard entry and the sign-in handoff (ported from the TypeScript CLI)."""
from __future__ import annotations

import json
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from .backend import THEMES, Backend, BackendError, Snapshot
from .json_output import error_envelope, versioned
from .logging_config import setup_logging
from .model import Operation, Quota, Row, SelectionError, key, select_row

HELP = """Codex Swap

Usage
  codex-swap                          Open the terminal dashboard
  codex-swap list [--json]            List accounts and cached usage
  codex-swap status [--json]          Show selection and routing status
  codex-swap switch [slot|email]      Choose an account and pin it
  codex-swap watch                    Watch five-hour and weekly usage
  codex-swap auto [status|on]         Open or change automatic selection
  codex-swap add [slot|email]         Add a login or sign in to a saved entry again
  codex-swap enable <slot|email>      Return an account to the pool
  codex-swap disable <slot|email>     Take an account out of routing
  codex-swap remove <slot|email> --yes
  codex-swap theme [system|dark|light]
  codex-swap run [-- codex arguments] Start or resume an interactive Codex session

Every command also works as coswap, for example coswap list. Add --debug to any
command to log details to stderr as well as to the log file.

Set up the official Codex CLI first. If two accounts share an email, use the
slot shown by list. Managed selection applies to Codex routed through the pool.
"""

GENERIC_ERROR = "Codex Swap could not complete that operation. Check the local Codex setup."


class UsageError(Exception):
    pass


def _version() -> str:
    try:
        return version("codex-swap-tui")
    except PackageNotFoundError:  # Running from a source tree without an install.
        return "0+unknown"


def _usage(text: str) -> UsageError:
    return UsageError("Usage: codex-swap " + text)


def _public_row(row: Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {"slot": row.slot, "email": row.email, "workspace": row.workspace, "health": row.health, "enabled": row.enabled}


def _public_quota(quota: Quota | None) -> dict[str, Any] | None:
    """The same shape the TypeScript CLI printed: camelCase, absent fields omitted."""
    if quota is None:
        return None
    data: dict[str, Any] = {"observedAt": quota.observed_at}
    for name, window in (("fiveHour", quota.five_hour), ("weekly", quota.weekly)):
        if window is not None:
            data[name] = {"usedPercent": window.used_percent, **({"resetAtMs": window.reset_at_ms} if window.reset_at_ms is not None else {})}
    if quota.unavailable:
        data["unavailable"] = True
    return data


def _status(backend: Backend, as_json: bool, include_rows: bool) -> None:
    snapshot: Snapshot = backend.snapshot()
    if as_json:
        print(json.dumps(versioned({
            "mode": snapshot.mode, "selected": _public_row(snapshot.selected), "lastRouted": _public_row(snapshot.last_routed),
            "reason": snapshot.reason,
            "accounts": [{**(_public_row(row) or {}), "quota": _public_quota(snapshot.quotas.get(key(row.ref)))} for row in snapshot.accounts],
        }), indent=2, ensure_ascii=False))
        return
    print("Mode: " + ("Pinned" if snapshot.mode == "pinned" else "Automatic"))
    print("Selected: " + (snapshot.selected.label if snapshot.selected else "—"))
    print("Last routed: " + (snapshot.last_routed.label if snapshot.last_routed else "—"))
    if snapshot.reason:
        print(snapshot.reason)
    if include_rows:
        from .format import quota_text
        now = time.time() * 1000
        for row in snapshot.accounts:
            print(f"{row.label} · {row.health} · {quota_text(snapshot.quotas.get(key(row.ref)), now)}")
    if not snapshot.accounts:
        print("No saved accounts. Run codex-swap add.")


def _ui(backend: Backend, view: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise BackendError("The dashboard needs an interactive terminal. Use codex-swap list --json for scripts.")
    from .tui import run_dashboard
    notice = ""
    while True:
        login = run_dashboard(backend, view, notice)
        if login is None:
            return
        # Browser sign-in runs in the plain terminal, then the dashboard comes back with the result.
        try:
            notice = backend.add(login.target)
        except BackendError as error:
            notice = str(error)
        except Exception:  # noqa: BLE001 - never show raw upstream or network details
            notice = "Sign-in did not complete."
        view = "home"


def run(argv: list[str], backend: Backend) -> int | None:
    """Run one command. Returns an exit code when the command has its own (Codex's, for run)."""
    command, args = (argv[0], argv[1:]) if argv else (None, [])
    if command is None:
        return _ui(backend, "home")
    if command in ("help", "--help", "-h"):
        print(HELP, end="")
        return
    if command in ("--version", "-V"):
        print("codex-swap " + _version())
        return
    if command == "run":
        if args and args[0] != "--":
            raise _usage("run [-- codex arguments]")
        from .launcher import launch
        return launch(args[1:])
    if command in ("list", "status"):
        if len(args) > 1 or (args and args[0] != "--json"):
            raise _usage(command + " [--json]")
        return _status(backend, bool(args), command == "list")
    if command == "watch":
        if args:
            raise _usage("watch")
        return _ui(backend, "watch")
    if command == "auto":
        if not args:
            return _ui(backend, "auto")
        if len(args) != 1 or args[0] not in ("status", "on"):
            raise _usage("auto [status|on]")
        if args[0] == "status":
            return _status(backend, False, False)
        backend.change("auto", None)
        print("Automatic selection is on.")
        return
    if command == "theme":
        if not args:
            return _ui(backend, "theme")
        theme = next((t for t in THEMES if t.lower() == args[0].lower()), None)
        if theme is None or len(args) != 1:
            raise _usage("theme [system|dark|light]")
        backend.set_theme(theme)
        print("Theme saved: " + theme)
        return
    if command == "add":
        if len(args) > 1 or (args and args[0].startswith("-")):
            raise _usage("add [slot|email]")
        target = select_row(backend.snapshot().accounts, args[0]).ref if args else None
        print(backend.add(target))
        return
    if command in ("switch", "enable", "disable", "remove"):
        if command == "switch" and not args:
            return _ui(backend, "switch")
        valid = (len(args) == 2 and args[1] == "--yes") if command == "remove" else len(args) == 1
        if not args or not valid:
            raise _usage(command + " <slot|email>" + (" --yes" if command == "remove" else ""))
        target = select_row(backend.snapshot().accounts, args[0])
        operation: Operation = command  # type: ignore[assignment]
        backend.change(operation, target.ref)
        verb = {"switch": "Pinned", "enable": "Enabled", "disable": "Disabled", "remove": "Removed"}[command]
        print(f"{verb} {target.label}.")
        return
    raise UsageError("Unknown command. Run codex-swap --help.")


def split_debug(argv: list[str]) -> tuple[list[str], bool]:
    """Remove the global --debug flag. Everything after `--` belongs to Codex and is kept as is."""
    cut = argv.index("--") if "--" in argv else len(argv)
    head = [arg for arg in argv[:cut] if arg != "--debug"]
    return head + argv[cut:], len(head) != cut


def _json_mode(argv: list[str]) -> bool:
    return bool(argv) and argv[0] in ("list", "status") and "--json" in argv[1:]


def _print_error(json_mode: bool, error_type: str, message: str) -> None:
    """In JSON mode stdout stays pure JSON: the error envelope goes there instead of a stderr line."""
    if json_mode:
        print(json.dumps(error_envelope(error_type, message), indent=2, ensure_ascii=False))
    else:
        print(message, file=sys.stderr)


def main(argv: list[str] | None = None, backend: Backend | None = None) -> int:
    """Exit status: the command's own (Codex's, for run), else 0, 1 for an error, 130 for Ctrl-C."""
    argv, debug = split_debug(sys.argv[1:] if argv is None else argv)
    logger = setup_logging(debug)
    json_mode = _json_mode(argv)
    logger.debug("command: %s", argv[0] if argv else "dashboard")
    try:
        if backend is None:
            from .local import LocalBackend
            backend = LocalBackend()
        code = run(argv, backend)
        return 0 if code is None else code
    except (UsageError, BackendError, SelectionError) as error:
        logger.debug("command refused: %s", type(error).__name__)
        _print_error(json_mode, type(error).__name__, str(error))
    except KeyboardInterrupt:
        # stderr in JSON mode, so stdout stays parseable.
        print("\nOperation cancelled.", file=sys.stderr if json_mode else sys.stdout)
        return 130
    except Exception as error:  # noqa: BLE001 - upstream and system errors can carry raw data
        # Only the type: messages from system and network errors can carry paths or response text.
        logger.warning("Unexpected error: %s", type(error).__name__)
        _print_error(json_mode, "Error", GENERIC_ERROR)
    return 1
