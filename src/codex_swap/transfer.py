"""`export`, `import` and `import-usage`: move saved accounts and usage readings between machines.

Ported from Claude Swap's transfer.py (realiti4/claude-swap, MIT): the envelope, the input checks,
the messages and summaries, the skip/overwrite/auto-heal rules and ``import-usage``'s "newer reading
wins". No encryption is built in; users compose their own (``coswap export - | gpg -c > out.gpg``).
The Codex equivalents (docs/ARCHITECTURE.md, "Moving accounts"):

- An account's login is its saved pool row, carried in place of Claude Swap's credentials and
  config. By default only the login fields travel (``LOGIN_FIELDS``), never the runtime markers
  (``RUNTIME_FIELDS``); ``--full`` carries the whole stored row. Both carry the resolved record id,
  so an imported row and its alias keep one identity after the token rotates.
- An import validates every row first, then writes them all in one pool transaction through the
  login write (``auth.login.write_login``), matched with the pool's own matcher
  (``schema.find_matching_index``). A new account is appended (a Codex pool has no gaps and Claude
  Swap never displaces an occupant). An import never changes an existing selection; a fresh home
  starts at the exported active account (its cursors), never pinned.
- A refresh token is single-use and rotates. An export copies it, so an export is for moving
  accounts or for a backup to restore on this machine: once two machines hold the same login, the
  first refresh on either kills the other's copy.
- ``import-usage`` matches another machine's ``list --json`` rows on server-side ids (the account
  id, the email and the selected workspace id), never on this machine's record ids.

Nothing here prints, logs or stores a token: only the export file holds one.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import logging
import os
import platform
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from . import model
from .accounts_meta import AccountsMeta, MetadataError, normalize_alias
from .auth.claims import sanitize_email
from .auth.login import LoginRow, write_login
from .autoswitch_pool import token_fingerprint
from .backend import BackendError
from .fsutil import atomic_write_text
from .json_output import SCHEMA_VERSION as JSON_SCHEMA_VERSION
from .json_output import timestamp
from .model import Quota, Window
from .pool import schema, store
from .pool._js import is_finite_number, js_trim
from .pool.lock import PoolLockError
from .pool.record_id import derive_record_id, resolve_record_id
from .printer import warning

FORMAT_VERSION = 1

# The login fields an export carries by default: what the login write needs to rebuild the login and
# its identity. Everything else on a stored row is runtime state the routers keep for this machine.
LOGIN_FIELDS = ("recordId", "accountId", "accountIdSource", "accountLabel", "email", "refreshToken", "accessToken",
                "expiresAt", "enabled", "addedAt", "workspaces", "currentWorkspaceIndex", "codexCliMirror")
RUNTIME_FIELDS = ("lastUsed", "lastSwitchReason", "rateLimitResetTimes", "coolingDownUntil", "cooldownReason",
                  "authInvalidatedAt", "authInvalidationErrorCode")

# codex-multi-auth's AccountIdSourceSchema (lib/schemas.js).
_ACCOUNT_ID_SOURCES = ("token", "id_token", "org", "manual")

UNREADABLE = "Saved account storage could not be validated."
IMPORT_BUSY = "Could not save the import. Try again after other Codex account operations finish."
EXPORT_WARNING = ("Warning: this export holds the saved logins (refresh tokens) in plain text. Keep it private, "
                  "or encrypt it: coswap export - | gpg -c > accounts.json.gpg")
MOVE_NOTE = ("An export is for moving accounts to another machine, or for a backup to restore on this one. "
             "Never use one login on two machines: the first token refresh on either kills the other's copy, "
             "which then needs sign-in (invalid_grant).")

_logger = logging.getLogger("codex-swap")


class TransferError(BackendError):
    """A transfer problem whose message is safe to show: an invalid value from an account file is
    described, never quoted (``_shown``), since a shifted field may hold a token."""


def _eprint(message: str) -> None:
    """Print to stderr so stdout stays pure JSON in pipe mode."""
    print(message, file=sys.stderr)


def _shown(value: object) -> str:
    """A value from the file for an error message. A string is never quoted: it may be a token."""
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    return "a string" if isinstance(value, str) else f"a {type(value).__name__}"


def _platform_tag() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        wsl = os.environ.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower()
        return "wsl" if wsl else "linux"
    return "unknown"


def _read_pool() -> dict[str, Any] | None:
    try:
        return store.read_pool()
    except store.PoolUnreadable as error:
        raise BackendError(UNREADABLE) from error


def _rows(accounts: list[dict[str, Any]]) -> list[model.Row]:
    from .local import LocalBackend
    return LocalBackend.with_meta(model.rows(accounts, time.time() * 1000))


# export


def export_accounts(destination: str, account: str | None = None, full: bool = False) -> None:
    """Export accounts to a JSON file or stdout (``-``).

    ``account`` (a slot, alias or email) limits the export to one account. ``full`` carries the
    whole stored row; by default only ``LOGIN_FIELDS``. Raises TransferError (a BackendError).
    """
    pool = _read_pool()
    if not pool or not pool["accounts"]:
        raise TransferError("no accounts to export — run coswap add first")
    accounts = pool["accounts"]
    items = _rows(accounts)

    # A named account must export or fail (they asked for that one); exporting all, an account that
    # cannot be exported is skipped with a notice, so one damaged entry doesn't poison the backup.
    explicit = account is not None
    if explicit:
        try:
            targets = [model.select_row(items, account)]
        except model.AmbiguousSelection:
            raise
        except model.SelectionError:
            raise TransferError(f"account not found: {account}") from None
    else:
        targets = items

    entries: list[dict[str, Any]] = []
    for item in targets:
        stored = accounts[item.slot - 1]
        email = stored.get("email")
        email = js_trim(email) if isinstance(email, str) else ""
        # An entry is keyed by its email, as Claude Swap's is, and an import refuses one without it.
        # An email is what the login write keeps (sanitize_email), not Claude Swap's narrower pattern.
        if sanitize_email(email) is None:
            if explicit:
                raise TransferError(f"no exportable login for account {item.slot} ({item.email}): "
                                    "its saved login names no email")
            _eprint(f"Skipping Account-{item.slot} ({item.email}): its saved login names no email — "
                    f"sign in again with: coswap add {item.slot}")
            continue
        record_id = resolve_record_id(stored)
        if full:
            row = {**copy.deepcopy(stored), "recordId": record_id}
        else:
            row = {"recordId": record_id,
                   **{field: copy.deepcopy(stored[field]) for field in LOGIN_FIELDS[1:] if stored.get(field) is not None}}
        entry: dict[str, Any] = {"number": item.slot, "email": email, "row": row}
        if item.alias:
            entry["alias"] = item.alias
        entries.append(entry)

    if not entries:
        raise TransferError("no exportable accounts — no saved login names an email. "
                            "Sign in again with: coswap add <number>")

    # Only carry activeAccountNumber if that account is in the payload; otherwise an import would
    # reference an account that isn't there.
    selected = model.selected_index(pool)
    active = selected + 1 if selected is not None and 0 <= selected < len(accounts) else None
    from .cli import _version
    envelope = {
        "version": FORMAT_VERSION,
        "exportedAt": timestamp(time.time()),
        "exportedFrom": _platform_tag(),
        "swapVersion": _version(),
        "encrypted": False,
        "activeAccountNumber": active if active in {entry["number"] for entry in entries} else None,
        "accounts": entries,
    }
    serialized = json.dumps(envelope, indent=2)

    if destination == "-":
        sys.stdout.write(serialized)
        sys.stdout.write("\n")
        sys.stdout.flush()
    else:
        out_path = Path(destination).expanduser()
        if out_path.is_dir():
            raise TransferError(f"export destination must be a file path, not a directory: {out_path}")
        try:
            # Not through a symlink: the destination is a path the user typed, often in a shared
            # directory, and a link planted there must not redirect a file full of logins.
            atomic_write_text(out_path, serialized + "\n", follow_symlinks=False)
        except OSError as error:
            raise TransferError(f"could not write {out_path}: {error.strerror or type(error).__name__}") from None
        _eprint(f"Exported {len(entries)} account(s) to {out_path}")
    _logger.debug("Exported %d account(s)%s", len(entries), " (full rows)" if full else "")
    warning(EXPORT_WARNING, file=sys.stderr)
    _eprint(MOVE_NOTE)


# import


def _read_text(source: str) -> str:
    if source == "-":
        try:
            buffer = getattr(sys.stdin, "buffer", None)
            return buffer.read().decode("utf-8") if buffer is not None else sys.stdin.read()
        except UnicodeDecodeError as error:
            # `coswap export - | gpg -c > backup.gpg` is the documented recipe, so the bytes on
            # stdin are quite possibly that backup piped straight back in without being decrypted.
            raise TransferError("piped input is not UTF-8 text — decrypt an encrypted backup first "
                                "(e.g. gpg -d backup.gpg | coswap import -)") from error
    in_path = Path(source).expanduser()
    if not in_path.exists():
        raise TransferError(f"import file not found: {in_path}")
    if in_path.is_dir():
        raise TransferError(f"import source must be a file path, not a directory: {in_path}")
    try:
        return in_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise TransferError(f"{in_path} is not UTF-8 text — if it is an encrypted backup, decrypt it first "
                            "(e.g. gpg -d backup.gpg | coswap import -)") from error
    except OSError as error:
        raise TransferError(f"could not read {in_path}: {error.strerror or type(error).__name__}") from error


def _check_workspaces(value: object, bad: Any) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise bad("workspaces", "a list of objects")
    for item in value:
        if not isinstance(item.get("id"), str) or not isinstance(item.get("enabled"), bool):
            raise bad("workspaces", "objects with a string id and a boolean enabled")
        if item.get("name") is not None and not isinstance(item["name"], str):
            raise bad("workspaces", "objects whose name is a string")
        if item.get("isDefault") is not None and not isinstance(item["isDefault"], bool):
            raise bad("workspaces", "objects whose isDefault is a boolean")
        if item.get("disabledAt") is not None and not is_finite_number(item["disabledAt"]):
            raise bad("workspaces", "objects whose disabledAt is a number")
    return [{key: item[key] for key in ("id", "name", "enabled", "disabledAt", "isDefault") if item.get(key) is not None}
            for item in value]


def _login_row(raw: object, email: str) -> tuple[LoginRow, dict[str, Any]]:
    """The login an exported row carries, checked against the pool row format (codex-multi-auth's
    AccountMetadataV3 types) and then through the pool's own normalizer. Returns the login and the
    row as the matcher sees it. Only the login fields are read; runtime fields are ignored."""
    if not isinstance(raw, dict):
        raise TransferError(f"row for {email} must be a JSON object")

    def bad(field: str, expectation: str) -> TransferError:
        return TransferError(f"row for {email}: {field} must be {expectation}")

    def optional(field: str) -> Any:
        return raw.get(field)  # A null reads as absent: the pool never stores one.

    refresh = optional("refreshToken")
    if not isinstance(refresh, str) or not js_trim(refresh):
        raise bad("refreshToken", "a non-empty string")
    for field in ("accountId", "accountLabel", "accessToken", "email"):
        if optional(field) is not None and not isinstance(optional(field), str):
            raise bad(field, "a string")
    record_id = optional("recordId")
    if record_id is not None and not (isinstance(record_id, str) and js_trim(record_id)):
        raise bad("recordId", "a non-empty string")
    if optional("accountIdSource") is not None and optional("accountIdSource") not in _ACCOUNT_ID_SOURCES:
        raise bad("accountIdSource", "one of " + ", ".join(_ACCOUNT_ID_SOURCES))
    for field in ("expiresAt", "addedAt"):
        if optional(field) is not None and not is_finite_number(optional(field)):
            raise bad(field, "a number")
    if optional("enabled") is not None and not isinstance(optional("enabled"), bool):
        raise bad("enabled", "a boolean")
    workspaces = _check_workspaces(optional("workspaces"), bad)
    index = optional("currentWorkspaceIndex")
    if index is not None and (isinstance(index, bool) or not isinstance(index, int) or index < 0
                              or (workspaces and index >= len(workspaces))):
        raise bad("currentWorkspaceIndex", "the index of one of its workspaces")
    mirror = optional("codexCliMirror")
    if mirror is not None and not (isinstance(mirror, dict) and all(
            isinstance(mirror.get(key), str) and mirror[key] for key in ("forAccountId", "accountId"))):
        raise bad("codexCliMirror", "an object with a forAccountId and an accountId")
    if sanitize_email(optional("email")) != sanitize_email(email):
        raise TransferError(f"row for {email}: its email does not match the account's")

    candidate = {field: raw[field] for field in LOGIN_FIELDS if raw.get(field) is not None}
    try:
        normalized = schema.normalize({"version": 3, "accounts": [candidate], "activeIndex": 0})
    except TypeError:
        normalized = None
    if not normalized or len(normalized["accounts"]) != 1:
        raise TransferError(f"row for {email} is not a saved login")
    account_id = optional("accountId") or None
    login = LoginRow(
        account_id=account_id, source=optional("accountIdSource"), label=optional("accountLabel"),
        email=sanitize_email(optional("email")), refresh=refresh, access=optional("accessToken"),
        expires=optional("expiresAt"), workspaces=workspaces,
        mirror=dict(mirror) if mirror else None, clear_mirror=mirror is None,
        enabled=optional("enabled") is not False, record_id=js_trim(record_id) if record_id else None,
        added_at=optional("addedAt"), workspace_index=index)
    return login, candidate


@dataclass
class _Incoming:
    email: str
    number: int
    alias: str | None
    login: LoginRow
    ref: schema.Ref
    workspace: str


@dataclass
class _Written:
    """One entry's outcome: "imported", "overwrote", "replaced" or "skipped"."""
    entry: _Incoming
    outcome: str
    slot: int
    key: str
    verdict: str | None = None  # "needs-sign-in" or "quarantined": the dead-token verdict it carried
    same_generation: bool = False


