"""The real backend: the shared pool, upstream's runtime files, live usage and sign-in."""
from __future__ import annotations

import math
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Mapping

from . import model, settings
from .backend import BackendError, Snapshot, Theme
from .model import AccountRef, Operation, Quota, SelectionError, key, mutate, place_windows, ref, rows, selected_index
from .pool import store
from .pool.lock import PoolLockError

UNREADABLE = "Saved account storage could not be validated."
BUSY = "Could not save the account change. Try again after other Codex account operations finish."


def _now_ms() -> int:
    return int(time.time() * 1000)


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


class LocalBackend:
    def snapshot(self) -> Snapshot:
        pool = _read()
        if not pool:
            return Snapshot(accounts=[], selected=None, last_routed=None, mode="automatic")
        now = _now_ms()
        items = rows(pool["accounts"], now)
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

    def usage(self, cancel: threading.Event, *, force: bool = False,
              on_fetch: Callable[[], None] | None = None) -> dict[str, Quota]:
        from .runtime_state import read_runtime_state
        from .usage_store import UsageStore, collect_usage, merge_quota
        pool = _read()
        if not pool:
            return {}
        accounts = pool["accounts"]
        index = selected_index(pool)
        active = key(ref(accounts[index])) if index is not None and 0 <= index < len(accounts) else None
        policy = settings.load_settings()
        entries = collect_usage(UsageStore(), accounts, cancel, force=force, active_key=active,
                                threshold=policy.threshold, weekly_threshold=policy.weekly_threshold,
                                on_fetch=on_fetch)
        now = _now_ms()
        cached = {key(ref(account)): _cached_quota(entry)
                  for account, entry in zip(accounts, read_runtime_state(pool, now_ms=now).cached_quota)}
        found = {}
        for account_key, entry in entries.items():
            quota = merge_quota(entry.display_quota(now / 1000), cached.get(account_key))
            if quota is not None:
                found[account_key] = quota
        return found

    def change(self, action: Operation, target: AccountRef | None) -> None:
        self._edit(lambda pool: mutate(pool, action, target, _now_ms()))

    def swap(self, first: AccountRef, second: AccountRef) -> None:
        """Exchange two saved entries' slots, re-matching both inside the transaction."""
        self._edit(lambda pool: model.swap(pool, first, second))

    def move(self, target: AccountRef, slot: int) -> None:
        """Move one saved entry to `slot` (1-based), re-matching it inside the transaction."""
        self._edit(lambda pool: model.move(pool, target, slot))

    @staticmethod
    def _edit(edit: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """Apply a pure pool edit in one transaction, with every failure as a BackendError."""
        if _read() is None:
            raise BackendError("There are no saved accounts. Use Add account first.")
        try:
            store.transaction(edit)
        except SelectionError as error:
            raise BackendError(str(error)) from error
        except store.PoolUnreadable as error:
            raise BackendError(UNREADABLE) from error
        except (PoolLockError, OSError) as error:
            raise BackendError(BUSY) from error

    def add(self, target: AccountRef | None) -> str:
        if not sys.stdin.isatty():
            raise BackendError("Sign-in requires an interactive terminal.")
        from .auth import sign_in
        return sign_in(target)

    def theme(self) -> Theme:
        """``ui.theme`` in the dashboard's names (auto is System) until the UI adopts dark/light/auto."""
        value = settings.load_ui_settings().theme
        return next((name for name, saved in settings.LEGACY_THEMES.items() if saved == value), "System")  # type: ignore[return-value]

    def set_theme(self, theme: Theme) -> None:
        if theme not in settings.LEGACY_THEMES:
            raise ValueError(f"unknown theme {theme!r}")
        settings.set_setting("ui.theme", settings.LEGACY_THEMES[theme])
