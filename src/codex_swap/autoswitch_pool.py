"""The auto-switch engine's view of the shared pool and the usage store (``autoswitch.py``).

Claude Swap's engine composes its ``ClaudeAccountSwitcher`` (realiti4/claude-swap, MIT); this is
the Codex equivalent, with the methods the engine calls on it:

- Accounts are named by their identity, ``model.identity(account)``, so a reorder or a token
  refresh never hands one account's state to another. Slot numbers appear only in events.
- The active account is the selected one (``model.selected_index``): the pin, else the router's
  codex cursor.
- "Switchable" is enabled AND routable: the router's own eligibility for a pin
  (``model.unroutable``: Ready, no rate-limit marker or cooldown it honours), because a pin has no
  fallback. Claude Swap's "disabled" accounts become the ones held out of routing for now.
- Usage comes only from the usage store (``usage_store.collect_usage`` in the engine's explicit
  fetch mode); a switch is the ``autoswitch`` pool op; handing a pin back is ``restore-auto``.
- A target is freshened through ``auth.refresh.ensure_fresh`` (the shared refresh lease); Codex's
  own ``auth.json`` is never written, and is read only so a login that is also Codex's own is left
  for Codex to refresh. A live engine also freshens an expired account before reading its usage
  (``refresh_expired``), as Claude Swap's collection does.

``load()`` reads the pool once per tick; every other read answers from that snapshot, so one tick
decides on one pool. The one exception is a credential this engine freshened, which replaces its
row in the snapshot. Writes re-read the pool inside its transaction and re-match by identity.
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

from . import model, sessions
from .accounts_meta import AccountPolicy, AccountsMeta
from .auth import refresh
from .json_output import account_ref
from .logging_config import log_switch
from .pool import paths, store
from .proxy import policy
from .usage import FetchOutcome, request_blocker
from .usage_store import UsageEntry, UsageStore, collect_usage, credential_fingerprint, replan_new_active

# Freshen targets whose access token expires within this window (Claude Swap's number): the
# routers refresh a token one minute before it expires, so a target switched to is never one a
# router must refresh on its first request.
FRESHEN_BUFFER_MS = 10 * 60 * 1000

# How long one tick's refreshes of expired accounts may run (counted from ``load()``) before the
# rest wait for the next tick. They run one at a time, and each can take a lease wait plus a token request; without a cap a
# stalled token endpoint could stretch one tick past a live loop's heartbeat gap (TICK_BUDGET_S).
REFRESH_BUDGET_S = 120.0

# The usage store's sentinel for an expired saved access token (usage.request_blocker).
USAGE_TOKEN_EXPIRED = "token-expired"

# How a refresh before a usage read settles that read's claim. Claude Swap's collection records a
# failed refresh as the read's failure ("invalid_grant", "consume-busy", "refresh-failed"), so the
# row's backoff keeps a failing account out of the due set between attempts. A refresh, or a live
# session's skip, only releases the claim, which has already stamped the attempt.
_REFRESH_OUTCOMES = {
    "ok": FetchOutcome(skipped="refreshed"),
    "skip-live-session": FetchOutcome(skipped="live-session"),
    "invalid_grant": FetchOutcome(error="invalid_grant"),
    "lease-orphaned": FetchOutcome(error="lease-orphaned"),
    "codex-login": FetchOutcome(error="codex-login"),
    "lease-busy": FetchOutcome(error="lease-busy"),
    "transient": FetchOutcome(error="refresh-failed"),
}


def token_fingerprint(token: object) -> str | None:
    """A hash of a saved refresh token, to tell one credential generation from the next (the
    quarantine's ``refreshTokenFingerprint``, Claude Swap's ``credential_fingerprint``). Never the
    token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if isinstance(token, str) and token else None


@dataclass(frozen=True)
class SwitchResult:
    """A committed engine pin: the account selected before it and the target, as event refs, plus
    the identity of the account selected before (``None`` when nothing was)."""

    from_ref: dict | None
    to_ref: dict
    from_key: str | None


@dataclass(frozen=True)
class Restored:
    """An engine pin handed back to automatic selection."""

    key: str
    ref: dict


