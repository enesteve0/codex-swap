"""The real backend: the shared pool, upstream's runtime files, live usage and sign-in."""
from __future__ import annotations

import math
import sys
import threading
import time
from typing import Any, Mapping

from . import prefs
from .backend import BackendError, Snapshot, Theme
from .model import AccountRef, Operation, Quota, SelectionError, key, mutate, place_windows, rows, selected_index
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

    def quotas(self, cancel: threading.Event) -> dict[str, Quota]:
        from .usage import fetch_quotas
        pool = _read()
        return fetch_quotas(pool["accounts"], cancel) if pool else {}

    def change(self, action: Operation, target: AccountRef | None) -> None:
        if _read() is None:
            raise BackendError("There are no saved accounts. Use Add account first.")
        try:
            store.transaction(lambda pool: mutate(pool, action, target, _now_ms()))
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
        return prefs.load_theme()

    def set_theme(self, theme: Theme) -> None:
        prefs.save_theme(theme)
