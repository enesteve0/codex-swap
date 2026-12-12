"""The command-line operations: list, status, switch, add, remove, enable/disable, the per-account
settings, swap/move and purge, with their messages and JSON payloads.

Ported from Claude Swap's switcher.py (realiti4/claude-swap, MIT), using the Codex equivalent where
Claude Swap relies on Claude-only internals:

- Claude Swap's active account is the live login; Codex Swap's is the selected account (the pin in
  pinned mode, else the router's Codex cursor). A switch pins the account through the pool
  transaction (``model.mutate("switch")``), so managed sessions and codex-multi-auth's router use it
  from their next request; there is no credential file to swap.
- A slot is a position in the shared pool (1..N, no gaps), so ``move a N`` trades places with the
  entry at N, and ``add --slot N`` inserts by the login write's append followed by a move.
- Usage comes from the shared usage store (``usage_store``), merged with codex-multi-auth's cached
  quota, exactly as the dashboard reads it; the plan is the one the stored reading named.

Every function takes a ``LocalBackend`` and prints, or returns a JSON payload for the CLI to print.

Inside a ``coswap run`` session that has its own account, the verbs Claude Swap guards with
``_refuse_session_shell`` (the switch family, add, remove, swap, move, alias and purge) refuse at once,
before any prompt, usage pass or browser; the backend refuses the same edits for every other surface.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

from . import data_paths, json_output, sessions, settings
from .accounts_meta import AccountMeta, normalize_alias, org_tag_shown
from .backend import BackendError, Snapshot
from .format import reset_strings, whole_percent
from .json_output import account_ref, versioned
from .local import AccountUsage, LocalBackend
from .model import AmbiguousSelection, Quota, Row, key, select_row, workspace_tag
from .pace import compute_pace
from .poll_policy import SERVE_TTL_S, account_headroom, relevant_windows
from .printer import abbreviate_path, accent, bold_accent, bolded, dimmed, muted, warning

# The pace marker on a weekly row. Claude Swap's `list` prints "(ahead of pace)"; the parity brief
# for Codex Swap's `list` asks for the dashboard rows' shorter "(ahead)" (docs/PYTHON-PORT.md).
PACE_MARKER = "(ahead)"

# Slack allowed between two accounts' reset instants before the lockstep heuristic stops calling
# them the same window: two requests read them a stagger apart, and the endpoint serialises one
# boundary with sub-second jitter.
LOCKSTEP_RESET_TOLERANCE_S = 5.0

# A plan older than this carries its age (Claude Swap: two plan TTLs of six hours).
PLAN_AGE_NOTE_S = 12 * 3600.0

# Claude Swap's email shape check for a target that is neither a slot number nor an alias.
_EMAIL = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"

FOLLOWUP = "Managed Codex sessions use the new account from their next request — no restart needed."

SENTINEL_NOTES = {
    "token-expired": "token expired — refreshed when a router next uses it, or by a live auto-switch loop; retries automatically",
    "needs-sign-in": "re-login needed — sign in again: coswap add {slot}",
    "disabled": "disabled — not read until it is enabled",
    "no-workspace": "workspace disabled or missing — sign in again: coswap add {slot}",
    "no-token": "no saved access token — sign in again: coswap add {slot}",
    "no-user": "the saved token names no user — sign in again: coswap add {slot}",
    # The usage endpoint refused the saved login (usage.AUTH_KINDS): the state, then its fix. The
    # first three stop every request until the login changes; the last is retried less often.
    "auth-revoked": "Needs sign-in — coswap add {slot}",
    "workspace-deactivated": "Workspace disabled — the server reports this workspace deactivated",
    "account-deactivated": "Account deactivated — sign in again with coswap add {slot}",
    "auth-unknown": "Login refused — retried less often; if it lasts, sign in again: coswap add {slot}",
}

ERROR_NOTES = {
    "tls-cert": ("the TLS certificate was refused — if a proxy re-signs traffic, trust its CA in the OS "
                 "certificate store or via SSL_CERT_FILE; otherwise check for a captive portal or a wrong "
                 "system clock"),
    "identity-mismatch": "the usage response named another user or workspace",
    # A live auto-switch loop's refresh of an expired account before reading its usage failed.
    "invalid_grant": "the refresh token was refused — sign in again with 'coswap add'",
    "lease-orphaned": "a refresh was interrupted — sign in again with 'coswap add'",
    "codex-login": ("this login is also Codex's own sign-in, which Codex refreshes itself; sign it in again "
                    "with 'coswap add' to give the pool its own login"),
    "lease-busy": "another process was refreshing this login; retried after a backoff",
    "refresh-failed": "the token refresh failed; retried after a backoff",
    # The usage endpoint's refusals of the saved login (usage.classify_auth).
    "auth-revoked": "the server revoked the saved login — sign in again with 'coswap add'",
    "workspace-deactivated": "the server reports the workspace deactivated",
    "account-deactivated": "the server reports the account deactivated — sign in again with 'coswap add'",
    "auth-unknown": ("the server refused the saved login — asked again after 30 minutes, 2 hours and "
                     "6 hours, then not until the login changes"),
    "http-401": "the server refused the saved login (HTTP 401)",
    "http-403": "the server refused the request (HTTP 403), possibly a network filter; retried after a backoff",
}

_HEALTH_SKIP = {"Workspace disabled": "workspace disabled", "Needs sign-in": "needs sign-in",
                "Cooling down": "cooling down"}
# A saved login the usage endpoint refused for good (usage.AUTH_STOP_KINDS) is skipped by every
# strategy, as the auto-switch engine never picks it; the reason, and whether signing in fixes it.
_REFUSAL_SKIP = {"auth-revoked": ("needs sign-in", True), "workspace-deactivated": ("workspace disabled", False),
                 "account-deactivated": ("account deactivated", True)}


def auth_note(kind: str, code: str | None, slot: int) -> str:
    """The note for a refusal of the saved login (usage.AUTH_KINDS), with the server's code when it
    named one: "Needs sign-in — coswap add 2 (token_revoked)". ``coswap list``, ``status``, the
    dashboard and the menu bar show the same words."""
    note = SENTINEL_NOTES[kind].format(slot=slot)
    return f"{note} ({code})" if code else note


# The auto-switch engine's refresh failures that leave an expired token expired until a new sign-in:
# their note says why, where the expired token's "retries automatically" would mislead.
STUCK_REFRESH_KINDS = frozenset({"invalid_grant", "lease-orphaned", "codex-login"})


def stuck_refresh(entry: Any) -> str | None:
    """The engine's refresh failure that keeps this account's expired token expired, if that is why it
    allows no request; else None. ``entry`` is a usage_store.UsageEntry."""
    if entry.sentinel == "token-expired" and entry.last_error in STUCK_REFRESH_KINDS:
        return entry.last_error
    return None


def account_note(entry: Any, slot: int) -> str | None:
    """Why an account shows no usage of its own: a sentinel's note (a credential that allows no
    request, or a refusal that stops them), or a standing refusal of the login that is still being
    retried; None when its readings speak for themselves. An expired token the engine could not
    refresh for good (STUCK_REFRESH_KINDS) shows that failure's note instead of the expired token's.
    ``entry`` is a usage_store.UsageEntry."""
    refusal = entry.auth_failure
    stuck = stuck_refresh(entry)
    if stuck is not None:
        return ERROR_NOTES[stuck]
    if entry.sentinel is not None and entry.sentinel != refusal:
        return SENTINEL_NOTES.get(entry.sentinel, entry.sentinel).format(slot=slot)
    return auth_note(refusal, entry.error_code, slot) if refusal is not None else None


def _confirmable() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _ask(prompt: str) -> str | None:
    """One answer from the terminal; None when input ends."""
    try:
        return input(prompt)
    except EOFError:
        return None


# codex-multi-auth asks this after each sign-in (lib/cli.js promptAddAnotherAccount); worded here like
# the other questions of the command line.
ADD_ANOTHER = "Add another account? [y/N] "


def add_another() -> bool:
    """Whether to sign in one more account, asked after a sign-in that saved a login when stdin and
    stdout are a terminal (never otherwise). Only y or yes is yes, and the end of input is no; Ctrl-C
    is not caught, so it ends the command (exit 130)."""
    try:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        interactive = False
    return interactive and (_ask(ADD_ANOTHER) or "").strip().lower() in ("y", "yes")


def describe(row: Row) -> str:
    return f"Account-{row.slot} ({row.email})"


def _tag(mode: str, emails: Sequence[str], row: Row) -> str:
    return f" {muted(workspace_tag(row.workspace))}" if org_tag_shown(mode, row.email, emails) else ""


def _usage_of(found: dict[str, AccountUsage], row: Row) -> AccountUsage:
    from .usage_store import UsageEntry
    return found.get(key(row.ref)) or AccountUsage(UsageEntry())


# Resolving a target


def resolve(items: list[Row], identifier: str, *, check_email: bool = False, prompt: str | None = None) -> Row | None:
    """The row a target names (slot, alias or email). With ``check_email``, a target that is neither
    a slot number nor an alias must look like an email. With ``prompt``, an email shared by several
    workspaces asks which one when a person is at the terminal (None when they decline)."""
    identifier = identifier.strip()
    if check_email and not identifier.isdigit():
        is_alias = any(row.alias and row.alias.lower() == identifier.lower() for row in items)
        if not is_alias and not re.match(_EMAIL, identifier):
            raise BackendError(f"Invalid account identifier: {identifier}")
    try:
        return select_row(items, identifier)
    except AmbiguousSelection as ambiguous:
        if prompt is None or not _confirmable():
            raise
        print(f"Multiple accounts found for '{identifier}':")
        for row in ambiguous.rows:
            print(f"  {row.slot}: {identifier} {muted(workspace_tag(row.workspace))}")
        choice = (_ask(prompt) or "").strip()
        picked = next((row for row in ambiguous.rows if choice.isdigit() and row.slot == int(choice)), None)
        if picked is None:
            print(dimmed("Cancelled"))
        return picked


# Usage lines


def _pad_row(label: str, body: str, width: int) -> str:
    return f"{label + ':':<{width}} {body}"


def _usage_rows(quota: Quota, now_ms: float) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for label, window in (("5h", quota.five_hour), ("7d", quota.weekly)):
        if window is None:
            continue
        marker = ""
        if label == "7d":
            result = compute_pace(window, fetched_at=quota.observed_at / 1000)
            marker = f"  {PACE_MARKER}" if result and result.ahead else ""
        pct = f"{whole_percent(window.used_percent):>3d}%"
        cell = reset_strings(window.reset_at_ms, now_ms) if window.reset_at_ms is not None else None
        if cell:
            countdown, clock = cell
            rows.append((label, f"{pct}   resets {clock:<12}  in {countdown}{marker}"))
        else:
            rows.append((label, f"{pct}{marker}"))
    return rows


def _age(observed_ms: float, now_ms: float) -> str:
    from .format import age_text
    return age_text(observed_ms, now_ms)


def last_seen_note(quota: Quota | None, now_ms: float) -> str | None:
    """"last seen 53% used · 12m ago" from a reading, or None."""
    headroom = account_headroom(quota)
    if quota is None or headroom is None:
        return None
    return f"last seen {100 - headroom:.0f}% used · {_age(quota.observed_at, now_ms)}"


def usage_lines(account_usage: AccountUsage, row: Row, now_s: float) -> list[str]:
    """The styled lines under one account: a state note (``account_note``: a credential that allows
    no request, or the usage endpoint's refusal of the login) with the last reading, the windows
    with their resets, or "usage unavailable" with the last failure. A reading older than three
    minutes carries its age."""
    now_ms = now_s * 1000
    entry = account_usage.entry
    shown = account_usage.display(now_s)
    readable = shown is not None and (shown.five_hour is not None or shown.weekly is not None)
    note = account_note(entry, row.slot)
    if note is not None:
        out = [dimmed(note)]
        seen = last_seen_note(shown, now_ms) if readable else None
        if seen is not None:
            out.append(f"{dimmed('└')} {muted(seen)}")
        return out
    if readable:
        assert shown is not None
        rows = _usage_rows(shown, now_ms)
        width = max(len(label) for label, _ in rows) + 1
        lines = [_pad_row(label, body, width) for label, body in rows]
        if (now_ms - shown.observed_at) / 1000 > SERVE_TTL_S:
            lines[-1] += f" · {_age(shown.observed_at, now_ms)}"
        return [f"{dimmed('└' if j == len(lines) - 1 else '├')} {muted(line)}" for j, line in enumerate(lines)]
    detail = "usage unavailable"
    if entry.last_error:
        detail += f" ({ERROR_NOTES.get(entry.last_error, entry.last_error)})"
    return [dimmed(detail)]


def _plan_marker(account_usage: AccountUsage, now_s: float) -> str:
    entry = account_usage.entry
    label = json_output.plan_label(entry.plan_type)
    if not label or entry.fetched_at is None:
        return ""
    marker = f" {muted('·')} {muted(label)}"
    if now_s - entry.fetched_at >= PLAN_AGE_NOTE_S:
        marker += f" {dimmed('(' + _age(entry.fetched_at * 1000, now_s * 1000) + ')')}"
    return marker


# Warnings


def duplicate_warnings(backend: LocalBackend) -> list[str]:
    out = []
    for item in backend.duplicate_logins():
        if item.kind == "credential":
            out.append(f"Account-{item.first} and Account-{item.second} hold the same credential ({item.email}) — "
                       "one entry's login was overwritten. Sign in with the missing account and re-add it: "
                       "coswap add --slot N")
        else:
            out.append(f"Account-{item.first} and Account-{item.second} both authenticate as {item.email} — "
                       "remove or re-login one of them.")
    return out


def lockstep_warnings(items: list[Row], decisions: dict[str, Quota | str | None]) -> list[str]:
    """Heuristic: accounts whose usage moves in perfect lockstep (the same 5h and 7d percentages,
    resets within LOCKSTEP_RESET_TOLERANCE_S), which may be the same account saved twice. Only
    accounts reporting both windows with their resets are compared. Claude Swap's idle windows carry
    no reset, so two unused accounts are never compared; nothing guarantees that of the Codex
    endpoint (an unused window may report a rolling reset), so an account at 0% in both windows is
    left out too."""
    compared: list[tuple[int, float, float, float, float]] = []
    out: list[str] = []
    for row in items:
        value = decisions.get(key(row.ref))
        if not isinstance(value, Quota) or value.five_hour is None or value.weekly is None:
            continue
        if value.five_hour.reset_at_ms is None or value.weekly.reset_at_ms is None:
            continue
        if value.five_hour.used_percent == 0 and value.weekly.used_percent == 0:
            continue
        compared.append((row.slot, value.five_hour.used_percent, value.five_hour.reset_at_ms / 1000,
                         value.weekly.used_percent, value.weekly.reset_at_ms / 1000))
    for i, (slot, h5, h5_ts, d7, d7_ts) in enumerate(compared):
        for other, o_h5, o_h5_ts, o_d7, o_d7_ts in compared[:i]:
            if (h5 == o_h5 and d7 == o_d7 and abs(h5_ts - o_h5_ts) <= LOCKSTEP_RESET_TOLERANCE_S
                    and abs(d7_ts - o_d7_ts) <= LOCKSTEP_RESET_TOLERANCE_S):
                out.append(f"Account-{other} and Account-{slot} report identical usage and matching reset times — "
                           "they may be the same account. If it persists, sign in with the missing account and "
                           "re-add it: coswap add --slot N")
                break
    return out


# list


def _public_row(row: Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {"slot": row.slot, "email": row.email, "workspace": row.workspace, "health": row.health,
            "enabled": row.enabled}


def _public_quota(quota: Quota | None) -> dict[str, Any] | None:
    """The original shape (camelCase, absent fields omitted), kept for existing scripts."""
    if quota is None:
        return None
    data: dict[str, Any] = {"observedAt": quota.observed_at}
    for name, window in (("fiveHour", quota.five_hour), ("weekly", quota.weekly)):
        if window is not None:
            data[name] = {"usedPercent": window.used_percent,
                          **({"resetAtMs": window.reset_at_ms} if window.reset_at_ms is not None else {})}
    if quota.unavailable:
        data["unavailable"] = True
    return data


def _usage_json(account_usage: AccountUsage, now_s: float) -> dict[str, Any]:
    """Claude Swap's usage fields: decision-grade ``usage`` (null once too old to act on), with the
    last reading, the failure kind and the retry time beside a null one."""
    entry = account_usage.entry
    now_ms = now_s * 1000
    value, observed = account_usage.decision(now_s)
    status, usage = json_output.usage_fields(value, observed, now_ms)
    out: dict[str, Any] = {"usageStatus": status, "usage": usage}
    if usage is not None:
        out.update(json_output.usage_freshness_fields(observed, now_s - observed if observed is not None else None))
    else:
        out.update(json_output.last_good_usage_fields(entry.last_good, entry.fetched_at, entry.age_s, now_ms))
        out.update(json_output.usage_failure_fields(status, entry.last_error,
                                                    entry.backoff_until if entry.in_backoff(now_s) else None,
                                                    entry.error_code))
    return out


def _account_json(row: Row, account_usage: AccountUsage, meta: AccountMeta, active: bool, now_s: float) -> dict:
    out: dict[str, Any] = {**(_public_row(row) or {}), "quota": _public_quota(account_usage.display(now_s)),
                           "number": row.slot, "active": active}
    # Additive: the server-side ids, which `import-usage` on another machine matches on (Claude Swap's
    # organizationUuid), never this machine's record id.
    if row.account_id:
        out["accountId"] = row.account_id
    if row.ref.workspace:
        out["workspaceId"] = row.ref.workspace
    if row.alias:
        out["alias"] = row.alias
    if not row.enabled:
        out["disabled"] = True
    if meta.policy.threshold is not None:
        out["threshold"] = meta.policy.threshold
    entry = account_usage.entry
    if entry.plan_type and entry.fetched_at is not None:
        out["plan"] = json_output.plan_fields(entry.plan_type, entry.fetched_at)
    out.update(_usage_json(account_usage, now_s))
    return out


def _base_payload(snapshot: Snapshot) -> dict[str, Any]:
    return {"mode": snapshot.mode, "selected": _public_row(snapshot.selected),
            "lastRouted": _public_row(snapshot.last_routed), "reason": snapshot.reason}


def list_accounts(backend: LocalBackend, *, as_json: bool = False) -> dict | None:
    snapshot = backend.snapshot()
    items = snapshot.accounts
    if not items:
        if as_json:
            return versioned({**_base_payload(snapshot), "activeAccountNumber": None, "accounts": []})
        print(dimmed("No accounts are managed yet."))
        print(dimmed("Run coswap add to sign in with a ChatGPT account."))
        return None
    found = backend.account_usage()
    meta = backend.metadata(items)
    now = time.time()
    active = snapshot.selected
    decisions = {key(row.ref): _usage_of(found, row).decision(now)[0] for row in items}
    if as_json:
        payload = versioned({
            **_base_payload(snapshot),
            "activeAccountNumber": active.slot if active else None,
            "accounts": [_account_json(row, _usage_of(found, row), meta[key(row.ref)],
                                       active is not None and row.ref == active.ref, now) for row in items],
        })
        duplicates = duplicate_warnings(backend)
        if duplicates:
            payload["duplicateAccountWarnings"] = duplicates
        lockstep = lockstep_warnings(items, decisions)
        if lockstep:
            payload["lockstepUsageWarnings"] = lockstep
        return payload

    tag_mode = settings.load_ui_settings().org_tag
    emails = [row.email for row in items]
    print(bolded("Accounts:"))
    for i, row in enumerate(items):
        account_usage = _usage_of(found, row)
        label = f"{accent(row.alias)} ({row.email})" if row.alias else row.email
        markers = ""
        if active is not None and row.ref == active.ref:
            markers += f" {bold_accent('(active)')}"
        if not row.enabled:
            markers += f" {muted('(disabled)')}"
        markers += _plan_marker(account_usage, now)
        print(f"  {row.slot}: {label}{_tag(tag_mode, emails, row)}{markers}")
        for line in usage_lines(account_usage, row, now):
            print(f"     {line}")
        if i < len(items) - 1:
            print()

    duplicates = duplicate_warnings(backend)
    lockstep = lockstep_warnings(items, decisions)
    if duplicates or lockstep:
        print()
        for message in duplicates + lockstep:
            warning(message)

    _print_running_sessions(items)
    return None


def session_label(account: object, items: list[Row]) -> str:
    """What a running session routes to: ``coswap run`` alone when it follows the shared pool, else its
    session account by its current slot (``coswap run → Account-2 (email)``)."""
    if not isinstance(account, str) or not account:
        return "coswap run"
    row = next((row for row in items if key(row.ref) == account), None)
    return f"coswap run → {describe(row)}" if row else "coswap run → (account removed)"


def _print_running_sessions(items: list[Row]) -> None:
    """Claude Swap's "Running instances" lines from the session registry, grouped by what they run and
    where (its entrypoint label and folder); the label names each session's account (a Codex
    extension: Claude Swap's own sessions carry no account)."""
    try:
        live = sessions.live_sessions()
    except Exception:  # noqa: BLE001 - a listing never fails over the registry
        return
    if not live:
        return
    groups: dict[tuple[str, str], int] = {}
    for session in live:
        cwd = session.get("cwd")
        folder = abbreviate_path(cwd) if isinstance(cwd, str) and cwd else "?"
        group = (session_label(session.get("account"), items), folder)
        groups[group] = groups.get(group, 0) + 1
    print()
    print(bolded("Running instances:"))
    for (label, folder), count in groups.items():
        sessions_text = f"{count} session{'s' if count > 1 else ''}"
        print(f"  {dimmed('●')} {muted(label)}   {muted(folder)}  {dimmed(f'({sessions_text})')}")


# status


def status(backend: LocalBackend, *, as_json: bool = False) -> dict | None:
    snapshot = backend.snapshot()
    items = snapshot.accounts
    active = snapshot.selected
    found = backend.account_usage(only={key(active.ref)} if active else set()) if items else {}
    now = time.time()
    if as_json:
        payload = versioned({
            **_base_payload(snapshot),
            "accounts": [{**(_public_row(row) or {}), "quota": _public_quota(_usage_of(found, row).display(now))}
                         for row in items],
        })
        if active is None:
            payload["active"] = None
        else:
            body: dict[str, Any] = {"number": active.slot, "email": active.email, "workspace": active.workspace,
                                    "managed": True}
            if active.alias:
                body["alias"] = active.alias
            body.update(_usage_json(_usage_of(found, active), now))
            payload["active"] = body
            payload["totalManagedAccounts"] = len(items)
        return payload

    if active is None:
        print(f"{bolded('Status:')} {dimmed('No selected account' if items else 'No saved accounts')}")
        if not items:
            print(dimmed("Run coswap add to sign in with a ChatGPT account."))
        return None
    tag = _tag(settings.load_ui_settings().org_tag, [row.email for row in items], active)
    print(f"{bolded('Status:')} {accent(f'Account-{active.slot}')} ({active.email}{tag})")
    print(f"  {dimmed('Mode: ' + ('Pinned' if snapshot.mode == 'pinned' else 'Automatic'))}")
    if snapshot.last_routed is not None:
        print(f"  {dimmed(f'Last routed: {describe(snapshot.last_routed)}')}")
    if snapshot.reason:
        print(f"  {dimmed(snapshot.reason)}")
    print(f"  {dimmed(f'Total managed accounts: {len(items)}')}")
    for line in usage_lines(_usage_of(found, active), active, now):
        print(f"  {line}")
    return None


def auto_status(backend: LocalBackend) -> None:
    """`coswap auto status` (Codex-only): mode, selection, the last routed account, and whether a live
    auto-switch loop is running and owns the pin."""
    from .autoswitch import engine_status
    from .pool import store
    snapshot = backend.snapshot()
    print("Mode: " + ("Pinned" if snapshot.mode == "pinned" else "Automatic"))
    print("Selected: " + (snapshot.selected.label if snapshot.selected else "—"))
    print("Last routed: " + (snapshot.last_routed.label if snapshot.last_routed else "—"))
    try:
        engine = engine_status(pool=store.read_pool())
    except store.PoolUnreadable:
        engine = engine_status()
    if not engine.running:
        print("Auto-switch loop: not running")
    else:
        print(f"Auto-switch loop: running (pid {engine.pid})")
        owned = next((row for row in snapshot.accounts if key(row.ref) == engine.pinned_account), None)
        if owned is None:
            print("Loop's pin: none")
        elif engine.restores_automatic:
            print(f"Loop's pin: {owned.label} (automatic selection returns when the loop stops)")
        else:
            print(f"Loop's pin: {owned.label} (stays pinned when the loop stops: you had pinned before)")
    if snapshot.reason:
        print(snapshot.reason)
    if not snapshot.accounts:
        print("No saved accounts. Run coswap add.")


# switch


def _result(*, switched: bool, from_ref: dict | None, to_ref: dict | None, strategy: str, reason: str,
            message: str, warnings: list[str]) -> dict:
    return versioned({"switched": switched, "from": from_ref, "to": to_ref if to_ref is not None else from_ref,
                      "strategy": strategy, "reason": reason, "message": message, "warnings": warnings})


def _noop(strategy: str, reason: str, message: str, current: Row | None, warnings: list[str]) -> dict:
    ref = account_ref(current.slot, current.email) if current else None
    return _result(switched=False, from_ref=ref, to_ref=ref, strategy=strategy, reason=reason, message=message,
                   warnings=warnings)


def _after_switch(backend: LocalBackend, target: Row, verb: str = "Switched to") -> None:
    """Claude Swap's post-switch display: the line, the fresh listing, the follow-up note."""
    print(f"{accent(verb)} {describe(target)}")
    try:
        list_accounts(backend)
    except Exception:  # noqa: BLE001 - the switch has committed; only the display failed
        print(dimmed("  (usage display unavailable — run `coswap list` to retry)"))
    print()
    print(dimmed(FOLLOWUP))
    print()


def _refusal(decisions: dict[str, Quota | str | None], row: Row) -> str | None:
    """The row's decision value when it is a definitive refusal of its saved login, else None."""
    value = decisions.get(key(row.ref))
    return value if isinstance(value, str) and value in _REFUSAL_SKIP else None


def select_best(items: list[Row], current: Row | None,
                decisions: dict[str, Quota | str | None]) -> tuple[Row | None, str]:
    """The ``best`` strategy's target relative to the current account (Claude Swap's
    _select_best_switchable): only a switch it can prove lands on strictly more headroom.

    Returns (row, "") to switch, or (None, note) with note one of "none", "current-unavailable",
    "no-comparison", "incomplete-comparison", "stay" and "exhausted". Ties stay put; among equal
    candidates the earliest slot wins. A login the usage endpoint refused for good is no candidate.
    """
    others = [row for row in items if (current is None or row.ref != current.ref)
              and row.enabled and row.health == "Ready" and _refusal(decisions, row) is None]
    if not others:
        return None, "none"

    def headroom(row: Row) -> float | None:
        value = decisions.get(key(row.ref))
        return account_headroom(value) if isinstance(value, Quota) else None

    current_headroom = headroom(current) if current is not None else None
    if current_headroom is None:
        return None, "current-unavailable"
    scored = [(headroom(row), row) for row in others]
    known = [(h, row) for h, row in scored if h is not None]
    if not known:
        return None, "no-comparison"
    best_headroom, best_row = max(known, key=lambda item: item[0])  # max() keeps the first maximum.
    if best_headroom > current_headroom:
        return best_row, ""
    if any(h is None for h, _ in scored):
        return None, "incomplete-comparison"
    if current_headroom <= 0:
        return None, "exhausted"
    return None, "stay"


# Why `best` stays put: (JSON reason, message, the hint the command line adds).
_BEST_NOTES = {
    "current-unavailable": ("usage-unavailable", "Current account usage is unavailable — staying on Account-{n}.",
                            " Run coswap switch to rotate."),
    "no-comparison": ("usage-unavailable", "No other account has usage data to compare — staying on Account-{n}.",
                      " Run coswap switch to rotate."),
    "incomplete-comparison": ("usage-unavailable", "No account with known usage has more remaining quota; some usage "
                              "is unavailable — staying on Account-{n}.", ""),
    "stay": ("already-best", "Already on the account with the most remaining quota (Account-{n}).", ""),
    "exhausted": ("candidates-exhausted", "All accounts are at their 5h/7d limit — staying on Account-{n}.", ""),
}
ONLY_ONE = "Only one account is managed. Add more accounts to switch between."
NO_TARGET = "No other accounts are ready to switch to."


def best_pick(backend: Any) -> tuple[Row | None, str]:
    """`switch --strategy best`'s choice without printing or writing, for the dashboard's Best pick
    (Claude Swap's SwitchScreen ``b``): ``(target, "")``, or ``(None, message)`` with the message the
    command's JSON result carries. The caller pins the target as a manual switch."""
    snapshot = backend.snapshot()
    items = snapshot.accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    current = snapshot.selected
    if len(items) < 2:
        return None, ONLY_ONE
    target, note = select_best(items, current, backend.switch_decisions(items))
    if target is not None:
        return target, ""
    if note in _BEST_NOTES:
        return None, _BEST_NOTES[note][1].format(n=current.slot if current else "?")
    return None, NO_TARGET  # "none": rotation would find no target either.


def switch(backend: LocalBackend, *, strategy: str | None = None, as_json: bool = False) -> dict | None:
    """Bare `switch`: rotate to the next usable account, or pick by usage with ``--strategy``."""
    sessions.refuse_session_shell()
    strategy_label = strategy if strategy in ("best", "next-available") else "rotation"
    warnings: list[str] = []
    snapshot = backend.snapshot()
    items = snapshot.accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    current = snapshot.selected
    if len(items) < 2:
        message = ONLY_ONE
        if as_json:
            return _noop(strategy_label, "only-one-account", message, current, warnings)
        print(dimmed(message))
        return None
    n = current.slot if current else "?"
    # Bare rotation asks for no usage, but reads the store (no request) for logins it must skip.
    decisions = backend.switch_decisions(items, store_only=strategy is None)

    if strategy == "best":
        target, note = select_best(items, current, decisions)
        if target is not None:
            return _perform(backend, target, current, strategy_label, warnings, as_json)
        if note in _BEST_NOTES:
            reason, text, hint = _BEST_NOTES[note]
            message = text.format(n=n)
            if as_json:
                return _noop(strategy_label, reason, message, current, warnings)
            if note == "stay":
                print(f"{accent('Already on the account with the most remaining quota')} (Account-{n}).")
            elif note == "exhausted":
                warning(message)
            else:
                print(dimmed(message + hint))
            return None
        # note == "none": fall through; rotation reports the lack of targets.

    order = items if current is None else [items[(current.slot - 1 + offset) % len(items)]
                                           for offset in range(1, len(items))]
    target = None
    exhausted: list[Row] = []
    for candidate in order:
        reason = "disabled" if not candidate.enabled else _HEALTH_SKIP.get(candidate.health)
        sign_in = candidate.health == "Needs sign-in"
        refusal = _refusal(decisions, candidate) if reason is None else None
        if refusal is not None:
            reason, sign_in = _REFUSAL_SKIP[refusal]
        if reason is not None:
            hint = f", sign in again with coswap add {candidate.slot}" if sign_in else ""
            if as_json:
                warnings.append(f"Skipped Account-{candidate.slot} ({reason})")
            else:
                print(f"{accent('Skipping')} Account-{candidate.slot} ({reason}{hint})")
            continue
        if strategy == "next-available":
            value = decisions.get(key(candidate.ref))
            headroom = account_headroom(value) if isinstance(value, Quota) else None
            if headroom is not None and headroom <= 0:
                exhausted.append(candidate)
                at = [label for label, pct, _ in relevant_windows(value if isinstance(value, Quota) else None)
                      if pct >= 100.0]
                label = "/".join(at) if at else "5h/7d"
                if as_json:
                    warnings.append(f"Skipped Account-{candidate.slot} (at {label} limit)")
                else:
                    print(f"{accent('Skipping')} Account-{candidate.slot} (at {label} limit)")
                continue
        target = candidate
        break

    if target is None and exhausted:
        message = f"All other accounts are at their 5h/7d limit — staying on Account-{n}."
        if as_json:
            return _noop(strategy_label, "candidates-exhausted", message, current, warnings)
        warning(message)
        return None
    if target is None:
        message = NO_TARGET
        if as_json:
            return _noop(strategy_label, "no-valid-target", message, current, warnings)
        print(dimmed(message + "\nSign in again to a skipped account with: coswap add <number>"))
        return None
    return _perform(backend, target, current, strategy_label, warnings, as_json)


def _perform(backend: LocalBackend, target: Row, current: Row | None, strategy: str, warnings: list[str],
             as_json: bool) -> dict | None:
    backend.change("switch", target.ref)
    if as_json:
        from_ref = account_ref(current.slot, current.email) if current else None
        to_ref = account_ref(target.slot, target.email)
        switched = current is None or current.ref != target.ref
        return _result(switched=switched, from_ref=from_ref, to_ref=to_ref, strategy=strategy,
                       reason="switched" if switched else "already-active",
                       message=f"{'Switched to' if switched else 'Already on'} {describe(target)}", warnings=warnings)
    _after_switch(backend, target)
    return None


def switch_to(backend: LocalBackend, identifier: str, *, force: bool = False, as_json: bool = False) -> dict | None:
    """`switch <num|email|alias>`: pin that account. Ready is required; ``--force`` pins again an
    account that is already pinned (clearing its rate-limit markers for a fresh attempt)."""
    sessions.refuse_session_shell()
    snapshot = backend.snapshot()
    if not snapshot.accounts:
        raise BackendError("No accounts are managed yet")
    target = resolve(snapshot.accounts, identifier, check_email=True,
                     prompt=None if as_json else "Enter account number to switch to: ")
    if target is None:
        return None
    current = snapshot.selected
    pinned_here = snapshot.mode == "pinned" and current is not None and current.ref == target.ref
    ref = account_ref(target.slot, target.email)
    if pinned_here and not force:
        message = f"Already on {describe(target)}"
        if as_json:
            return _noop("direct", "already-active", message, target, [])
        print(f"{accent('Already on')} {describe(target)}")
        print(dimmed("To pin it again and clear its rate-limit markers, run: "
                     f"coswap switch {target.slot} --force"))
        return None
    backend.change("switch", target.ref)
    same = current is not None and current.ref == target.ref
    if as_json:
        from_ref = account_ref(current.slot, current.email) if current else None
        if not same:
            reason, message = "switched", f"Switched to {describe(target)}"
        elif pinned_here:
            reason, message = "activated", f"Activated {describe(target)} again"
        else:
            reason, message = "pinned", f"Pinned {describe(target)}"
        return _result(switched=not same, from_ref=from_ref, to_ref=ref, strategy="direct", reason=reason,
                       message=message, warnings=[])
    if pinned_here:
        print(f"{accent('Activated')} {describe(target)}")
        print()
        print(dimmed(FOLLOWUP))
        print()
        return None
    _after_switch(backend, target, "Switched to" if not same else "Pinned")
    return None


# add


def add_account(backend: LocalBackend, identifier: str | None, *, slot: int | None = None,
                alias: str | None = None, assume_yes: bool = False) -> bool:
    """Browser sign-in for a new account, or again for a saved one, then the slot and alias. Returns
    whether the sign-in saved a login (False when it was cancelled).

    Claude Swap's add_account with Codex's browser sign-in: the target slot and the alias are checked
    before the browser opens, and the alias again inside the login's pool transaction (so a conflict
    saves nothing). ``--slot N`` then moves the entry to N; if N holds another account, it asks
    before removing that account (``--yes`` skips; no terminal refuses). An occupant that a ``coswap
    run`` session holds is refused before the browser opens.
    """
    sessions.refuse_session_shell()
    snapshot = backend.snapshot()
    items = snapshot.accounts
    target = select_row(items, identifier).ref if identifier else None
    normalized = None
    if alias is not None:
        try:
            normalized = normalize_alias(alias)
        except ValueError as error:
            raise BackendError(str(error)) from error
        holder = backend.alias_holder(normalized, items)
        if holder is not None and target is not None and holder.ref != target and holder.slot != slot:
            raise BackendError(f"Alias '{normalized}' is already used by account {holder.slot}")
    if slot is not None:
        if slot < 1:
            raise BackendError("Slot number must be >= 1")
        if slot > len(items) + 1:
            raise BackendError(f"Choose a slot from 1 to {len(items) + 1}.")
        if slot <= len(items) and items[slot - 1].ref != target:
            # Before the browser: overwriting the slot would remove the account a session holds.
            backend.refuse_live_session(items[slot - 1].ref, "the operation")

    def check(written: Any, pool: dict[str, Any]) -> None:
        """Inside the login's pool transaction: an alias held by another account saves nothing. As in
        Claude Swap, the account in the ``--slot`` being overwritten does not count: it is replaced."""
        if normalized is None:
            return
        from .model import rows
        current = rows(pool["accounts"], 0)
        meta = backend.metadata(current)
        for row in current:
            if row.ref != written and row.slot != slot and meta[key(row.ref)].alias == normalized:
                raise BackendError(f"Alias '{normalized}' is already used by account {row.slot}")

    result = backend.sign_in(target, check=check)
    if result.ref is None:
        print(result.message)
        return False
    moved_from = None
    if slot is not None:
        moved_from = _place(backend, result.ref, slot, assume_yes)
    if normalized is not None:
        try:
            backend.set_alias(result.ref, normalized)
        except BackendError as error:  # The slot's account was kept, and it still holds the alias.
            warning(f"Alias not set: {error}")
    after = backend.snapshot()
    row = next((r for r in after.accounts if r.ref == result.ref), None)
    if row is None:
        print(result.message)
        return True
    if moved_from is not None and moved_from != row.slot:
        print(dimmed(f"Moved from slot {moved_from} → {row.slot}"))
    tag = muted(workspace_tag(row.workspace))
    if result.outcome == "inserted":
        print(f"{accent('Added')} Account {row.slot}: {row.email} {tag}")
    else:
        print(f"{accent('Updated credentials')} for Account {row.slot} ({row.email} {tag}).")
    return True


def _place(backend: LocalBackend, written: Any, slot: int, assume_yes: bool) -> int | None:
    """Move the signed-in entry to ``slot``. Returns the slot it came from when it moved."""
    items = backend.snapshot().accounts
    me = next((row for row in items if row.ref == written), None)
    if me is None:
        raise BackendError("The selected account or workspace has changed. Reopen the account list.")
    if me.slot == slot:
        return None
    if slot > len(items):
        # Past the end of a dense pool: the last slot is the nearest.
        if me.slot != len(items):
            backend.move(written, len(items))
            return me.slot
        return None
    occupant = items[slot - 1]
    warning(f"Slot {slot} already occupied")
    print(f"{occupant.email} {muted(workspace_tag(occupant.workspace))}")
    if not assume_yes:
        if not _confirmable():
            raise BackendError(f"Slot {slot} is taken; run add in a terminal to confirm, or add --yes. "
                               f"The sign-in was saved in slot {me.slot}.")
        answer = (_ask(f"Overwrite slot {slot}? [y/N] ") or "").strip().lower()
        if answer not in ("y", "yes"):
            print(dimmed(f"Cancelled; the sign-in stays in slot {me.slot}."))
            return None
    # One transaction, so a failure never leaves the occupant gone and the sign-in elsewhere.
    _mappings_pruned(backend.replace(occupant.ref, written, slot))
    return me.slot


# remove


def _mappings_pruned(count: int) -> None:
    """Claude Swap's _prune_mappings notice."""
    if count:
        print(dimmed(f"Removed {count} directory mapping(s) for this account"))


def remove_account(backend: LocalBackend, identifier: str, *, assume_yes: bool = False) -> None:
    sessions.refuse_session_shell()
    snapshot = backend.snapshot()
    if not snapshot.accounts:
        raise BackendError("No accounts are managed yet")
    row = resolve(snapshot.accounts, identifier, check_email=True, prompt="Enter account number to remove: ")
    if row is None:
        return
    # Before the prompt (better UX); the backend checks again for every surface.
    backend.refuse_live_session(row.ref, "remove")
    if snapshot.selected is not None and snapshot.selected.ref == row.ref:
        warning(f"Warning: {describe(row)} is currently active")
    if not assume_yes:
        if not _confirmable():
            raise BackendError("remove asks for confirmation; run it in a terminal or add --yes")
        confirm = _ask(f"Are you sure you want to permanently remove {describe(row)}? [y/N] ")
        if (confirm or "").lower() != "y":
            print(dimmed("Cancelled"))
            return
    pruned = backend.remove(row.ref)
    print(f"{accent('Removed')} {describe(row)}")
    _mappings_pruned(pruned)


# enable / disable


def set_disabled(backend: LocalBackend, identifier: str, disabled: bool) -> None:
    snapshot = backend.snapshot()
    if not snapshot.accounts:
        raise BackendError("No accounts are managed yet")
    row = select_row(snapshot.accounts, identifier)
    verb = "disabled" if disabled else "enabled"
    if row.enabled != disabled:
        print(dimmed(f"{describe(row)} is already {verb}."))
        return
    was_active = snapshot.selected is not None and snapshot.selected.ref == row.ref
    backend.change("disable" if disabled else "enable", row.ref)
    print(f"{accent(verb.capitalize())} {describe(row)}.")
    if not disabled:
        print(dimmed("  It is back in the rotation."))
        return
    if was_active:
        released = " The pin is released." if snapshot.mode == "pinned" else ""
        print(dimmed(f"  It was the active account — routing moves to another account on the next request.{released}"))
    remaining = backend.snapshot().accounts
    if not any(r.enabled and r.health == "Ready" for r in remaining):
        warning("  No accounts remain in rotation — auto-switch and bare switch have nothing to pick. "
                "Re-enable one with coswap enable <num|email>.")


# Per-account settings


def print_aliases(backend: LocalBackend) -> None:
    items = backend.snapshot().accounts
    aliased = [row for row in items if row.alias]
    if not aliased:
        print(dimmed("No aliases set"))
        return
    print(bolded("Aliases:"))
    for row in aliased:
        print(f"  {row.slot}: {row.alias} {muted(f'({row.email})')}")


def set_alias(backend: LocalBackend, identifier: str, alias: str | None) -> None:
    sessions.refuse_session_shell()
    if alias is not None:
        try:
            normalize_alias(alias)
        except ValueError as error:
            raise BackendError(str(error)) from error
    items = backend.snapshot().accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    row = select_row(items, identifier)
    _, normalized = backend.set_alias(row.ref, alias)
    if alias is None:
        print(f"{accent('Removed alias')} for Account {row.slot}")
    else:
        print(f"{accent('Set alias')} '{normalized}' for Account {row.slot}")


def print_thresholds(backend: LocalBackend) -> None:
    default = settings.load_settings().threshold
    print(bolded("Switch-away thresholds:"))
    print(f"  {dimmed('global default')}  {default:g}%")
    items = backend.snapshot().accounts
    meta = backend.metadata(items)
    overrides = [(row, meta[key(row.ref)].policy.threshold) for row in items
                 if meta[key(row.ref)].policy.threshold is not None]
    if not overrides:
        print(dimmed("  No per-account overrides set"))
        return
    for row, value in overrides:
        print(f"  Account-{row.slot}  {value:g}%")


def set_threshold(backend: LocalBackend, identifier: str, value: str | None) -> None:
    from .accounts_meta import normalize_account_threshold
    normalized = None
    if value is not None:  # Validate first: a bad value never reaches the file.
        try:
            normalized = normalize_account_threshold(value)
        except ValueError as error:
            raise BackendError(str(error)) from error
    items = backend.snapshot().accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    row = select_row(items, identifier)
    current = backend.metadata([row])[key(row.ref)].policy.threshold
    if normalized is None and current is None:
        print(dimmed(f"{describe(row)} has no threshold override — already using the global default."))
        return
    if normalized is not None and current == normalized:
        print(dimmed(f"{describe(row)} is already at {normalized:g}%."))
        return
    backend.set_threshold(row.ref, normalized)
    if normalized is None:
        print(f"{accent('Cleared')} threshold for {describe(row)} — now using the global default.")
    else:
        print(f"{accent('Set')} {describe(row)} threshold to {normalized:g}%.")


def print_priorities(backend: LocalBackend) -> None:
    items = backend.snapshot().accounts
    meta = backend.metadata(items)
    print(bolded("Account priorities (higher first; default 0):"))
    for row in items:
        print(f"  Account-{row.slot}  {row.email}  {meta[key(row.ref)].policy.priority}")
    print(dimmed("Used only by the priority-consume-first auto-switch strategy (autoswitch.strategy)"))


def set_priority(backend: LocalBackend, identifier: str, value: str | None) -> None:
    from .accounts_meta import normalize_account_priority
    if value is not None:
        try:
            normalize_account_priority(value)
        except ValueError as error:
            raise BackendError(str(error)) from error
    items = backend.snapshot().accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    row = select_row(items, identifier)
    _, tier = backend.set_priority(row.ref, value)
    print(f"{describe(row)} priority: {tier} (used by priority-consume-first).")


# swap / move


def _print_pair(backend: LocalBackend, first: int, second: int) -> None:
    after = {row.slot: row for row in backend.snapshot().accounts}
    print(f"{accent('Swapped')} Account {first} and Account {second}:")
    for slot in sorted((first, second)):
        email = after[slot].email if slot in after else ""
        print(f"  {slot}: {email}")


def swap_accounts(backend: LocalBackend, first: str, second: str) -> None:
    sessions.refuse_session_shell()
    items = backend.snapshot().accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    a, b = select_row(items, first), select_row(items, second)
    if a.ref == b.ref:
        raise BackendError("Cannot swap an account with itself")
    backend.swap(a.ref, b.ref)
    _print_pair(backend, a.slot, b.slot)


def move_account(backend: LocalBackend, identifier: str, slot_text: str) -> None:
    """`move a N`: every slot 1..N is occupied in a pool, so the account trades places with N's."""
    sessions.refuse_session_shell()
    target = slot_text.strip()
    if not (target.isascii() and target.isdigit()) or int(target) < 1:
        raise BackendError(f"Target slot must be a positive slot number, got: {slot_text!r} "
                           "(use `swap` to trade two accounts by identifier)")
    items = backend.snapshot().accounts
    if not items:
        raise BackendError("No accounts are managed yet")
    row = select_row(items, identifier)
    slot = int(target)
    if slot > len(items):
        raise BackendError(f"Choose a slot from 1 to {len(items)}.")
    if row.slot == slot:
        print(f"{dimmed('Already in')} slot {slot}: {row.email}")
        return
    backend.swap(row.ref, items[slot - 1].ref)
    _print_pair(backend, row.slot, slot)


# map / unmap (Claude Swap's cli._map_command and _unmap_command, and switcher.list_mappings)


def list_mappings(backend: LocalBackend) -> None:
    """Bare `map`: every directory mapping, with its account's current slot."""
    from .mappings import MappingStore
    mappings = MappingStore().all()
    if not mappings:
        print(dimmed("No directory mappings yet."))
        print(muted("Map one with: coswap map <NUM|EMAIL> [PATH]"))
        return
    items = backend.snapshot().accounts
    tag_mode = settings.load_ui_settings().org_tag
    emails = [row.email for row in items]
    print(bolded("Directory mappings:"))
    for path in sorted(mappings):
        entry = mappings[path]
        row = next((row for row in items if key(row.ref) == entry["account"]), None)
        if row is not None:
            print(f"  {path} {dimmed('→')} {row.slot}: {row.email}{_tag(tag_mode, emails, row)}")
        else:
            email = entry.get("email") if isinstance(entry.get("email"), str) else "?"
            print(f"  {path} {dimmed('→')} {email} {muted('(account removed)')}")


def map_directory(backend: LocalBackend, identifier: str, path: str | None = None) -> None:
    """`map NUM|EMAIL|ALIAS [PATH]`: `coswap run` with no account, in PATH (default: the current
    directory) or below it, runs this account. The mapping names the account, not its slot."""
    from .mappings import MappingStore, normalize_path
    row = select_row(backend.snapshot().accounts, identifier)
    target = path or os.getcwd()
    if not os.path.isdir(target):
        warning(f"Warning: {target} is not an existing directory (mapping it anyway)")
    store = MappingStore()
    previous = store.get(target)
    store.set(target, key(row.ref), row.email)
    shown = normalize_path(target)
    if previous and previous.get("account") != key(row.ref):
        was = previous.get("email") if isinstance(previous.get("email"), str) else "?"
        print(f"{accent('Mapped')} {shown} → Account-{row.slot} ({row.email}) {muted(f'(was {was})')}")
    else:
        print(f"{accent('Mapped')} {shown} → Account-{row.slot} ({row.email})")


def unmap_directory(path: str | None = None) -> None:
    """`unmap [PATH]`: remove the mapping of PATH (default: the current directory)."""
    from .mappings import MappingStore, normalize_path
    target = path or os.getcwd()
    shown = normalize_path(target)
    if MappingStore().remove(target):
        print(f"{accent('Unmapped')} {shown}")
    else:
        print(dimmed(f"No mapping for {shown}"))


# purge


def _inside(path: str | os.PathLike[str], root: str) -> bool:
    resolved = os.path.realpath(path)
    return resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep)


