"""Stable account record identity (codex-multi-auth storage/record-identity.js)."""
from __future__ import annotations

from hashlib import sha256
from typing import Any, Mapping

from ._js import join_part, js_trim


def derive_record_id(account: Mapping[str, Any]) -> str:
    """Derive the identity of a row that has no stored recordId yet.

    The seed hashes the refresh token, so a legacy row's derived id changes once its token
    rotates. Store the derived id before rotating a token on a row without one.
    """
    account_id = account.get("accountId")
    email = account.get("email")
    seed = "\u0000".join([
        join_part(account.get("addedAt")),
        js_trim(account_id) if isinstance(account_id, str) else "",
        js_trim(email).lower() if isinstance(email, str) else "",
        js_trim(str(account["refreshToken"])),
    ])
    return "record:" + sha256(seed.encode("utf-8")).hexdigest()


def resolve_record_id(account: Mapping[str, Any]) -> str:
    """The stored recordId when present, otherwise the derived identity."""
    stored = account.get("recordId")
    stored = js_trim(stored) if isinstance(stored, str) else ""
    return stored or derive_record_id(account)
