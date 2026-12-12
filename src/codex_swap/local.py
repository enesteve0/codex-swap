"""The real backend: the shared pool, upstream's runtime files, live usage and sign-in.

Every surface's edits come through here, so two of Claude Swap's refusals live here too
(realiti4/claude-swap, MIT): the run-session guard (``_refuse_session_shell``, at the edits Claude Swap
guards: the switch family, add, remove, swap, move and the alias setters) and the live-session check
before an account is removed (``_ensure_no_live_session``).
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import math
import sys
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Mapping

from . import model, sessions, settings
from .accounts_meta import (AccountMeta, AccountsMeta, MetadataError, normalize_account_priority,
                            normalize_account_threshold, normalize_alias)
from .backend import THEMES, BackendError, Snapshot, Theme
from .logging_config import log_switch
from .model import (AccountRef, Operation, Quota, Row, SelectionError, key, mutate, place_windows, ref, rows,
                    selected_index)
from .pool import store
from .pool.lock import PoolLockError

UNREADABLE = "Saved account storage could not be validated."
BUSY = "Could not save the account change. Try again after other Codex account operations finish."
NO_ACCOUNTS = "There are no saved accounts. Use Add account first."
STALE = "The selected account or workspace has changed. Reopen the account list."
LIVE_SESSION = ("{account} has a live session-mode Codex instance (PID {pids}). "
                "Exit it first, then retry {action}.")

# The edits Claude Swap refuses inside a session shell: the switch family (its _perform_switch; `auto`
# is Codex's way back to automatic selection, which changes the selection too) and remove. Its
# threshold, priority and enable/disable setters are not guarded, so neither are they here.
_GUARDED = frozenset({"switch", "auto", "remove"})

_logger = logging.getLogger("codex-swap")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _selected_slot(pool: Mapping[str, Any]) -> int | None:
    """The selected entry's slot (1-based), or None."""
    index = selected_index(pool)
    accounts = pool.get("accounts") or []
    return index + 1 if index is not None and 0 <= index < len(accounts) else None


def _read() -> dict[str, Any] | None:
    try:
        return store.read_pool()
    except store.PoolUnreadable as error:
        raise BackendError(UNREADABLE) from error


def _cached_quota(entry: Mapping[str, Any] | None) -> Quota | None:
    """Map one cached status entry ({updatedAt, primary, secondary}) to a Quota."""
    if not entry:
        return None
    observed = entry.get("updatedAt")
    if not isinstance(observed, (int, float)) or isinstance(observed, bool) or not math.isfinite(observed):
        return None

    def reading(window: object) -> dict[str, Any] | None:
        if not isinstance(window, dict):
            return None
        return {"used_percent": window.get("usedPercent"), "reset_at_ms": window.get("resetAtMs"),
                "minutes": window.get("windowMinutes")}

    windows = place_windows([reading(entry.get("primary")), reading(entry.get("secondary"))])
    return Quota(observed_at=observed, five_hour=windows.get("five_hour"), weekly=windows.get("weekly"))


@dataclass(frozen=True)
class AccountUsage:
    """One account's usage for a listing: the usage store's entry and codex-multi-auth's cached quota."""

    entry: Any  # usage_store.UsageEntry (imported lazily with the store)
    cached: Quota | None = None

    def display(self, now_s: float) -> Quota | None:
        """What a listing shows: the newer of the stored reading and the cached quota, marked stale
        after a failed request (the dashboard's merge)."""
        from .usage_store import merge_quota
        return merge_quota(self.entry.display_quota(now_s), self.cached)

    def decision(self, now_s: float) -> tuple[Quota | str | None, float | None]:
        """``(value, observed_s)`` for a decision or a script: the usage store's decision value (a
        sentinel, a trusted reading, or None), unless codex-multi-auth's cached quota is newer and
        still recent enough to trust."""
        from .usage_store import STALE_OK_S
        value = self.entry.decision_value()
        if isinstance(value, str):
            return value, None
        observed = self.entry.fetched_at if value is not None else None
        cached = self.cached
        if (cached is not None and not cached.unavailable and (cached.five_hour or cached.weekly)
                and now_s - cached.observed_at / 1000 <= STALE_OK_S
                and (value is None or cached.observed_at > value.observed_at)):
            return cached, cached.observed_at / 1000
        return value, observed


