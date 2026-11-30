"""Browser sign-in that adds a ChatGPT account or signs in again to one saved entry.

Ports codex-multi-auth's explicit `login --preserve-selection [--account N]`
(codex-manager/login-flow.js runAuthLoginFlow, login-oauth.js, account-pool-write.js). Every
network call finishes before the pool is written in one transaction, and the router's
selection (activeIndex, activeIndexByFamily, pinnedAccountIndex, affinityGeneration) is
left as it was. ~/.codex/auth.json is never written.
"""
from __future__ import annotations

import dataclasses
import os
import time
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..backend import BackendError
from ..model import AccountRef, clean, ref
from ..pool import store
from ..pool._js import is_number, js_trim
from ..pool.lock import PoolLockError
from ..pool.record_id import derive_record_id, resolve_record_id
# Upstream's findMatchingAccountIndex, which pool normalization already ports.
from ..pool.schema import MODEL_FAMILIES, find_matching_index, identity_ref
from . import oauth
from .claims import (Candidate, account_id_candidates, extract_account_id, extract_email, is_personal,
                     resolve_request_account_id, sanitize_email, select_best)
from .oauth import Authorized, Tokens

Pool = dict[str, Any]
ADDED, UPDATED, REFRESHED, CANCELLED = ("Account added.", "Existing saved login updated.", "Saved login refreshed.",
                                        "Sign-in cancelled.")
FAILED = "Sign-in did not complete."
_CANCEL_WORDS = frozenset({"q", "quit", "cancel", "back"})


class _Cancelled(Exception):
    """The user backed out before anything was saved."""


@dataclass(frozen=True)
class Selection:
    """The workspace binding saved with the tokens (resolveAccountSelection's result).

    `mirror` sets codexCliMirror; `clear_mirror` removes it; neither keeps the saved one.
    """
    account_id: str | None = None
    source: str | None = None
    label: str | None = None
    workspaces: list[dict[str, Any]] | None = None
    mirror: dict[str, str] | None = None
    clear_mirror: bool = False


# --- Choosing the workspace ----------------------------------------------------------------

def resolve_org_override(explicit: str | None = None) -> str | None:
    """An explicit choice, else CODEX_AUTH_ACCOUNT_ID, as upstream's org override reads it."""
    override = js_trim(js_trim(explicit or "") or os.environ.get("CODEX_AUTH_ACCOUNT_ID") or "")
    return override or None


def _workspace(candidate: Candidate) -> dict[str, Any]:
    entry = {"id": candidate.account_id, "name": candidate.label, "enabled": True}
    if candidate.is_default is not None:
        entry["isDefault"] = candidate.is_default
    return entry


def resolve_account_selection(tokens: Tokens, org_override: str | None, target_account_id: str | None) -> Selection:
    """Pick the account id to bind (login-oauth.js:45-131)."""
    candidates = account_id_candidates(tokens.access, tokens.id_token)
    workspaces = [_workspace(c) for c in candidates] or None
    if target_account_id:
        targeted = next((c for c in candidates if c.account_id == target_account_id), None)
        if targeted:
            # An id_token candidate would follow the access token on save, so it is pinned.
            source = "manual" if targeted.source == "id_token" else targeted.source
            return Selection(targeted.account_id, source, targeted.label, workspaces)
    else:
        override = resolve_org_override(org_override)
        if override:
            matched = next((c for c in candidates if c.account_id == override), None)
            return Selection(override, "manual", matched.label if matched else None, workspaces)
    best = candidates[0] if len(candidates) == 1 else select_best(candidates)
    return Selection(best.account_id, best.source, best.label, workspaces) if best else Selection()


def workspace_choices(candidates: list[Candidate]) -> list[Candidate] | None:
    """The workspaces to offer, or None when upstream saves its automatic choice."""
    workspaces = [c for c in candidates if not c.account_id.startswith("org-")]
    if len(workspaces) <= 1 or sum(map(is_personal, candidates)) == 1:
        return None
    return workspaces


