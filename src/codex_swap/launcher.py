"""`codex-swap run`: launch the official Codex through the loopback router (Phase 2).

Ports the TypeScript version's `run` and the parts of codex-multi-auth's launcher it
relied on: the argument guard and read-only resume lookup that its launcher hook added,
the argv walk from scripts/codex.js, and binary resolution from scripts/codex-bin-resolver.js.
The router runs in this process, so Codex is an ordinary blocking child with inherited stdio.

`run [account]` is Claude Swap's session mode (cli.py `_run_command` and `_run_launch`, session.py
`SessionManager.run`; realiti4/claude-swap, MIT): the named account, or the current directory's
mapped account, serves this terminal only. The router gets it as its forced pin, by identity; the
shared pool's selection and every other terminal are unaffected. Without either, the session follows
the shared pool as before. Notices go to stderr: stdout belongs to Codex.
"""
from __future__ import annotations

import contextlib
import json
import logging
import ntpath
import os
import posixpath
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import model, sessions
from .backend import BackendError
from .pool import paths, store
from .printer import accent, dimmed, muted, yellowed
from .proxy import ProxyHandle, start_proxy

GUARD = "Use Codex Swap run for local interactive sessions, resume, and fork. Other commands belong to codex."
ROUTER_OVERRIDE = ("codex-swap run sets openai_base_url, model_provider and cli_auth_credentials_store itself. "
                   "Remove those -c options, or use the official codex command directly.")
NEEDS_LOGIN = ("The managed launcher needs a file-backed ChatGPT login. "
               "Run codex login using file credential storage.")
FOREIGN_PROVIDER = "This conversation uses a different provider. Open it with the official codex command."
UNREADABLE = "Saved account storage could not be validated."
INDEX_UNREADABLE = ("Could not check which provider this conversation uses. "
                    "Try again, or open it with the official codex command.")
NOT_FOUND = ("Could not find the official Codex CLI. Install it so codex is on PATH, "
             "or set CODEX_SWAP_REAL_CODEX_BIN to its full path.")
BAD_OVERRIDE = "CODEX_SWAP_REAL_CODEX_BIN must be the full path of the official Codex CLI."
NO_NODE = "The npm Codex package needs Node.js on PATH."
NOT_STARTED = "The official Codex CLI could not start."
# Codex-specific: Claude Swap launches a disabled account, but the router fails every request for one.
DISABLED = ("Account-{slot} ({email}) is disabled, so the router would refuse every request in this session. "
            "Enable it with coswap enable {slot}, or run another account.")

_logger = logging.getLogger("codex-swap")

# Threads the codex-multi-auth router recorded under its own provider ID (RUNTIME_ROTATION_PROXY_PROVIDER_ID).
LEGACY_PROVIDER = "codex-multi-auth-runtime-proxy"
_WINDOWS = sys.platform == "win32"

# Codex's root grammar (scripts/codex.js). Options that take the next argument as their value:
_CONSUMES_NEXT = frozenset({
    "-c", "--config", "--enable", "--disable", "--listen", "--remote", "--remote-auth-token-env",
    "--ws-auth", "--ws-token-file", "--ws-token-sha256", "--ws-shared-secret-file", "--ws-issuer",
    "--ws-audience", "--ws-max-clock-skew-seconds", "--download-url", "-i", "--image", "-m", "--model",
    "--local-provider", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval", "-C", "--cd",
    "--add-dir", "--output-schema", "--color", "-o", "--output-last-message",
})
# A positional is a command only when it names one; otherwise it is the TUI's initial prompt.
# The last three are the ones the TypeScript launcher hook added for Codex 0.172.
_ROOT_COMMANDS = frozenset({
    "exec", "review", "login", "logout", "mcp", "plugin", "mcp-server", "app-server", "remote-control",
    "app", "completion", "update", "doctor", "sandbox", "debug", "apply", "resume", "archive", "delete",
    "migrate-rollouts", "unarchive", "fork", "cloud", "exec-server", "features", "help", "auth",
    "responses-api-proxy", "cloud-tasks", "execpolicy", "stdio-to-uds", "agents", "queue", "migrate-nfs-db",
})
_ALIASES = {"e": "exec", "a": "apply"}
_SESSION_COMMANDS = ("resume", "fork")
# Remote and local-model sessions bypass the router. `--account` is codex-multi-auth's own
# launcher flag, which the TypeScript adapter also refused.
_REJECTED_OPTION = re.compile(r"(?:--remote(?:-auth-token-env)?|--oss|--local-provider|--account)(?:=|\Z)")
_THREAD_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27,}", re.IGNORECASE)
# Credentials and routing overrides that must not reach Codex (the TypeScript version's backendEnv).
# The run-session guard's variable is set again only for a run with a session account.
_SCRUBBED = re.compile(
    r"OPENAI_API_KEY|OPENAI_BASE_URL|CODEX_SWAP_LAUNCH|CODEX_API_KEY|CODEX_ACCESS_TOKEN|NODE_OPTIONS"
    r"|CODEX_MULTI_AUTH_BYPASS|CODEX_MULTI_AUTH_FORCE_ACCOUNT(?:_INDEX)?"
    r"|CODEX_MULTI_AUTH_RUNTIME_PROXY_UPSTREAM_BASE_URL|CODEX_SWAP_SESSION", re.IGNORECASE)