def _validate_entry(raw: object, position: int) -> tuple[str, int]:
    """Claude Swap's _validate_imported_account: the entry's own fields, before anything else."""
    if not isinstance(raw, dict):
        raise TransferError("account entry must be a JSON object")
    email = raw.get("email")
    if not isinstance(email, str) or sanitize_email(email) is None:
        raise TransferError(f"invalid or missing email in imported account {position}: {_shown(email)}")
    number = raw.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise TransferError(f"invalid slot number in imported account ({email}): {_shown(number)}")
    alias = raw.get("alias")
    if alias is not None and not isinstance(alias, str):
        raise TransferError(f"alias for {email} must be a string, got {type(alias).__name__}")
    if isinstance(alias, str):
        try:
            normalize_alias(alias)
        except ValueError as error:
            raise TransferError(f"invalid alias for {email}: {error}") from error
    return email, number


def _dead_verdict(row: Mapping[str, Any], quarantine: Mapping[str, str]) -> str | None:
    """Whether this saved row's refresh token is known dead, judged on the row as it is now (inside
    the transaction): a refused refresh's "needs sign-in" mark, or the auto-switch engine's
    quarantine of this very token. A refresh since either verdict has replaced the token, so a
    verdict on an earlier token never condemns the current one."""
    if row.get("authInvalidatedAt"):
        return "needs-sign-in"
    fingerprint = token_fingerprint(row.get("refreshToken"))
    if fingerprint is not None and quarantine.get(model.identity(row)) == fingerprint:
        return "quarantined"
    return None