def _ask(prompt: Callable[[str], str], text: str) -> str:
    try:
        answer = prompt(text)
    except EOFError:
        raise _Cancelled from None
    if "\x1b" in answer:
        raise _Cancelled
    return js_trim(answer)


def _choose_workspace(candidates: list[Candidate], prompt: Callable[[str], str], emit: Callable[[str], None]) -> str | None:
    """login-workspace-choice.js: an explicit pick when no unique Personal workspace exists."""
    choices = workspace_choices(candidates)
    if choices is None:
        return None
    emit("This login has several workspaces and no unique Personal workspace. Choose one for this account:")
    for number, candidate in enumerate(choices, 1):
        emit(f"  {number}. {clean(candidate.label)}")
    while True:
        answer = _ask(prompt, f"Workspace [1-{len(choices)}], or q to cancel: ")
        if not answer or answer.lower() in _CANCEL_WORDS:
            raise _Cancelled
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1].account_id
        emit(f"Enter a number from 1 to {len(choices)}.")


def _authorized_workspaces(workspaces: list[dict[str, Any]], authorized: Authorized, account_id: str) -> list[dict[str, Any]]:
    kept = [{**w, "isDefault": w.get("id") == account_id} for w in workspaces
            if w.get("id") == account_id or w.get("id") in authorized.account_ids]
    if not any(w["id"] == account_id for w in kept):
        kept.append({"id": account_id, "enabled": True, "isDefault": True})
    return kept


def apply_authorized(selection: Selection, authorized: Authorized | None, emit: Callable[[str], None]) -> Selection:
    """Narrow a new login to an account the backend authorizes (login-flow.js:395-426,
    account-access.js applyAuthorizedAccountConstraint)."""
    current = js_trim(selection.account_id or "")
    if not current or authorized is None or current in authorized.account_ids:
        if current and authorized is not None:
            return dataclasses.replace(selection, mirror=None, clear_mirror=True)  # Authorized now: drop an old mirror.
        return selection
    fallback = authorized.default_account_id
    if not fallback or fallback == current:
        return selection
    if selection.source == "manual":
        emit("Warning: the chosen workspace is not authorized for these credentials. It is saved as chosen; "
             "the backend's default account is recorded for the Codex CLI.")
        return dataclasses.replace(selection, mirror={"forAccountId": selection.account_id, "accountId": fallback},
                                   clear_mirror=False)
    emit("Warning: the automatically selected workspace is not authorized for these credentials; "
         "using the account the backend reports as default instead.")
    workspaces = _authorized_workspaces(selection.workspaces, authorized, fallback) if selection.workspaces is not None else None
    label = next((w.get("name") for w in workspaces or [] if w["id"] == fallback), None)
    return dataclasses.replace(selection, account_id=fallback, source="token", label="" if label is None else label,
                               workspaces=workspaces if workspaces is not None else selection.workspaces,
                               mirror=None, clear_mirror=True)


def resolve_login(tokens: Tokens, expected: Mapping[str, Any] | None, *, prompt: Callable[[str], str],
                  emit: Callable[[str], None], check_accounts: Callable[[str], Authorized | None]) -> Selection:
    """The binding to save. A targeted re-login skips the picker and the account check."""
    candidates = account_id_candidates(tokens.access, tokens.id_token)
    choice = None if expected is not None or resolve_org_override() else _choose_workspace(candidates, prompt, emit)
    selection = resolve_account_selection(tokens, choice, expected.get("accountId") if expected is not None else None)
    if expected is None and selection.account_id:
        selection = apply_authorized(selection, check_accounts(tokens.access), emit)
    return selection


# --- Writing the pool ----------------------------------------------------------------------

