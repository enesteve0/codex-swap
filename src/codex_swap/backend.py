"""The interface the dashboard and CLI use, so UI tests can substitute a fixture backend.

Every method is synchronous; the dashboard runs them in worker threads. The real
implementation (`LocalBackend`, added alongside) reads and writes the shared pool through
`codex_swap.pool.store` and never makes a model request.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .model import AccountRef, Operation, Quota, Row

# Claude Swap's theme names, in the order Ctrl+T cycles them: auto follows the terminal background.
Theme = Literal["dark", "light", "auto"]
THEMES: tuple[Theme, ...] = ("dark", "light", "auto")
Mode = Literal["automatic", "pinned"]


@dataclass(frozen=True)
class Snapshot:
    """What the dashboard shows: saved entries, selection, routing and cached quota."""
    accounts: list[Row]
    selected: Row | None
    last_routed: Row | None
    mode: Mode
    reason: str = ""
    # Cached quota per entry, keyed by model.key(row.ref).
    quotas: dict[str, Quota] = field(default_factory=dict)


@dataclass(frozen=True)
class LoginRequest:
    """Asks the CLI to run browser sign-in outside the dashboard: a new account, or `target` again."""
    target: AccountRef | None = None


class Backend(Protocol):
    def snapshot(self) -> Snapshot:
        """Read the pool and cached runtime state. Raises BackendError when the pool is unreadable."""

    def usage(self, cancel: threading.Event, *, force: bool = False, on_fetch: Callable[[], None] | None = None,
              store_only: bool = False) -> dict[str, Quota]:
        """Usage for every entry from the shared usage store, merged with the cached quota.

        The store decides what is fetched (read-only GETs, never a model request): a reading
        younger than three minutes, or not yet due by its schedule, is served as stored. `force`
        (the dashboard's refresh key) also fetches a reading past three minutes before its
        schedule; backoff and 429 holds still apply. `store_only` (the Auto screen, whose engine
        is the only fetcher) reads the store and fetches nothing. `on_fetch` runs once just before
        a request goes out. Stops early once `cancel` is set.
        """

    def switch_decisions(self, items: list[Row]) -> dict[str, Quota | str | None]:
        """Per entry (by model.key), the value the usage-aware switch strategies compare: a trusted
        reading, a sentinel such as "token-expired", or None when unknown."""

    def auto_engine(self, on_event: Callable[[Any], None]) -> Any:
        """A dry-run auto-switch engine (autoswitch.AutoSwitchEngine) reporting to `on_event`."""

    def change(self, action: Operation, target: AccountRef | None) -> None:
        """Apply one edit inside the pool transaction, re-matching `target` first."""

    def sign_in(self, target: AccountRef | None) -> Any:
        """Run interactive browser sign-in in the terminal. Returns auth.login.SignInResult: a user-facing
        message and, unless the sign-in was cancelled, the entry written."""

    def theme(self) -> Theme:
        """The saved ``ui.theme`` ("auto" when none is saved; a saved "system" reads as "auto")."""

    def set_theme(self, theme: Theme) -> None:
        """Save ``ui.theme``."""


class BackendError(Exception):
    """A failure whose message is safe to show the user as is."""