def import_accounts(source: str, force: bool = False) -> None:
    """Import accounts from a JSON file or stdin (``-``).

    Existing accounts are skipped, or with ``force`` overwritten in place (keeping their slot and
    identity). Without ``force``, an account whose saved refresh token is known dead is replaced
    (Claude Swap's auto-heal). New accounts are appended. Raises TransferError, writing nothing,
    for an unreadable source, a malformed file or any malformed row.
    """
    text = _read_text(source)
    try:
        envelope = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TransferError(f"export file is not valid JSON: {exc}") from None
    if not isinstance(envelope, dict):
        raise TransferError("export file must be a JSON object")
    version = envelope.get("version")
    if isinstance(version, bool) or version != FORMAT_VERSION:
        raise TransferError(f"unsupported export version: {_shown(version)} (expected {FORMAT_VERSION})")
    if envelope.get("encrypted") is True:
        raise TransferError("encrypted exports are not supported in this version — "
                            "decrypt before piping (e.g. gpg -d backup.gpg | coswap import -)")
    accounts = envelope.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise TransferError("export file has no accounts to import")

    # Pass 1: validate every account before any write. A malformed account later in the list must
    # not leave earlier accounts half-imported.
    pool = _read_pool()
    local = pool["accounts"] if pool else []
    local_refs = [schema.identity_ref(account) for account in local]
    local_aliases = {row.alias: model.key(row.ref) for row in _rows(local) if row.alias}
    incoming: list[_Incoming] = []
    seen_rows: list[dict[str, Any]] = []
    seen_aliases: set[str] = set()
    for position, raw in enumerate(accounts, start=1):
        email, number = _validate_entry(raw, position)
        login, candidate = _login_row(raw.get("row"), email)
        ref = schema.identity_ref({"accountId": login.account_id, "email": login.email, "refreshToken": login.refresh})
        workspace = model.rows([candidate], 0)[0].workspace
        if schema.find_matching_index(seen_rows, [schema.identity_ref(row) for row in seen_rows], ref) is not None:
            raise TransferError(f"duplicate account in export: {email} (workspace={workspace})")
        seen_rows.append({"accountId": login.account_id, "email": login.email, "refreshToken": login.refresh})

        alias = raw.get("alias") or None
        if alias:
            alias_key = normalize_alias(alias)  # already validated above
            if alias_key in seen_aliases:
                raise TransferError(f"duplicate alias in export: {alias_key}")
            seen_aliases.add(alias_key)
            owner = local_aliases.get(alias_key)
            match = schema.find_matching_index(local, local_refs, ref)
            if owner is not None and owner != (model.identity(local[match]) if match is not None else None):
                _eprint(f"Warning: alias '{alias_key}' for {email} already used by an existing account, "
                        "dropping the imported alias")
                alias = None
            else:
                alias = alias_key
        incoming.append(_Incoming(email, number, alias, login, ref, workspace))
    # The aliases are written after the pool: refuse a corrupt accounts.json now, before anything.
    AccountsMeta().check_writable()

    # Pass 2: one pool transaction. Each row is matched against the pool as the earlier rows left
    # it, and "dead" is decided on the row as it is now, never from a state file read earlier.
    from .autoswitch import quarantined_logins, release_quarantines
    quarantine = quarantined_logins(dead_only=True)  # a login that is also Codex's own is no dead token
    results: list[_Written] = []

    active_number = envelope.get("activeAccountNumber")

    def change(current: dict[str, Any]) -> dict[str, Any] | None:
        results.clear()
        fresh = not current["accounts"]  # decided on the pool as this transaction read it
        revised = current
        written: set[int] = set()
        now_ms = int(time.time() * 1000)
        for entry in incoming:
            rows = revised["accounts"]
            index = schema.find_matching_index(rows, [schema.identity_ref(row) for row in rows], entry.ref)
            if index is not None and index in written:
                raise TransferError(f"duplicate account in export: {entry.email} (workspace={entry.workspace})")
            verdict, same_generation = None, False
            if index is None:
                outcome = "imported"
            else:
                existing = rows[index]
                verdict = _dead_verdict(existing, quarantine)
                if force:
                    outcome = "overwrote"
                    same_generation = verdict is not None and (
                        token_fingerprint(existing.get("refreshToken")) == token_fingerprint(entry.login.refresh))
                elif verdict is not None:
                    outcome = "replaced"
                else:
                    results.append(_Written(entry, "skipped", index + 1, model.identity(existing)))
                    continue
                if not (isinstance(existing.get("recordId"), str) and js_trim(existing["recordId"])):
                    # Overwritten in place keeps its identity: a legacy row's derived id hashes the
                    # refresh token about to be replaced, so store it first (as a refresh does).
                    existing["recordId"] = derive_record_id(existing)
            # A new row takes the file's enabled flag. An existing row is enabled, as a sign-in to
            # it leaves it (and Claude Swap's rebuilt record, which drops `disabled`): writing the
            # file's `false` there could leave the pin on a disabled account.
            login = entry.login if index is None else dataclasses.replace(entry.login, enabled=True)
            revised, _, index = write_login(revised, login, index, now_ms)
            row = revised["accounts"][index]
            if row.get("cooldownReason") == "auth-failure":
                # New credential material: the auth-failure verdict no longer applies (as the
                # router does when it adopts a rotated credential).
                row.pop("coolingDownUntil", None)
                row.pop("cooldownReason", None)
            written.add(index)
            results.append(_Written(entry, outcome, index + 1, model.identity(row), verdict, same_generation))
        if not written:
            return None
        if fresh and isinstance(active_number, int) and not isinstance(active_number, bool):
            # Claude Swap seeds a home with no active account from the file's active account, at the
            # slot it resolved to. Here: the cursors (activeIndex and every family) point at the
            # row that entry was written to. Never the pin (the file carries no mode, and a pin has
            # no fallback) and never the generation. A pool that had accounts keeps its selection.
            seeded = [result.slot - 1 for result in results if result.entry.number == active_number]
            if seeded:
                revised["activeIndex"] = seeded[-1]
                revised["activeIndexByFamily"] = {family: seeded[-1] for family in schema.MODEL_FAMILIES}
        # A saved pool is normalized on every read: a row the dedupe would merge would silently
        # disappear on the next read, so refuse such an import instead.
        normalized = schema.normalize(json.loads(schema.serialize(revised)))
        if normalized is None or len(normalized["accounts"]) != len(revised["accounts"]):
            raise TransferError("the import would merge two saved accounts; nothing was imported")
        # A written row sharing its identity (record id and workspace) with another could not be told
        # apart from it by any edit. (A pool that already holds such a pair is not this import's.)
        identities = [model.identity(row) for row in revised["accounts"]]
        if any(identities.count(identities[index]) > 1 for index in written):
            raise TransferError("the import would give two saved accounts the same identity (a record id already "
                                "saved here, on another account); nothing was imported")
        return revised

    try:
        saved = store.transaction(change)
    except store.PoolUnreadable as error:
        raise BackendError(UNREADABLE) from error
    except (PoolLockError, OSError) as error:
        raise BackendError(IMPORT_BUSY) from error

    from .local import LocalBackend
    written = [result for result in results if result.outcome != "skipped"]
    counts = {outcome: sum(1 for result in results if result.outcome == outcome)
              for outcome in ("imported", "overwrote", "replaced", "skipped")}
    for result in results:
        email = result.entry.email
        if result.outcome == "skipped":
            _eprint(f"Skipped {email} (already exists, use --force)")
            continue
        if result.outcome in ("overwrote", "replaced"):
            # Claude Swap warns that a live session keeps the pre-import credentials. A session's
            # router re-reads the pool on every request, so here it changes login at once.
            pids = LocalBackend.live_session_pids(result.key)
            if pids:
                warning(f"Warning: {email} (slot {result.slot}) has a live session-mode Codex instance "
                        f"(PID {', '.join(map(str, pids))}); it uses the imported login from its next request.",
                        file=sys.stderr)
        if result.outcome == "overwrote":
            _eprint(f"Overwrote {email} (slot {result.slot})")
            if result.verdict is not None:
                _eprint("  └ cleared this slot's stored dead-token verdict")
                if result.same_generation:
                    _eprint("  └ this import holds the same credential generation the verdict condemned; another "
                            "permanent auth failure will mark it dead again — recover with a newer export or a "
                            f"re-login (coswap add {result.slot})")
        elif result.outcome == "replaced":
            why = "needed sign-in" if result.verdict == "needs-sign-in" else "was quarantined"
            _eprint(f"Replaced {email} (slot {result.slot} {why}: refresh token dead)")
        else:
            _eprint(f"Imported {email} → slot {result.slot}")

    _write_aliases(written, saved)
    keys = [result.key for result in written]
    try:
        from .usage_store import UsageStore
        UsageStore().clear_failures(keys)
        release_quarantines(keys)
    except Exception as error:  # noqa: BLE001 - the import has committed; a stale verdict self-heals
        _logger.warning("Could not clear the imported accounts' old failure state (%s)", type(error).__name__)

    summary = f"Done: {counts['imported']} imported, {counts['overwrote']} overwritten, {counts['skipped']} skipped"
    if counts["replaced"]:
        summary += f", {counts['replaced']} replaced (dead token)"
    _eprint(summary)
    _logger.debug("Import: %d imported, %d overwritten, %d skipped, %d replaced", counts["imported"],
                 counts["overwrote"], counts["skipped"], counts["replaced"])

    # Claude Swap points at `switch-to N --force` when the import rewrote the live login's stored
    # copy. Codex has no live copy to activate: the routers read the pool on every request, so the
    # selected account whose saved login was replaced uses it from its next request.
    selected = model.selected_index(saved)
    if selected is not None and 0 <= selected < len(saved["accounts"]):
        selected_key = model.identity(saved["accounts"][selected])
        hit = next((result for result in written
                    if result.key == selected_key and result.outcome in ("overwrote", "replaced")), None)
        if hit is not None:
            _eprint(f"Note: {hit.entry.email} is the selected account — managed Codex sessions use the imported "
                    "login from their next request; no switch is needed.")