def _engine_purge_cannot_stop() -> int | None:
    """The pid of a live auto-switch engine that purge would strand, or None.

    Codex: purge deletes the engine's ownership record, and an engine whose record is gone no longer
    hands its pin back when it stops. The launchd menu bar is the one purge stops itself (the CLI
    boots it out and waits for its hand-back before the delete), so only a live engine with another
    pid refuses: a `coswap auto` loop, the dashboard's live Auto-switch view, or a menu bar run with
    --foreground. launchd is asked only when an engine is live."""
    from .autoswitch import engine_status
    status = engine_status()
    if not status.running:
        return None
    if sys.platform == "darwin":
        from . import launch_agent
        try:
            if launch_agent.service_pid() == status.pid:
                return None
        except BackendError:
            pass
    return status.pid


def purge(assume_yes: bool = False, *, close_log: Callable[[], None] | None = None,
          before_delete: Callable[[], None] | None = None) -> bool:
    """Remove Codex Swap's own data (the data root and the old preferences file), never the shared
    account pool or anything under the Codex home. Refused inside a `coswap run` session shell, while
    any `coswap run` session is live, and while a live auto-switch engine other than the launchd menu
    bar runs (Codex). ``mappings.json`` goes with the data root. Returns whether
    the purge went ahead (False when the user cancelled). ``before_delete`` runs once the purge is
    confirmed, before anything is deleted: the CLI removes the menu bar there, so a live menu bar
    engine hands its pin back while its record still exists."""
    from .pool import paths
    from .sessions import live_sessions
    sessions.refuse_session_shell()
    root = data_paths.data_root()
    resolved_root = os.path.realpath(root)
    shared = {"the Codex home": paths.codex_home(), "the account pool": paths.multi_auth_dir()}
    for name, location in shared.items():
        if _inside(location, resolved_root) or _inside(resolved_root, os.path.realpath(location)):
            raise BackendError(f"The data directory {root} overlaps {name} ({location}); "
                               "remove Codex Swap's files by hand.")
    live = live_sessions()
    if live:
        pids = ", ".join(str(session.get("pid")) for session in live)
        raise BackendError(f"Live coswap run session(s) found (PID {pids}). Exit them first, then retry purge.")
    engine_pid = _engine_purge_cannot_stop()
    if engine_pid is not None:
        raise BackendError(f"A live auto-switch engine is running (PID {engine_pid}): a `coswap auto` loop, the "
                           "dashboard's Auto-switch view or `coswap menubar --foreground`. Stop it first (it returns "
                           "its pin when it stops), then retry purge.")
    legacy = settings.legacy_preferences_path()

    warning("This will remove ALL codex-swap data from your system:")
    print(f"  - Data directory: {root}")
    if legacy.exists():
        print(f"  - Old preferences file: {legacy}")
    print()
    print(dimmed("Note: This does NOT affect your saved Codex accounts (the shared account pool) or Codex's own login."))
    print()
    if not assume_yes:
        if not _confirmable():
            raise BackendError("purge asks for confirmation; run it in a terminal or add --yes")
        confirm = _ask("Are you sure you want to purge all data? [y/N] ")
        if (confirm or "").lower() != "y":
            print(dimmed("Cancelled"))
            return False

    if before_delete is not None:
        before_delete()
    removed: list[str] = []
    if os.path.lexists(root):
        if close_log is not None:
            close_log()  # Windows cannot delete an open log file.
        if os.path.islink(root):
            os.unlink(root)
        else:
            shutil.rmtree(root)
        removed.append(f"Directory: {root}")
    if legacy.exists():
        try:
            legacy.unlink()
            removed.append(f"Old preferences file: {legacy}")
            try:
                legacy.parent.rmdir()  # Only when nothing else is left in it.
            except OSError:
                pass
        except OSError:
            pass
    if removed:
        print(f"\n{accent('Removed:')}")
        for item in removed:
            print(f"  {dimmed('-')} {item}")
    else:
        print(f"\n{dimmed('No codex-swap data found to remove.')}")
    print(f"\n{accent('Purge complete.')}")
    return True