def _skip_value(args: list[str], i: int) -> int:
    """The index of the last token option `args[i]` consumes (skipOptionValueSpan)."""
    if args[i] in ("-i", "--image"):  # Greedy: every following free token is another image.
        while i + 1 < len(args) and args[i + 1] and (args[i + 1] == "-" or not args[i + 1].startswith("-")):
            i += 1
        return i
    return i + 1 if args[i] in _CONSUMES_NEXT else i


def _positional(args: list[str], start: int = 0, *, after_separator: bool = False) -> int | None:
    """The first free token from `start`, or None at the end (findRootPositional).

    At `--` the root grammar has no more positionals (the rest is prompt text), while a
    subcommand's grammar takes the next token, so `after_separator` returns that instead.
    """
    i = start
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return i + 1 if after_separator and i + 1 < len(args) else None
        if arg.startswith("-") and arg != "-":
            i = _skip_value(args, i)
        elif arg:
            return i
        i += 1
    return None


def _command(args: list[str]) -> tuple[str, int] | None:
    """The root command and its index (findForwardedCommand). Text after `--` is prompt text."""
    i = _positional(args)
    while i is not None:
        command = _ALIASES.get(args[i], args[i])
        if command in _ROOT_COMMANDS:
            return command, i
        i = _positional(args, i + 1)
    return None


def allowed(args: list[str]) -> bool:
    """Only a local interactive session, `resume` or `fork` goes through the router."""
    found = _command(args)
    if found and found[0] not in _SESSION_COMMANDS:
        return False
    i = 0
    while i < len(args) and args[i] != "--":
        if args[i].startswith("-"):
            if _REJECTED_OPTION.match(args[i]):
                return False
            i = _skip_value(args, i)
        i += 1
    return True


_ROUTER_KEYS = re.compile(r"\s*(?:openai_base_url|model_provider|model_providers\.[^=]*|cli_auth_credentials_store)\s*=")


def overrides_router(args: list[str]) -> bool:
    """Whether a -c/--config option would replace the settings that send Codex through the router."""
    i = 0
    while i < len(args) and args[i] != "--":
        arg, value = args[i], None
        if arg in ("-c", "--config") and i + 1 < len(args):
            value, i = args[i + 1], i + 1
        elif arg.startswith(("--config=", "-c=")):
            value = arg.split("=", 1)[1]
        elif arg.startswith("-c") and not arg.startswith("--"):
            value = arg[2:]
        if value is not None and _ROUTER_KEYS.match(value):
            return True
        i += 1
    return False


def resume_provider(args: list[str]) -> str:
    """The provider of an explicitly named thread, read-only from Codex's SQLite catalog.

    "openai" unless the catalog says otherwise. Raises BackendError for a provider the
    router can't serve.
    """
    found = _command(args)
    if not found or found[0] not in _SESSION_COMMANDS or "--last" in args:
        return "openai"
    at = _positional(args, found[1] + 1, after_separator=True)  # `resume -- <id>` names a thread too.
    thread = args[at] if at is not None else ""
    if not _THREAD_ID.fullmatch(thread):
        return "openai"
    path = os.path.join(os.environ.get("CODEX_SQLITE_HOME") or paths.codex_home(), "state_5.sqlite")
    if not os.path.exists(path):
        return "openai"
    try:
        with contextlib.closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT model_provider FROM threads WHERE id=?", (thread,)).fetchone()
    except sqlite3.Error as error:
        raise BackendError(INDEX_UNREADABLE) from error
    provider = row[0] if row else None
    if not provider or provider == "openai":
        return "openai"
    if provider == LEGACY_PROVIDER:
        return provider
    raise BackendError(FOREIGN_PROVIDER)


