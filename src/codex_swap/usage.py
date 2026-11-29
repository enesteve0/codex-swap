"""Read-only live usage for saved entries (ported from the TypeScript version's fetchQuotas).

One GET per entry to the workspace usage endpoint with the entry's saved access token:
never a model request. At most three requests run at once, each bounded by a timeout,
and a reading is accepted only when the response names the same user and workspace.
"""
from __future__ import annotations

import base64
import json
import math
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Mapping

from .model import Quota, key, place_windows, ref
from .pool._js import js_trim

CHATGPT_BASE = "https://chatgpt.com/backend-api"
_AUTH_CLAIM = "https://api.openai.com/auth"
_ORG = re.compile(r"^org-", re.IGNORECASE)


def _claims(token: object) -> dict[str, Any]:
    """The ChatGPT auth claim of a JWT, or {} when it can't be decoded."""
    try:
        payload = str(token).split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        claim = data.get(_AUTH_CLAIM)
        return claim if isinstance(claim, dict) else {}
    except (IndexError, ValueError, TypeError, AttributeError):
        return {}


def _token_account_id(token: object) -> str | None:
    value = _claims(token).get("chatgpt_account_id")
    return value if isinstance(value, str) and value else None


def _native_id(account: Mapping[str, Any], stored: object) -> str | None:
    """Map an org id to the workspace id Codex uses (token-utils.js nativeWorkspaceIdentity)."""
    stored_id = js_trim(stored) if isinstance(stored, str) else ""
    if not stored_id:
        return None
    if not _ORG.match(stored_id):
        return stored_id
    mirror = account.get("codexCliMirror") or {}
    selected = mirror.get("accountId") if mirror.get("forAccountId") == stored_id else stored_id
    trimmed = js_trim(selected) if isinstance(selected, str) else ""
    # resolveCodexAuthAccountId: plain ids pass through trimmed; org ids take the token's account id.
    resolved = None if not trimmed else trimmed if not _ORG.match(trimmed) else _token_account_id(account.get("accessToken"))
    native = resolved if resolved is not None else selected
    return native if isinstance(native, str) and native and not _ORG.match(js_trim(native)) else None


def workspace_id(account: Mapping[str, Any]) -> str | None:
    """The workspace a usage request is for (runtime/automatic-account-checks.js:19-26)."""
    workspaces = account.get("workspaces") or []
    if workspaces:
        index = account.get("currentWorkspaceIndex") or 0
        selected = workspaces[index] if isinstance(index, int) and 0 <= index < len(workspaces) else None
        if selected is not None and selected.get("enabled") is False:
            return None
        return _native_id(account, (selected or {}).get("id"))
    account_id = account.get("accountId")
    trimmed = js_trim(account_id) if isinstance(account_id, str) else ""
    return _native_id(account, trimmed or _token_account_id(account.get("accessToken")))


def _reading(window: object) -> dict[str, Any] | None:
    if not isinstance(window, dict):
        return None
    used = window.get("used_percent")
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used) or not 0 <= used <= 100:
        return None
    reset, seconds = window.get("reset_at"), window.get("limit_window_seconds")
    finite = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    return {"used_percent": used, "reset_at_ms": reset * 1000 if finite(reset) else None,
            "minutes": seconds / 60 if finite(seconds) and seconds > 0 else None}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise urllib.error.URLError("redirect refused")


def _opener() -> urllib.request.OpenerDirector:
    try:
        import truststore
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover - truststore is a dependency
        context = ssl.create_default_context()
    return urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))


def fetch_quotas(accounts: list[Mapping[str, Any]], cancel: threading.Event, *, base: str = CHATGPT_BASE,
                 timeout: float = 5.0, opener: urllib.request.OpenerDirector | None = None) -> dict[str, Quota]:
    """Live usage per entry, keyed by model.key(ref). Unusable credentials read as unavailable."""
    opener = opener or _opener()

    def one(account: Mapping[str, Any]) -> tuple[str, Quota]:
        now = time.time() * 1000
        unavailable = Quota(observed_at=now, unavailable=True)
        target = workspace_id(account)
        token = account.get("accessToken")
        if (cancel.is_set() or account.get("enabled") is False or account.get("authInvalidatedAt") or not target
                or not token or (account.get("expiresAt") or 0) < now + 1000):
            return key(ref(account)), unavailable
        user = _claims(token).get("chatgpt_user_id") or _claims(token).get("user_id")
        if not user:
            return key(ref(account)), unavailable
        request = urllib.request.Request(f"{base.rstrip('/')}/wham/usage", method="GET", headers={
            "authorization": f"Bearer {token}", "chatgpt-account-id": target,
            "cache-control": "no-cache", "accept": "application/json"})
        try:
            with opener.open(request, timeout=timeout) as response:
                body = json.loads(response.read())
        except (OSError, ValueError):
            return key(ref(account)), unavailable
        if not isinstance(body, dict) or body.get("account_id") != target or body.get("user_id") != user:
            return key(ref(account)), unavailable
        limits = body.get("rate_limit") if isinstance(body.get("rate_limit"), dict) else {}
        windows = place_windows([_reading(limits.get("primary_window")), _reading(limits.get("secondary_window"))])
        return key(ref(account)), Quota(observed_at=time.time() * 1000, five_hour=windows.get("five_hour"),
                                        weekly=windows.get("weekly"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(one, accounts))
