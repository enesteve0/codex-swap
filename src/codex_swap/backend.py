"""The interface the dashboard and CLI use, so UI tests can substitute a fixture backend.

Every method is synchronous; the dashboard runs them in worker threads. The real
implementation (`LocalBackend`, added alongside) reads and writes the shared pool through
`codex_swap.pool.store` and never makes a model request.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Literal, Protocol

from .model import AccountRef, Operation, Quota, Row

Theme = Literal["System", "Dark", "Light"]
THEMES: tuple[Theme, ...] = ("System", "Dark", "Light")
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

    def quotas(self, cancel: threading.Event) -> dict[str, Quota]:
        """Read-only live usage for every entry (no model request). Stops early once `cancel` is set."""

    def change(self, action: Operation, target: AccountRef | None) -> None:
        """Apply one edit inside the pool transaction, re-matching `target` first."""

    def add(self, target: AccountRef | None) -> str:
        """Run interactive browser sign-in in the terminal and return a user-facing result."""

    def theme(self) -> Theme:
        ...

    def set_theme(self, theme: Theme) -> None:
        ...


class BackendError(Exception):
    """A failure whose message is safe to show the user as is."""