def _fully_qualified(candidate: str, windows: bool) -> bool:
    """Absolute, and on Windows drive- or UNC-qualified: `\\bin\\codex.exe` follows the cwd's drive."""
    if windows:
        return bool(ntpath.splitdrive(candidate)[0]) and ntpath.isabs(candidate)
    return posixpath.isabs(candidate)


def codex_command(env: Mapping[str, str] = os.environ, *, windows: bool = _WINDOWS,
                  exists: Callable[[str], bool] = os.path.isfile,
                  which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """The argv prefix that runs the official Codex CLI: the override, else `codex` on PATH."""
    path = ntpath if windows else posixpath
    override = env.get("CODEX_SWAP_REAL_CODEX_BIN", "").strip()
    failure = BAD_OVERRIDE if override else NOT_FOUND
    if override and not (_fully_qualified(override, windows) and exists(override)):
        raise BackendError(BAD_OVERRIDE)
    target = override or which("codex")
    if not target:
        raise BackendError(NOT_FOUND)
    if windows and path.splitext(target)[1].lower() in ("", ".cmd", ".bat", ".ps1"):
        # npm's Windows shims can't start without a shell, which would re-quote every
        # argument. Run the package entry they point at instead.
        target = path.join(path.dirname(target), "node_modules", "@openai", "codex", "bin", "codex.js")
        if not exists(target):
            raise BackendError(failure)
    if path.splitext(target)[1].lower() in (".js", ".mjs", ".cjs"):
        node = which("node")
        if not node:
            raise BackendError(NO_NODE)
        return [node, target]
    return [target]


def codex_args(base_url: str, provider: str = "openai") -> list[str]:
    """Per-run settings: route through the router and read the checked file-backed login."""
    settings = [f'openai_base_url="{base_url}"', f'model_provider="{provider}"', 'cli_auth_credentials_store="file"']
    if provider == LEGACY_PROVIDER:
        # Threads the codex-multi-auth router started resume under its provider table.
        table = f"model_providers.{provider}"
        settings += [f'{table}.name="codex-multi-auth"', f'{table}.base_url="{base_url}"',
                     f'{table}.env_key="OPENAI_API_KEY"', f"{table}.requires_openai_auth=false",
                     f'{table}.http_headers.x-openai-actor-authorization="codex-multi-auth-local"',
                     f'{table}.wire_api="responses"']
    return ["--no-daemon", *(arg for setting in settings for arg in ("-c", setting))]


def codex_env(base: Mapping[str, str], client_key: str, session_pid: int | None = None) -> dict[str, str]:
    """Codex's environment: no inherited credentials or overrides, and no proxy for loopback.

    ``session_pid`` (a run with a session account) sets CODEX_SWAP_SESSION to the launcher's pid for
    the run-session guard; otherwise an inherited value is dropped, so a run that follows the pool,
    started inside another session's shell, is not guarded."""
    env = {name: value for name, value in base.items() if not _SCRUBBED.fullmatch(name)}
    env["OPENAI_API_KEY"] = client_key
    if session_pid is not None:
        env[sessions.SESSION_ENV] = str(session_pid)
    # Windows environment names are case-insensitive, so a second spelling would be a duplicate.
    for name in ("NO_PROXY",) if _WINDOWS else ("NO_PROXY", "no_proxy"):
        env[name] = ",".join(part for part in (env.get(name), "localhost", "127.0.0.1", "::1") if part)
    return env


def _chatgpt_login(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as handle:
            auth = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(auth, dict) or auth.get("auth_mode") != "chatgpt":
        return False
    tokens = auth.get("tokens")
    return isinstance(tokens, dict) and bool(tokens.get("access_token"))


def _ignore(signum: int, frame: object) -> None:
    pass


def _run(argv: list[str], env: dict[str, str]) -> int:
    # Ctrl-C (and Ctrl-\ on POSIX) reach the whole foreground process group. Codex owns the
    # terminal and decides what they mean; the parent keeps routing until Codex exits. A
    # Python handler, not SIG_IGN: exec resets handled signals to their defaults, while an
    # ignored one would stay ignored in Codex and every command it starts. SIGTSTP keeps its
    # default, so when Codex suspends its process group the shell sees the whole job stop.
    previous: dict[int, Any] = {}
    child: subprocess.Popen[bytes] | None = None

    def forward(signum: int, frame: object) -> None:
        # A launcher told to stop (SIGTERM, or SIGHUP when its terminal closes) passes it on, so
        # Codex isn't left running against a router that is about to disappear.
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    if threading.current_thread() is threading.main_thread():
        for name in ("SIGINT",) if _WINDOWS else ("SIGINT", "SIGQUIT"):
            number = getattr(signal, name)
            previous[number] = signal.signal(number, _ignore)
        for name in () if _WINDOWS else ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name)
            previous[number] = signal.signal(number, forward)
    try:
        try:
            child = subprocess.Popen(argv, env=env)
        except OSError as error:
            raise BackendError(NOT_STARTED) from error
        code = child.wait()
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
    return 128 - code if code < 0 else code  # Killed by a signal: report it as a shell would.


def session_account(pool: Mapping[str, Any], account: str | None, cwd: str) -> tuple[model.Row | None, str]:
    """The session account for `run` and the styled notice printed (to stderr) just before the launch.

    A named account (slot, alias or email) is resolved deterministically, as Claude Swap's
    resolve_account does: an email shared by several workspaces is an error, never a prompt. With no
    account, the nearest mapped ancestor of ``cwd`` decides; a mapping whose account has left, or no
    mapping, launches the default account (the shared pool, no session account) with Claude Swap's
    notice. A disabled account is refused (Codex-specific). Raises SelectionError or BackendError."""
    from .local import LocalBackend
    from .mappings import MappingStore
    rows = LocalBackend.with_meta(model.rows(pool["accounts"], time.time() * 1000))
    if account is not None:
        row: model.Row | None = model.select_row(rows, account)
    else:
        match = MappingStore().resolve(cwd)
        if match is None:
            return None, dimmed(f"No account mapped for {cwd} — launching the default account.")
        _, entry = match
        row = next((row for row in rows if model.key(row.ref) == entry["account"]), None)
        if row is None:
            email = entry.get("email") if isinstance(entry.get("email"), str) else "?"
            return None, yellowed(f"Mapped account {email} no longer exists — launching the default account.")
    assert row is not None
    if not row.enabled:
        raise BackendError(DISABLED.format(slot=row.slot, email=row.email))
    return row, f"{accent('Launching')} Account-{row.slot} ({row.email}) {muted('[session mode]')}"


def launch(args: list[str], *, account: str | None = None, start: Callable[..., ProxyHandle] = start_proxy) -> int:
    """Run an interactive Codex session, resume or fork through the router; return its exit code.

    ``account`` (a slot, alias or email) gives the session its own account; without it the current
    directory's mapping may, else the session follows the shared pool."""
    if not all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout)):
        raise BackendError("Managed Codex requires an interactive terminal.")
    pool_path = paths.pool_path()
    try:
        pool = store.read_pool(pool_path)
    except store.PoolUnreadable as error:
        raise BackendError(UNREADABLE) from error
    if not pool or not any(account.get("enabled") is not False for account in pool["accounts"]):
        raise BackendError("Add or enable a Codex account first.")
    home = paths.codex_home()
    if not _chatgpt_login(os.path.join(home, "auth.json")):
        raise BackendError(NEEDS_LOGIN)
    cwd = os.getcwd()
    row, notice = session_account(pool, account, cwd)
    if not allowed(args):
        print(GUARD, file=sys.stderr)
        return 2
    if overrides_router(args):
        print(ROUTER_OVERRIDE, file=sys.stderr)
        return 2
    provider = resume_provider(args)
    command = codex_command()
    identity = model.key(row.ref) if row is not None else None
    print(notice, file=sys.stderr)
    session = _register_session(cwd, identity)
    try:
        handle = start(codex_home=home, pool_path=pool_path, session_account=identity)
        try:
            return _run([*command, *codex_args(handle.base_url, provider), *args],
                        codex_env(os.environ, handle.client_key, os.getpid() if identity is not None else None))
        finally:
            handle.stop()
    finally:
        # Every way out of the launch, including Codex ending on a forwarded SIGTERM or SIGHUP.
        # A process killed outright leaves its entry for the registry's liveness check.
        if session is not None:
            sessions.unregister(session)


def _register_session(cwd: str, account: str | None) -> Path | None:
    """Record this launch, and its session account's identity, in the session registry. A failure is
    logged and does not stop Codex: the router still holds the session to its account, but `remove`,
    the auto-switch engine and the run-session guard cannot see it."""
    try:
        return sessions.register(cwd, account)
    except OSError as error:
        _logger.warning("Could not record the session (%s)", type(error).__name__)
        return None