@dataclass(frozen=True)
class DuplicateLogin:
    """Two saved entries that provably authenticate as the same login (Claude Swap's duplicate
    detection): the same refresh token ("credential"), or the same user in the same workspace
    ("identity")."""

    first: int
    second: int
    email: str
    kind: str


class LocalBackend:
    def snapshot(self) -> Snapshot:
        pool = _read()
        if not pool:
            return Snapshot(accounts=[], selected=None, last_routed=None, mode="automatic")
        now = _now_ms()
        items = self.with_meta(rows(pool["accounts"], now))
        index = selected_index(pool)
        selected = items[index] if index is not None and 0 <= index < len(items) else None
        mode = "pinned" if isinstance(pool.get("pinnedAccountIndex"), int) else "automatic"
        from .runtime_state import read_runtime_state
        runtime = read_runtime_state(pool, now_ms=now)
        routed = runtime.in_use_index
        if routed is None:  # The most recent recorded inference, as the TypeScript app did.
            times = [(at, i) for i, at in enumerate(runtime.last_inference_at) if isinstance(at, (int, float)) and at > 0]
            routed = max(times)[1] if times else None
        last_routed = items[routed] if routed is not None and 0 <= routed < len(items) else None
        quotas = {}
        for row, entry in zip(items, runtime.cached_quota):
            quota = _cached_quota(entry)
            if quota:
                quotas[key(row.ref)] = quota
        return Snapshot(accounts=items, selected=selected, last_routed=last_routed, mode=mode, quotas=quotas)

    @staticmethod
    def with_meta(items: list[Row]) -> list[Row]:
        """Rows carrying their alias and own threshold from accounts.json (an unreadable file reads as
        neither)."""
        meta = AccountsMeta().load(key(row.ref) for row in items)
        return [dataclasses.replace(row, alias=found.alias, threshold=found.policy.threshold)
                if (found := meta[key(row.ref)]).alias or found.policy.threshold is not None else row
                for row in items]

    def metadata(self, items: list[Row]) -> dict[str, AccountMeta]:
        """Alias, threshold and priority per row, keyed by model.key(row.ref)."""
        return AccountsMeta().load(key(row.ref) for row in items)

    # Usage

    def _collect(self, cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
                 only: Collection[str] | None = None) -> dict[str, AccountUsage]:
        from .runtime_state import read_runtime_state
        from .usage_store import UsageStore, collect_usage
        pool = _read()
        if not pool:
            return {}
        accounts = pool["accounts"]
        index = selected_index(pool)
        active = key(ref(accounts[index])) if index is not None and 0 <= index < len(accounts) else None
        policy = settings.load_settings()
        entries = collect_usage(UsageStore(), accounts, cancel, force=force, active_key=active,
                                threshold=policy.threshold, weekly_threshold=policy.weekly_threshold,
                                on_fetch=on_fetch, only=only)
        cached = {key(ref(account)): _cached_quota(entry)
                  for account, entry in zip(accounts, read_runtime_state(pool, now_ms=_now_ms()).cached_quota)}
        return {account_key: AccountUsage(entry, cached.get(account_key)) for account_key, entry in entries.items()}

    def usage(self, cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict[str, Quota]:
        from .usage_store import failure_kind
        now = time.time()
        found = {}
        only: Collection[str] | None = () if store_only else None
        for account_key, account_usage in self._collect(cancel, force=force, on_fetch=on_fetch, only=only).items():
            quota = account_usage.display(now)
            entry = account_usage.entry
            if quota is not None and quota.plan_type is None and entry.plan_type and entry.fetched_at is not None:
                # A newer cached quota names no plan: keep the stored reading's, with its own time, as
                # `coswap list` shows it.
                quota = dataclasses.replace(quota, plan_type=entry.plan_type, plan_at=entry.fetched_at * 1000)
            # The last failure, for "usage unavailable · …" or the usage endpoint's refusal of the
            # login, unless another sentinel says why instead, as `coswap list` words it
            # (switcher.usage_lines). A refusal's sentinel is the refusal itself.
            # An expired token the engine could not refresh for good shows that failure, as `list` does.
            from .switcher import stuck_refresh
            kind = (failure_kind(entry.last_error) if entry.sentinel in (None, entry.auth_failure)
                    or stuck_refresh(entry) is not None else None)
            if quota is not None and kind is not None:
                quota = dataclasses.replace(quota, last_error=kind, error_code=entry.error_code)
            if quota is not None:
                found[account_key] = quota
        return found

    def account_usage(self, cancel: threading.Event | None = None, *,
                      only: Collection[str] | None = None) -> dict[str, AccountUsage]:
        """Every account's usage for `list`, `status` and the switch strategies, from one store pass
        that fetches only what is due (``only`` limits what may be fetched)."""
        return self._collect(cancel or threading.Event(), only=only)

    def switch_decisions(self, items: list[Row], *, store_only: bool = False) -> dict[str, Quota | str | None]:
        """The value each account's usage-aware switch is decided on (``AccountUsage.decision``), from
        one store pass that fetches only what is due: what `switch --strategy` and the dashboard's
        Best pick compare. ``store_only`` reads the store without any request (bare rotation, which
        only skips the logins the usage endpoint refused)."""
        from .usage_store import UsageEntry
        now = time.time()
        found = self.account_usage(only=() if store_only else None)
        return {key(row.ref): (found.get(key(row.ref)) or AccountUsage(UsageEntry())).decision(now)[0]
                for row in items}

    # The auto-switch engine (the dashboard's Auto screen)

    def auto_engine(self, on_event: Callable[[Any], None], *, source: Any = None) -> Any:
        """A dry-run auto-switch engine over the shared pool and usage store, with the saved settings.
        The Auto screen runs it in a thread while the screen is up and goes live only on request.
        ``source`` replaces the engine's view of the pool (tests inject their usage fetcher there)."""
        from .autoswitch import AutoSwitchEngine
        return AutoSwitchEngine(source, settings.load_settings(), on_event, dry_run=True)

    # Edits

    def change(self, action: Operation, target: AccountRef | None) -> None:
        if action in _GUARDED:
            sessions.refuse_session_shell()
        if action == "remove" and target is not None:
            self.remove(target)
            return
        slots: dict[str, int | None] = {}

        def edit(pool: dict[str, Any]) -> dict[str, Any]:
            revised = mutate(pool, action, target, _now_ms())
            slots.update(before=_selected_slot(pool), after=_selected_slot(revised))
            return revised

        self._edit(edit)
        if action == "switch" and target is not None:
            after = slots.get("after")
            if after is not None:
                log_switch(slots.get("before"), after)
            self._replan_new_active(target)

    def remove(self, target: AccountRef) -> int:
        """Remove a saved account (``mutate("remove")``): refused inside a session shell and while a
        ``coswap run`` session holds the account. Drops its ``accounts.json`` metadata and, as Claude
        Swap's ``_prune_mappings`` does, its directory mappings. Returns how many mappings went."""
        sessions.refuse_session_shell()
        self.refuse_live_session(target, "remove")
        self._edit(lambda pool: mutate(pool, "remove", target, _now_ms()))
        return self._forget(target)

    @staticmethod
    def live_session_pids(account_key: str) -> list[int]:
        """The live ``coswap run`` sessions whose session account is this one (Claude Swap's
        ``_live_session_pids``): ``refuse_live_session`` refuses on it, and ``coswap import`` warns
        about it when it overwrites the account's login. A session that follows the shared pool holds
        no account."""
        return sessions.live_pids_for(account_key)

    def refuse_live_session(self, target: AccountRef, action: str) -> None:
        """Claude Swap's ``_ensure_no_live_session``: refuse to remove or displace an account while a
        ``coswap run`` session has it as its session account."""
        pids = self.live_session_pids(key(target))
        if not pids:
            return
        pool = _read()
        found = next((row for row in rows(pool["accounts"], _now_ms()) if row.ref == target), None) if pool else None
        account = f"Account-{found.slot} ({found.email})" if found else "This account"
        raise BackendError(LIVE_SESSION.format(account=account, pids=", ".join(map(str, pids)), action=action))

    @staticmethod
    def _forget(target: AccountRef) -> int:
        """Drop a removed account's metadata and directory mappings. Best-effort: the removal has
        already committed, a stale metadata key only keeps an alias nobody can select, and a stale
        mapping launches the default account with a notice. Returns how many mappings went."""
        from .mappings import MappingStore
        try:
            AccountsMeta().drop(key(target))
        except (MetadataError, OSError) as error:
            _logger.warning("Could not drop the removed account's settings (%s)", type(error).__name__)
        try:
            return MappingStore().prune_account(key(target))
        except (BackendError, OSError) as error:
            _logger.warning("Could not drop the removed account's directory mappings (%s)", type(error).__name__)
            return 0

    @staticmethod
    def _replan_new_active(target: AccountRef) -> None:
        """Pull the newly selected account's poll plan to the active floor (usage_store.replan_new_active)."""
        from .usage_store import UsageStore, replan_new_active
        try:
            replan_new_active(UsageStore(), key(target))
        except Exception as error:  # noqa: BLE001 - never turn a committed switch into a failure
            _logger.warning("Post-switch poll re-plan failed (switch itself succeeded): %s", type(error).__name__)

    def swap(self, first: AccountRef, second: AccountRef) -> None:
        """Exchange two saved entries' slots, re-matching both inside the transaction. A session that
        has either account keeps it: the router finds it by identity."""
        sessions.refuse_session_shell()
        self._edit(lambda pool: model.swap(pool, first, second))

    def move(self, target: AccountRef, slot: int) -> None:
        """Move one saved entry to `slot` (1-based), re-matching it inside the transaction."""
        sessions.refuse_session_shell()
        self._edit(lambda pool: model.move(pool, target, slot))

    def replace(self, occupant: AccountRef, target: AccountRef, slot: int) -> int:
        """`add --slot`'s overwrite, in one transaction: remove ``occupant`` (``mutate("remove")``,
        whose rules decide the generation bump), then move ``target`` to ``slot``, or to the last slot
        when the removal left fewer. Refused while a session holds the occupant; its metadata and
        directory mappings are dropped. Returns how many mappings went."""
        sessions.refuse_session_shell()
        self.refuse_live_session(occupant, "the operation")
        self._edit(lambda pool: model.replace(pool, occupant, target, slot, _now_ms()))
        return self._forget(occupant)

    @staticmethod
    def _edit(edit: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """Apply a pure pool edit in one transaction, with every failure as a BackendError."""
        if _read() is None:
            raise BackendError(NO_ACCOUNTS)
        try:
            store.transaction(edit)
        except SelectionError as error:
            raise BackendError(str(error)) from error
        except store.PoolUnreadable as error:
            raise BackendError(UNREADABLE) from error
        except (PoolLockError, OSError) as error:
            raise BackendError(BUSY) from error

    # Per-account metadata (accounts.json), checked against the current pool

    def _live_rows(self, target: AccountRef) -> list[Row]:
        pool = _read()
        if not pool or not pool["accounts"]:
            raise BackendError(NO_ACCOUNTS)
        items = rows(pool["accounts"], _now_ms())
        if target not in [row.ref for row in items]:
            raise BackendError(STALE)
        return items

    def set_alias(self, target: AccountRef, alias: str | None) -> tuple[bool, str | None]:
        """Set (or with None clear) an account's alias. Returns (changed, the normalized alias).

        The alias must be unique among the current pool's accounts, checked under the metadata lock.
        """
        normalized = None
        if alias is not None:
            try:
                normalized = normalize_alias(alias)
            except ValueError as error:
                raise BackendError(str(error)) from error
        sessions.refuse_session_shell()
        items = self._live_rows(target)
        target_key = key(target)
        others = {key(row.ref): row.slot for row in items if row.ref != target}

        def apply(records: dict[str, dict[str, Any]]) -> bool:
            if normalized is not None:
                for other_key, slot in others.items():
                    other = records.get(other_key) or {}
                    stored = other.get("alias")
                    if isinstance(stored, str) and stored.strip().lower() == normalized:
                        raise MetadataError(f"Alias '{normalized}' is already used by account {slot}")
            record = records.setdefault(target_key, {})
            if normalized is None:
                return record.pop("alias", None) is not None
            if record.get("alias") == normalized:
                return False
            record["alias"] = normalized
            return True

        return AccountsMeta().update(apply), normalized

    def alias_holder(self, alias: str, items: list[Row]) -> Row | None:
        """The current row holding ``alias`` (normalized), if any."""
        meta = self.metadata(items)
        return next((row for row in items if meta[key(row.ref)].alias == alias), None)

    def set_threshold(self, target: AccountRef, value: object | None) -> tuple[bool, AccountMeta]:
        """Set (or with None clear) the per-account switch-away threshold, validated before any
        write. Returns (changed, the metadata before the change)."""
        normalized = None if value is None else self._validated(normalize_account_threshold, value)
        self._live_rows(target)
        before = AccountsMeta().load([key(target)])[key(target)]
        return AccountsMeta().set_field(key(target), "threshold", normalized), before

    def set_priority(self, target: AccountRef, value: object | None) -> tuple[bool, int]:
        """Set a priority tier; None or 0 removes it. Returns (changed, the tier now in effect)."""
        normalized = 0 if value is None else self._validated(normalize_account_priority, value)
        self._live_rows(target)
        return AccountsMeta().set_field(key(target), "priority", normalized or None), normalized

    @staticmethod
    def _validated(normalize: Callable[[object], Any], value: object) -> Any:
        try:
            return normalize(value)
        except ValueError as error:
            raise BackendError(str(error)) from error

    # Duplicate logins

    def duplicate_logins(self) -> list[DuplicateLogin]:
        """Entries that provably authenticate as the same login: an identical refresh token, or the
        same user and workspace on two entries. Tokens are compared by hash and never returned."""
        from .usage import _claims, workspace_id
        pool = _read()
        if not pool:
            return []
        found: list[DuplicateLogin] = []
        by_token: dict[str, int] = {}
        by_identity: dict[tuple[str, str], int] = {}
        for slot, account in enumerate(pool["accounts"], start=1):
            email = model.clean(account.get("email") or "Saved account")
            token = account.get("refreshToken")
            if isinstance(token, str) and token.strip():
                digest = hashlib.sha256(token.strip().encode()).hexdigest()
                if digest in by_token:
                    found.append(DuplicateLogin(by_token[digest], slot, email, "credential"))
                else:
                    by_token[digest] = slot
            claims = _claims(account.get("accessToken"))
            user = claims.get("chatgpt_user_id") or claims.get("user_id")
            workspace = workspace_id(account)
            if isinstance(user, str) and user and workspace:
                identity = (user, workspace)
                if identity in by_identity:
                    found.append(DuplicateLogin(by_identity[identity], slot, email, "identity"))
                else:
                    by_identity[identity] = slot
        return found

    # Sign-in

    def sign_in(self, target: AccountRef | None, *,
                check: Callable[[AccountRef, dict[str, Any]], None] | None = None) -> Any:
        """Browser sign-in in the terminal; returns auth.login.SignInResult (the entry written). Refused
        inside a session shell before the browser opens."""
        sessions.refuse_session_shell()
        if not sys.stdin.isatty():
            raise BackendError("Sign-in requires an interactive terminal.")
        from .auth.login import sign_in_result
        return sign_in_result(target, check=check)

    # Theme

    def theme(self) -> Theme:
        """``ui.theme``: dark, light or auto (a saved "system" reads as auto)."""
        return settings.load_ui_settings().theme  # type: ignore[return-value]

    def set_theme(self, theme: Theme) -> None:
        if theme not in THEMES:
            raise ValueError(f"unknown theme {theme!r}")
        settings.set_setting("ui.theme", theme)