def _write_aliases(written: list[_Written], pool: Mapping[str, Any]) -> None:
    """Each written account takes the file's alias (or none), as Claude Swap's rebuilt record does.
    Uniqueness is checked again under the metadata lock, against the pool as saved."""
    if not written:
        return
    others = {model.identity(account): slot for slot, account in enumerate(pool["accounts"], start=1)}

    def apply(records: dict[str, dict[str, Any]]) -> bool:
        changed = False
        for result in written:
            record = records.setdefault(result.key, {})
            alias = result.entry.alias
            if alias is not None:
                taken = any(isinstance((records.get(key) or {}).get("alias"), str)
                            and records[key]["alias"].strip().lower() == alias
                            for key in others if key != result.key)
                if taken:
                    _eprint(f"Warning: alias '{alias}' for {result.entry.email} already used by an existing "
                            "account, dropping the imported alias")
                    alias = None
            if alias is None:
                changed = record.pop("alias", None) is not None or changed
            elif record.get("alias") != alias:
                record["alias"] = alias
                changed = True
        return changed

    try:
        AccountsMeta().update(apply)
    except MetadataError as error:
        # The pool has committed; say so rather than make the import look undone.
        warning(f"Warning: the accounts were imported but their aliases were not saved: {error}", file=sys.stderr)


