"""Access-token refresh shared safely with codex-multi-auth's router (Phase 2).

Refresh tokens are single-use, so a refresh takes upstream's cross-process lease and a
follower reuses the leader's published result instead of spending the token again.
"""
from __future__ import annotations

from typing import Any

AUTH_BASE = "https://auth.openai.com"


class RefreshError(Exception):
    """A refresh failed; `invalidated` means the login must be signed in again."""

    def __init__(self, message: str, *, invalidated: bool = False) -> None:
        super().__init__(message)
        self.invalidated = invalidated


def ensure_fresh(account: dict[str, Any], *, pool_path: str | None = None, skew_ms: int = 60_000,
                 auth_base: str = AUTH_BASE, now_ms: int | None = None) -> dict[str, Any]:
    """Return `account` with an access token valid for at least `skew_ms`, refreshing and
    persisting rotated credentials when needed."""
    raise NotImplementedError


def sync_native_login(*, pool_path: str | None = None, codex_home: str | None = None) -> bool:
    """Adopt a newer token pair from Codex's auth.json into its matching pool row. True if changed."""
    raise NotImplementedError