def _defined(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Drop keys that JS leaves undefined (JSON.stringify omits them)."""
    return {key: value for key, value in entry.items() if value is not None}


def _valid_index(value: Any, length: int) -> bool:
    return is_number(value) and float(value).is_integer() and 0 <= value < length


def _trimmed(value: Any) -> str:
    return js_trim(value) if isinstance(value, str) else ""


def _merge_workspaces(existing: Mapping[str, Any], incoming: list[dict[str, Any]] | None) -> Any:
    """Keep each workspace's saved enabled state; workspaces the login no longer lists are dropped."""
    if incoming is None:
        return existing.get("workspaces")
    saved = existing.get("workspaces") or []
    merged = []
    for workspace in incoming:
        old = next((w for w in saved if w.get("id") == workspace["id"]), None)
        merged.append(_defined({**workspace, "enabled": old.get("enabled"), "disabledAt": old.get("disabledAt")})
                      if old else dict(workspace))
    return merged


def _current_workspace_index(existing: Mapping[str, Any], merged: Any) -> Any:
    """Stay on the current workspace if it survived, else the default, else the first enabled."""
    if not merged:
        return existing.get("currentWorkspaceIndex")
    saved, index = existing.get("workspaces"), existing.get("currentWorkspaceIndex")
    position = index if is_number(index) else 0
    current = saved[int(position)] if isinstance(saved, list) and _valid_index(position, len(saved)) else None
    current_id = current.get("id") if isinstance(current, dict) else None
    for rule in (lambda w: current_id and w.get("id") == current_id, lambda w: w.get("isDefault") is True,
                 lambda w: w.get("enabled") is not False):
        found = next((i for i, w in enumerate(merged) if rule(w)), None)
        if found is not None:
            return found
    return 0


def _matches_expected(account: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    """login-oauth.js:357-376."""
    if expected.get("recordId") and account.get("recordId"):
        return account["recordId"] == expected["recordId"]
    expected_id, candidate_id = _trimmed(expected.get("accountId")), _trimmed(account.get("accountId"))
    if expected_id or candidate_id:
        return bool(expected_id and candidate_id and expected_id == candidate_id)
    expected_email, candidate_email = sanitize_email(expected.get("email")), sanitize_email(account.get("email"))
    if expected_email or candidate_email:
        return bool(expected_email and candidate_email == expected_email)
    return account.get("refreshToken") == expected.get("refreshToken")


def _target_index(accounts: list[dict[str, Any]], target: AccountRef, expected: Mapping[str, Any], hint: int | None) -> int | None:
    """The row a targeted re-login writes: its record id, else upstream's ladder (login-oauth.js:389-404),
    which survives a router rotating a legacy row's token during sign-in."""
    found = next((i for i, account in enumerate(accounts) if resolve_record_id(account) == target.id), None)
    if found is not None:
        return found
    if hint is not None and _valid_index(hint, len(accounts)) and _matches_expected(accounts[hint], expected):
        return hint
    return find_matching_index(accounts, [identity_ref(a) for a in accounts], identity_ref(
        {key: expected.get(key) for key in ("accountId", "email", "refreshToken")}))


@dataclass(frozen=True)
class LoginRow:
    """The login one write applies to the pool: what ``apply_login`` takes from the tokens and the
    workspace choice, or what ``transfer.import_accounts`` takes from an exported row.

    ``enabled`` None keeps a saved entry's flag (a targeted re-login) and enables a new one. The
    ``record_id``, ``added_at`` and ``workspace_index`` of a new entry default to what a sign-in
    writes (the router's derived id, now, the bound workspace); an import passes the exported ones.
    """
    account_id: str | None
    source: str | None
    label: str | None
    email: str | None
    refresh: str
    access: str | None
    expires: int | float | None
    workspaces: list[dict[str, Any]] | None = None
    mirror: dict[str, str] | None = None
    clear_mirror: bool = False
    enabled: bool | None = True
    record_id: str | None = None
    added_at: int | float | None = None
    workspace_index: int | None = None


def apply_login(pool: Pool, tokens: Tokens, selection: Selection, now_ms: int, *, target: AccountRef | None = None,
                expected: Mapping[str, Any] | None = None, hint: int | None = None) -> tuple[Pool, str, int]:
    """persistAccountPool([resolved], false, {preserveSelection: true, ...}) on a freshly read pool.

    Returns the pool to save, the outcome ("inserted", "updated" or "rebound") and the row
    written. Raises BackendError, saving nothing, when a targeted re-login does not match.
    """
    accounts = list(pool.get("accounts") or [])
    account_id = resolve_request_account_id(selection.account_id, selection.source, extract_account_id(tokens.access))
    source = None
    if account_id:
        source = selection.source if selection.source is not None else "manual" if selection.account_id else "token"
    email = sanitize_email(extract_email(tokens.access, tokens.id_token))
    if target is not None:
        expected = expected or {}
        index = _target_index(accounts, target, expected, hint)
        if index is None:
            raise BackendError("The selected saved account is no longer present. No saved credentials were changed.")
        expected_id = _trimmed(expected.get("accountId"))
        expected_email = sanitize_email(expected.get("email"))
        if not (_trimmed(account_id) == expected_id if expected_id else expected_email and email == expected_email):
            raise BackendError("The account you signed in with does not match the selected saved entry. "
                               "No saved credentials were changed.")
    else:
        index = find_matching_index(accounts, [identity_ref(a) for a in accounts],
                                     identity_ref({"accountId": account_id, "email": email, "refreshToken": tokens.refresh}))
    login = LoginRow(account_id=account_id, source=source, label=selection.label, email=email, refresh=tokens.refresh,
                     access=tokens.access, expires=tokens.expires, workspaces=selection.workspaces,
                     mirror=selection.mirror, clear_mirror=selection.clear_mirror,
                     # A targeted re-login only tops up credentials; it never re-enables a disabled entry.
                     enabled=None if target is not None else True)
    return write_login(pool, login, index, now_ms)


def write_login(pool: Pool, login: LoginRow, index: int | None, now_ms: int) -> tuple[Pool, str, int]:
    """The login write: ``login`` inserted as a new entry (``index`` None) or merged into the entry
    at ``index``, with the router's selection (activeIndex, the family cursors, the pin and the
    affinity generation) kept as it was. Returns the pool to save, the outcome ("inserted",
    "updated" or "rebound") and the row written."""
    accounts = list(pool.get("accounts") or [])
    account_id, email, workspaces = login.account_id, login.email, login.workspaces
    source = login.source if account_id else None
    if index is None:
        workspace_index = None
        if workspaces:
            workspace_index = (login.workspace_index if _valid_index(login.workspace_index, len(workspaces))
                               else _initial_workspace_index(workspaces, account_id))
        row = _defined({
            "accountId": account_id, "accountIdSource": source, "accountLabel": login.label, "email": email,
            "refreshToken": login.refresh, "accessToken": login.access, "expiresAt": login.expires,
            "enabled": True if login.enabled is None else login.enabled,
            "addedAt": now_ms if login.added_at is None else login.added_at, "lastUsed": now_ms,
            "workspaces": workspaces, "currentWorkspaceIndex": workspace_index,
            "codexCliMirror": login.mirror or None,
        })
        # The id upstream's router derives for this row on its next save, stored now so it stays stable.
        row["recordId"] = login.record_id or derive_record_id(row)
        accounts.append(row)
        index, outcome = len(accounts) - 1, "inserted"
    else:
        existing = accounts[index]
        previous_ids = {w.get("id") for w in existing.get("workspaces") or []}
        merged = _merge_workspaces(existing, workspaces)
        rebound = bool(previous_ids) and any(w["id"] not in previous_ids for w in workspaces or [])
        mirror = None if login.clear_mirror else login.mirror or existing.get("codexCliMirror")
        accounts[index] = _defined({
            **existing,
            "accountId": account_id if account_id is not None else existing.get("accountId"),
            "accountIdSource": source if account_id else existing.get("accountIdSource"),
            "accountLabel": login.label if login.label is not None else existing.get("accountLabel"),
            "email": email if email is not None else existing.get("email"),
            "refreshToken": login.refresh, "accessToken": login.access, "expiresAt": login.expires,
            "enabled": existing.get("enabled") if login.enabled is None else login.enabled,
            "authInvalidatedAt": None, "authInvalidationErrorCode": None, "lastUsed": now_ms,
            "workspaces": merged, "currentWorkspaceIndex": _current_workspace_index(existing, merged),
            "codexCliMirror": mirror,
        })
        outcome = "rebound" if rebound else "updated"

    length = len(accounts)
    active = pool.get("activeIndex") if _valid_index(pool.get("activeIndex"), length) else index
    by_family = pool.get("activeIndexByFamily") or {}
    families = {}
    for family in MODEL_FAMILIES:
        prior = by_family.get(family)
        prior = pool.get("activeIndex") if prior is None else prior
        families[family] = prior if _valid_index(prior, length) else active
    revised: Pool = {"version": 3, "accounts": accounts, "activeIndex": active, "activeIndexByFamily": families}
    if _valid_index(pool.get("pinnedAccountIndex"), length):
        revised["pinnedAccountIndex"] = pool["pinnedAccountIndex"]
    if is_number(pool.get("affinityGeneration")):
        revised["affinityGeneration"] = pool["affinityGeneration"]  # Never bumped by a login.
    return revised, outcome, index


def _initial_workspace_index(workspaces: list[dict[str, Any]], account_id: str | None) -> int:
    if account_id:
        found = next((i for i, w in enumerate(workspaces) if w.get("id") == account_id), None)
        if found is not None:
            return found
    return next((i for i, w in enumerate(workspaces) if w.get("enabled") is not False), 0)


# --- The interactive flow ------------------------------------------------------------------

def _choose_mode(prompt: Callable[[str], str], emit: Callable[[str], None]) -> str:
    emit("How do you want to sign in?")
    emit("  1. Open the browser")
    emit("  2. Paste the redirect URL manually (private window or another device)")
    emit("  3. Back")
    while True:
        answer = _ask(prompt, "Choose 1-3 [1]: ").lower()
        if answer in ("", "1"):
            return "browser"
        if answer == "2":
            return "manual"
        if answer == "3" or answer in _CANCEL_WORDS:
            raise _Cancelled
        emit("Enter 1, 2 or 3.")


def _pasted_code(prompt: Callable[[str], str], state: str) -> str:
    try:
        answer: str | None = prompt("Paste the redirect URL (or code#state), or q to cancel: ")
    except EOFError:
        answer = None
    kind, code = oauth.classify_manual_input(answer, state)
    if kind == "cancelled":
        raise _Cancelled
    if kind == "invalid":
        raise BackendError("That redirect URL is missing the code or state. Paste the full URL you were sent to "
                           "(it contains both code= and state=).")
    if kind == "state-mismatch":
        raise BackendError("That redirect URL belongs to a different sign-in attempt. Start again and paste the URL "
                           "from this attempt.")
    return code or ""


def _authorize(*, force_new_login: bool, prompt: Callable[[str], str], emit: Callable[[str], None],
               open_browser: Callable[[str], bool], auth_base: str, callback_port: int, timeout_s: float) -> Tokens:
    """runOAuthFlow: browser or manual sign-in, then the code exchange. Nothing is saved here."""
    mode = _choose_mode(prompt, emit)
    verifier, state = oauth.new_verifier(), oauth.new_state()
    server = oauth.CallbackServer(state, callback_port) if mode == "browser" else None
    try:
        port = server.port if server else callback_port
        redirect = oauth.redirect_uri(port)
        url = oauth.authorize_url(oauth.challenge(verifier), state, force_new_login=force_new_login, redirect=redirect,
                                  auth_base=auth_base)
        code = None
        if server:
            try:
                opened = bool(open_browser(url))
            except Exception:
                opened = False
            emit("Browser opened. Finish signing in there." if opened else "Could not open the browser. Open this link:")
            if not opened:
                emit(url)
            if server.ready:
                emit(f"Waiting for the sign-in callback on localhost:{port}... (Ctrl+C to cancel)")
                code = server.wait(timeout_s)
                if code is None:
                    emit("No callback received.")
            else:
                emit(f"The sign-in callback port {port} is unavailable (another program may be using it).")
            if code is None:
                emit("Paste the URL your browser was redirected to.")
        else:
            emit("Open this link to sign in, for example in a private window:")
            emit(url)
        if code is None:
            code = _pasted_code(prompt, state)
    finally:
        if server:
            server.close()
    tokens = oauth.exchange_code(code, verifier, redirect, now_ms=_now_ms(), auth_base=auth_base)
    if tokens is None:
        raise BackendError(FAILED)
    return tokens


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class SignInResult:
    """What a sign-in did: the user-facing message and, unless it was cancelled, the entry written.

    `ref` and `slot` (1-based) describe the written row as it stood in the saved pool; `outcome` is
    apply_login's ("inserted", "updated" or "rebound").
    """
    message: str
    ref: AccountRef | None = None
    slot: int | None = None
    outcome: str | None = None


def sign_in(target: AccountRef | None = None, **options: Any) -> str:
    """Add a ChatGPT account, or sign in again to the saved entry `target`, in a plain terminal.

    Returns a user-facing result. Raises BackendError with a message safe to show (never
    tokens or server bodies). `callback_port=0` binds an ephemeral port (tests).
    """
    return sign_in_result(target, **options).message


def sign_in_result(target: AccountRef | None = None, *, prompt: Callable[[str], str] = input,
                   emit: Callable[[str], None] = print, open_browser: Callable[[str], bool] = webbrowser.open,
                   auth_base: str = oauth.AUTH_BASE, chatgpt_base: str = oauth.CHATGPT_BASE,
                   callback_port: int = oauth.CALLBACK_PORT, timeout_s: float = 300,
                   check: Callable[[AccountRef, Pool], None] | None = None) -> SignInResult:
    """`sign_in`, reporting the entry the login wrote.

    `check` runs inside the pool transaction with the written row's reference and the pool about to
    be saved; raising BackendError there saves nothing (the CLI's alias check for `add --alias`).
    """
    try:
        snapshot = store.read_pool()
    except store.PoolUnreadable as error:
        raise BackendError(str(error)) from None
    accounts = snapshot["accounts"] if snapshot else []
    expected, hint = None, None
    if target is not None:
        hits = [i for i, account in enumerate(accounts) if ref(account) == target]
        if len(hits) != 1:
            raise BackendError("The selected account or workspace changed. Reopen the account list.")
        hint = hits[0]
        expected = accounts[hint]
    try:
        tokens = _authorize(force_new_login=bool(accounts), prompt=prompt, emit=emit, open_browser=open_browser,
                            auth_base=auth_base, callback_port=callback_port, timeout_s=timeout_s)
        selection = resolve_login(tokens, expected, prompt=prompt, emit=emit,
                                  check_accounts=lambda token: oauth.fetch_authorized_accounts(token, chatgpt_base=chatgpt_base))
    except (_Cancelled, KeyboardInterrupt):
        return SignInResult(CANCELLED)

    result: dict[str, Any] = {}

    def change(pool: Pool) -> Pool:
        revised, result["outcome"], index = apply_login(pool, tokens, selection, _now_ms(), target=target,
                                                        expected=expected, hint=hint)
        written = revised["accounts"][index]
        result["enabled"] = written.get("enabled") is not False
        result["ref"], result["slot"] = ref(written), index + 1
        if check is not None:
            check(result["ref"], revised)
        return revised

    try:
        store.transaction(change)
    except store.PoolUnreadable as error:
        raise BackendError(str(error)) from None
    except (PoolLockError, OSError):
        raise BackendError("Could not save the sign-in. Try again after other Codex account operations finish.") from None
    if not result["enabled"]:
        emit("This saved account is still disabled and stays out of rotation. Enable it from the dashboard to use it.")
    message = REFRESHED if target is not None else ADDED if result["outcome"] == "inserted" else UPDATED
    return SignInResult(message, result["ref"], result["slot"], result["outcome"])