# import-usage


def _parse_payload(text: str, label: str) -> dict:
    """A JSON string that should decode to an object."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TransferError(f"{label} is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise TransferError(f"{label} must be a JSON object")
    return parsed


# The window lengths the list --json keys name (`usage_to_json`), for pace.
_WINDOW_LENGTH_S = {"fiveHour": 5 * 3600.0, "sevenDay": 7 * 86400.0}


def _window_from_json(window: object, label: str) -> Window | None:
    """Claude Swap's _window_from_json for a 5h/7d window: ``pct`` a non-negative number or null (a
    window reported without a figure, which carries no reading here), ``resetsAt`` an ISO-8601 time."""
    if not isinstance(window, dict):
        raise ValueError(f"{label} must be an object")
    pct = window.get("pct")
    if "pct" in window and pct is None:
        return None
    if not is_finite_number(pct) or pct < 0:
        raise ValueError(f"{label}.pct must be a non-negative number or null")
    reset_ms = None
    resets_at = window.get("resetsAt")
    if resets_at is not None:
        if not isinstance(resets_at, str):
            raise ValueError(f"{label}.resetsAt must be an ISO-8601 string")
        try:
            parsed = datetime.fromisoformat(resets_at)
        except ValueError:
            raise ValueError(f"{label}.resetsAt is not an ISO-8601 time: {resets_at!r}") from None
        if parsed.tzinfo is None:
            raise ValueError(f"{label}.resetsAt is not an ISO-8601 time: {resets_at!r}")
        reset_ms = parsed.timestamp() * 1000
    return Window(float(pct), reset_ms, _WINDOW_LENGTH_S[label])


def usage_from_json(usage: object, plan: object = None) -> Quota:
    """A ``usage`` object from ``list --json`` back into a reading (Claude Swap's usage_from_json).

    What the endpoint measured comes back (each window's ``pct`` and ``resetsAt``); what was derived
    at serialization (countdown, clock, pace) is dropped. ``plan`` is the row's ``plan`` object,
    whose ``planType`` names the plan. Raises ValueError on anything malformed, so an importer can
    refuse a document before writing any of it."""
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    windows = {label: _window_from_json(usage[label], label) for label in ("fiveHour", "sevenDay") if label in usage}
    if not any(windows.values()):
        raise ValueError("usage carries no windows")
    plan_type = plan.get("planType") if isinstance(plan, dict) else None
    plan_type = js_trim(model.clean(plan_type))[:40] or None if isinstance(plan_type, str) else None
    return Quota(observed_at=0.0, five_hour=windows.get("fiveHour"), weekly=windows.get("sevenDay"),
                 plan_type=plan_type)


def server_ids(account: Mapping[str, Any]) -> tuple[str, str, str]:
    """An account's server-side ids, the same on every machine that signed in to it: the email, the
    ChatGPT account id and the selected workspace id (``list --json``'s ``email``, ``accountId`` and
    ``workspaceId``)."""
    account_id = account.get("accountId")
    return (sanitize_email(account.get("email")) or "", js_trim(account_id) if isinstance(account_id, str) else "",
            model.ref(account).workspace)


def import_usage(source: str, hold_s: float | None = None) -> None:
    """Adopt usage readings another machine took, from its ``coswap list --json``.

    Each row with decision-grade usage (``usageStatus`` "ok") is matched to a saved account by its
    server-side ids (``server_ids``) and handed to ``UsageStore.adopt`` with ``usageAgeSeconds`` as its
    age. Rows without usage, and accounts not saved here, are skipped. With ``hold_s``, no collector
    on this machine fetches the matched accounts for that long; 0 lifts an earlier hold.
    """
    if source == "-":
        text = sys.stdin.read()
    else:
        in_path = Path(source).expanduser()
        if not in_path.exists():
            raise TransferError(f"usage file not found: {in_path}")
        if in_path.is_dir():
            raise TransferError(f"usage file must be a file path, not a directory: {in_path}")
        try:
            text = in_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise TransferError(f"could not read {in_path}: {getattr(error, 'strerror', None) or type(error).__name__}") \
                from error

    document = _parse_payload(text, "usage document")
    version = document.get("schemaVersion")
    if isinstance(version, bool) or version != JSON_SCHEMA_VERSION:
        raise TransferError(f"unsupported usage document schemaVersion: {_shown(version)} "
                            f"(expected {JSON_SCHEMA_VERSION}, as printed by 'coswap list --json')")
    rows = document.get("accounts")
    if not isinstance(rows, list):
        raise TransferError("usage document has no accounts list")

    # Validate every row before adopting any, as import does.
    pool = _read_pool()
    local = pool["accounts"] if pool else []
    local_ids = [server_ids(account) for account in local]
    readings: dict[str, tuple[Quota, float]] = {}
    matched: dict[str, tuple[int, str]] = {}
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            raise TransferError("each account row must be a JSON object")
        email = row.get("email")
        account_id = row.get("accountId") or ""
        workspace_id = row.get("workspaceId") or ""
        if not isinstance(email, str) or not email or not isinstance(account_id, str) \
                or not isinstance(workspace_id, str):
            raise TransferError("each account row needs an email, an accountId and a workspaceId")
        if row.get("usageStatus") != "ok":
            skipped += 1
            continue
        age_s = row.get("usageAgeSeconds")
        if not is_finite_number(age_s) or age_s < 0:
            raise TransferError(f"usageAgeSeconds for {email} must be a non-negative number")
        try:
            reading = usage_from_json(row.get("usage"), row.get("plan"))
        except ValueError as exc:
            raise TransferError(f"usage for {email}: {exc}") from None
        wanted = (email.strip().lower(), js_trim(account_id), js_trim(workspace_id))
        hits = [index for index, ids in enumerate(local_ids) if ids == wanted]
        if len(hits) != 1:
            # Not saved here, or (never in a normalized pool) more than one account: skip it rather
            # than guess.
            skipped += 1
            continue
        account_key = model.identity(local[hits[0]])
        if account_key in readings:
            raise TransferError(f"duplicate account in usage document: {email} "
                                f"(workspace={js_trim(workspace_id) or 'none'})")
        readings[account_key] = (reading, float(age_s))
        matched[account_key] = (hits[0] + 1, email)

    from .usage_store import UsageStore
    adopted = UsageStore().adopt(readings, hold_s=hold_s)
    for account_key, (slot, email) in matched.items():
        if account_key in adopted:
            _eprint(f"Adopted usage for {email} → slot {slot}")
        else:
            _eprint(f"Kept slot {slot}'s own reading for {email}: it is newer")
    summary = f"Done: {len(adopted)} adopted, {len(readings) - len(adopted)} kept, {skipped} skipped"
    if hold_s is not None and readings:
        summary += f"; fetching held for up to {hold_s:.0f}s" if hold_s > 0 else "; holds lifted"
    _eprint(summary)
    _logger.debug("Import-usage: %d adopted, %d kept, %d skipped", len(adopted), len(readings) - len(adopted),
                  skipped)


__all__ = ["FORMAT_VERSION", "LOGIN_FIELDS", "RUNTIME_FIELDS", "TransferError", "export_accounts", "import_accounts",
           "import_usage", "server_ids", "usage_from_json"]