class PoolSource:
    def __init__(self, *, pool_path: str | None = None, usage_store: UsageStore | None = None,
                 fetch: Callable[..., Any] | None = None, meta: AccountsMeta | None = None,
                 live_sessions: Callable[[], list[dict[str, Any]]] = sessions.live_sessions,
                 freshen: Callable[..., Any] | None = None, clock: Callable[[], float] = time.time) -> None:
        # Fixed at construction, like the engine's state file: an engine works on one pool.
        self.pool_path = pool_path or paths.pool_path()
        self.clock = clock
        self.store = usage_store or UsageStore(clock=clock)
        self._fetch = fetch
        self._meta = meta or AccountsMeta()
        self._live_sessions = live_sessions
        self._freshen = freshen
        self._refresh_deadline: float | None = None  # set by load(), once per tick
        self._poll_inputs: tuple[float, float | None] = (90.0, None)
        # (pool, rows, identities), replaced as one value so a reader on another thread (a session
        # threshold change) never pairs one read's identities with another's rows.
        self._snapshot: tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]] = (None, [], [])

    # The snapshot

    def load(self) -> None:
        """Read the pool once for this tick, and start the tick's refresh budget. Raises
        store.PoolUnreadable when it cannot be read."""
        pool = store.read_pool(self.pool_path)
        accounts = list(pool["accounts"]) if pool else []
        self._snapshot = (pool, accounts, [model.identity(account) for account in accounts])
        self._refresh_deadline = time.monotonic() + REFRESH_BUDGET_S

    @property
    def _pool(self) -> dict[str, Any] | None:
        return self._snapshot[0]

    @property
    def _accounts(self) -> list[dict[str, Any]]:
        return self._snapshot[1]

    @property
    def _keys(self) -> list[str]:
        return self._snapshot[2]

    def _now_ms(self) -> float:
        return self.clock() * 1000

    def _index(self, account_key: str) -> int | None:
        try:
            return self._keys.index(account_key)
        except ValueError:
            return None

    def _account(self, account_key: str) -> dict[str, Any] | None:
        _, accounts, keys = self._snapshot
        return accounts[keys.index(account_key)] if account_key in keys else None

    def keys(self) -> list[str]:
        return list(self._keys)

    def current_account(self) -> str | None:
        """The selected account: the pin, else the router's codex cursor, else the active index."""
        pool, _, keys = self._snapshot
        index = model.selected_index(pool)
        return keys[index] if index is not None and 0 <= index < len(keys) else None

    def pinned_account(self) -> str | None:
        pool, _, keys = self._snapshot
        index = policy.pinned_index(pool)
        return keys[index] if index is not None else None

    def account_email(self, account_key: str) -> str:
        account = self._account(account_key)
        return model.clean(account.get("email") or "Saved account") if account else ""

    def account_slot(self, account_key: str) -> int | None:
        index = self._index(account_key)
        return index + 1 if index is not None else None

    def account_ref(self, account_key: str) -> dict:
        return account_ref(self.account_slot(account_key), self.account_email(account_key))

    def account_policies(self) -> dict[str, AccountPolicy]:
        """Every account's per-account threshold and priority (accounts.json), in pool order."""
        keys = self._keys
        meta = self._meta.load(keys)
        return {account_key: meta[account_key].policy for account_key in keys}

    def unroutable_reason(self, account_key: str) -> str | None:
        """Why this account could not be a new pin now (not Ready, or skipped by the router)."""
        account = self._account(account_key)
        return "missing" if account is None else model.unroutable(account, self._now_ms())

    def pin_blocker(self, account_key: str) -> str | None:
        """Why the router could not serve this account as the pin now, by its own rule for a pin:
        a network-error cooldown still lets a pin through, so a brief network failure is not a
        reason to move it."""
        account = self._account(account_key)
        return "missing" if account is None else policy.pin_skip_reason(account, self._now_ms())

    def switchable_accounts(self) -> list[str]:
        """Accounts in pool order a pin could route to now (Claude Swap: switchable_account_numbers)."""
        _, accounts, keys = self._snapshot
        return [k for k, account in zip(keys, accounts) if model.unroutable(account, self._now_ms()) is None]

    def held_accounts(self) -> list[str]:
        """Accounts out of routing for now: disabled, cooling down, rate-limited or needing sign-in
        (Claude Swap: disabled_account_numbers, polled with the spare slot)."""
        switchable = set(self.switchable_accounts())
        return [k for k in self._keys if k not in switchable]

    def refresh_fingerprint(self, account_key: str) -> str | None:
        """A hash of the saved refresh token, to notice a new sign-in. Never the token itself."""
        account = self._account(account_key)
        return token_fingerprint(account.get("refreshToken")) if account else None

    def live_session_pids_for(self, account_key: str) -> list[int]:
        """The `coswap run` sessions whose session account is this one (a run that follows the shared
        pool holds none)."""
        try:
            return sessions.live_pids_for(account_key, self._live_sessions())
        except Exception:  # noqa: BLE001 - an unreadable registry holds nothing back
            return []

    # Usage

    def set_poll_policy_inputs(self, threshold: float, weekly_threshold: float | None) -> None:
        """The switch lines the usage store's planner keys on while this engine collects."""
        self._poll_inputs = (threshold, weekly_threshold)

    def usage_entries_by_account(self, fetch: Collection[str] = (), *, scheduled: bool = False,
                                 cancel: threading.Event | None = None) -> dict[str, UsageEntry]:
        """Store-backed usage per account; only accounts in ``fetch`` may be fetched (the engine's
        explicit set: a due plan beats the serve TTL, see collect_usage)."""
        accounts = self._accounts
        if not accounts:
            return {}
        threshold, weekly = self._poll_inputs
        return collect_usage(self.store, accounts, cancel or threading.Event(), active_key=self.current_account(),
                             threshold=threshold, weekly_threshold=weekly, fetch=self._fetch, only=set(fetch),
                             scheduled=scheduled)

    def replan_new_active(self, account_key: str) -> None:
        replan_new_active(self.store, account_key)

    # Freshening (live only; ensure_fresh writes the pool)

    def freshen(self, account_key: str) -> str:
        """Make sure an account's saved token outlives FRESHEN_BUFFER_MS (a target before it is
        pinned, or an expired account before its usage is read). The freshened credential replaces
        the account's row in this tick's snapshot.

        Returns "ok", "invalid_grant" (a dead refresh token: quarantine), "lease-orphaned" (an
        interrupted refresh left its lease behind, so the token is never refreshed again: quarantine
        too), "codex-login" (the refresh token is also Codex's own login, which Codex refreshes:
        quarantine until the credential changes), "lease-busy" (another process holds this login's
        refresh lease), "transient" (any other failure: try the next target, retry next tick) or
        "skip-live-session" (a `coswap run` session holds it).
        """
        account = self._account(account_key)
        if account is None:
            return "transient"
        if self.live_session_pids_for(account_key):
            return "skip-live-session"
        freshen = self._freshen or refresh.ensure_fresh  # looked up per call, so it can be replaced
        try:
            fresh = freshen(dict(account), pool_path=self.pool_path, skew_ms=FRESHEN_BUFFER_MS,
                            now_ms=int(self._now_ms()))
        except refresh.RefreshError as error:
            if error.reason == "lease_orphaned":
                return "lease-orphaned"
            if error.reason == "codex_login":
                return "codex-login"
            if error.invalidated:
                return "invalid_grant"
            return "lease-busy" if error.reason == "coordination_error" else "transient"
        except Exception:  # noqa: BLE001 - a failed refresh is never a reason to stop the engine
            return "transient"
        self._adopt(account_key, fresh)
        return "ok"

    def _adopt(self, account_key: str, row: object) -> None:
        """Put a freshened row in place of the account's snapshot row, matched by identity, so the
        rest of the tick reads usage with the new credential (and never asks to refresh it again)."""
        pool, accounts, keys = self._snapshot
        if not isinstance(row, Mapping) or account_key not in keys or model.identity(row) != account_key:
            return
        accounts = list(accounts)
        accounts[keys.index(account_key)] = dict(row)
        self._snapshot = (pool, accounts, keys)

    def refresh_expired(self, fetch: Collection[str], *, scheduled: bool = False,
                        cancel: threading.Event | None = None) -> dict[str, str]:
        """Freshen each account in ``fetch`` whose saved access token expired, so the usage read
        that follows can fetch it: Claude Swap's collection refresh. Only for a live engine's tick:
        a refresh writes the pool, and every other surface watches read-only.

        Each account is first claimed in the usage store exactly as that read will claim it
        (``scheduled`` as in ``usage_entries_by_account``), so only an account the read would fetch
        is refreshed, and the claim stamps the attempt. One account at a time, so each claim covers
        its own refresh. The claim is then settled (``_REFRESH_OUTCOMES``): released for the read
        after a refresh, recorded as a failed read after a failure. No new refresh starts once
        the tick's ``REFRESH_BUDGET_S``, counted from ``load()``, has passed. Returns account key -> freshen status for each account
        attempted, in pool order.
        """
        cancel = cancel or threading.Event()
        statuses: dict[str, str] = {}
        deadline = self._refresh_deadline if self._refresh_deadline is not None else time.monotonic() + REFRESH_BUDGET_S
        for account_key in [k for k in self._keys if k in fetch]:
            if cancel.is_set() or time.monotonic() >= deadline:
                break  # The rest stay token-expired this tick and are tried on a later one.
            account = self._account(account_key)
            if account is None or request_blocker(account, self.store.clock() * 1000) != USAGE_TOKEN_EXPIRED:
                continue
            fingerprints = {account_key: credential_fingerprint(account)}
            claims = self.store.reserve([account_key], respect_plans=False, repair_overslept=scheduled,
                                        fingerprints=fingerprints)
            if not claims:
                # Backing off from a failed attempt, another collector is reading it, or the usage
                # endpoint refused this credential for good (only a new one is asked again).
                continue
            status = "transient"
            try:
                status = self.freshen(account_key)
                fresh = self._account(account_key)
                if status == "ok" and (fresh is None or request_blocker(fresh, self.store.clock() * 1000) is not None):
                    status = "transient"  # Nothing readable came back: a failed attempt.
            finally:
                self.store.record({account_key: _REFRESH_OUTCOMES[status]}, claims, fingerprints=fingerprints)
            statuses[account_key] = status
        return statuses

    # Pool writes

    def switch_to(self, account_key: str, prepare: Callable[[str | None], None] | None = None) -> SwitchResult | None:
        """Pin ``account_key`` with the ``autoswitch`` op in one transaction, re-matched by identity.

        ``prepare`` runs inside the transaction, under the pool lock and after the op validated,
        just before the save, with the identity of the account pinned before (``None`` in automatic
        mode): the engine records its ownership there, so the record always precedes the pool write.
        Returns None, writing nothing, when the pin already names the target. Raises
        model.SelectionError when the target changed or the router could no longer route it.
        """
        found: dict[str, Any] = {}

        def change(pool: dict[str, Any]) -> dict[str, Any] | None:
            keys = [model.identity(account) for account in pool["accounts"]]
            if account_key not in keys:
                raise model.SelectionError("The selected account or workspace has changed. Reopen the account list.")
            target = keys.index(account_key)
            pin = policy.pinned_index(pool)
            if pin == target:
                return None
            selected = model.selected_index(pool)
            selected = selected if selected is not None and 0 <= selected < len(keys) else None
            revised = model.mutate(pool, "autoswitch", model.ref(pool["accounts"][target]), self._now_ms())
            if prepare is not None:
                prepare(keys[pin] if pin is not None else None)

            def ref_at(index: int) -> dict:
                return account_ref(index + 1, model.clean(pool["accounts"][index].get("email") or "Saved account"))

            found.update(from_ref=ref_at(selected) if selected is not None else None, to_ref=ref_at(target),
                         from_key=keys[selected] if selected is not None else None)
            return revised

        store.transaction(change, self.pool_path)
        if not found:
            return None
        from_ref, to_ref = found["from_ref"], found["to_ref"]
        log_switch(from_ref["number"] if from_ref else None, to_ref["number"])
        return SwitchResult(**found)

    def restore_automatic(self, candidates: Collection[str]) -> Restored | None:
        """Hand an engine pin back: if the pin names one of ``candidates``, clear it and point every
        cursor at that account (``restore-auto``), in one transaction. Otherwise write nothing: the
        user changed the pin, so it is not the engine's to clear."""
        found: dict[str, Any] = {}

        def change(pool: dict[str, Any]) -> dict[str, Any] | None:
            pin = policy.pinned_index(pool)
            if pin is None:
                return None
            account = pool["accounts"][pin]
            pin_key = model.identity(account)
            if pin_key not in candidates:
                return None
            revised = model.mutate(pool, "restore-auto", model.ref(account), self._now_ms())
            found.update(key=pin_key, ref=account_ref(pin + 1, model.clean(account.get("email") or "Saved account")))
            return revised

        if store.read_pool(self.pool_path) is None:
            return None
        store.transaction(change, self.pool_path)
        return Restored(**found) if found else None


def pin_key_of(pool: Mapping[str, Any] | None) -> str | None:
    """The identity the pool's pin names, or None in automatic mode."""
    index = policy.pinned_index(pool)  # type: ignore[arg-type]
    return model.identity(pool["accounts"][index]) if pool and index is not None else None
