"""Read-only live usage for saved entries (ported from the TypeScript version's fetchQuotas).

One GET per entry to the workspace usage endpoint with the entry's saved access token:
never a model request. At most three requests run at once, each bounded by a timeout,
and a reading is accepted only when the response names the same user and workspace.
No request is made with a credential that is disabled, invalidated, expired or missing.

Each request ends in a `FetchOutcome`, so the usage store (`usage_store.py`) can tell a
reading from a 429, another HTTP failure or a network failure, the way Claude Swap's
oauth._classify_usage_error does (realiti4/claude-swap, MIT). `fetch_quotas` keeps the
original all-in-one shape: every failure reads as unavailable.
"""
from __future__ import annotations

import base64
import http.client
import json
import math
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Mapping

from .model import Quota, clean, key, place_windows, ref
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
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> None:
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, None)


def _opener() -> urllib.request.OpenerDirector:
    try:
        import truststore
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover - truststore is a dependency
        context = ssl.create_default_context()
    return urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))


@dataclass(frozen=True)
class FetchOutcome:
    """One entry's usage request. Exactly one shape:

    - a reading: ``quota`` set;
    - a failed request: ``error`` set ("http-429", "http-<status>", "timeout", "tls-cert", "network",
      "bad-response" or "identity-mismatch"), with the server's ``Retry-After`` when it sent one;
    - no request: ``skipped`` names why (an unusable credential, or the pass was cancelled).
    """
    quota: Quota | None = None
    error: str | None = None
    retry_after_s: float | None = None
    skipped: str | None = None


class _UnexpectedIdentity(Exception):
    pass


class _InvalidBody(Exception):
    pass


def request_blocker(account: Mapping[str, Any], now_ms: float | None = None) -> str | None:
    """Why no usage request may be made with this entry's credential, or None when one may."""
    now = time.time() * 1000 if now_ms is None else now_ms
    token = account.get("accessToken")
    if account.get("enabled") is False:
        return "disabled"
    if account.get("authInvalidatedAt"):
        return "needs-sign-in"
    if not workspace_id(account):
        return "no-workspace"
    if not token:
        return "no-token"
    if (account.get("expiresAt") or 0) < now + 1000:
        return "token-expired"
    if not (_claims(token).get("chatgpt_user_id") or _claims(token).get("user_id")):
        return "no-user"
    return None


def classify_error(error: BaseException) -> tuple[str, float | None]:
    """``(kind, retry_after_s)`` for a failed request (Claude Swap's _classify_usage_error)."""
    if isinstance(error, urllib.error.HTTPError):
        retry_after = None
        raw = error.headers.get("Retry-After") if error.headers else None
        if raw:
            try:
                retry_after = max(0.0, float(raw.strip()))
            except ValueError:  # The HTTP-date form is rare enough to ignore.
                pass
        return f"http-{error.code}", retry_after
    if isinstance(error, TimeoutError):
        return "timeout", None
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, TimeoutError):
            return "timeout", None
        if isinstance(error.reason, ssl.SSLCertVerificationError):
            return "tls-cert", None
        return "network", None
    if isinstance(error, (_InvalidBody, ValueError)):
        return "bad-response", None
    if isinstance(error, _UnexpectedIdentity):
        return "identity-mismatch", None
    if isinstance(error, (OSError, http.client.HTTPException)):
        return "network", None
    return type(error).__name__, None


def _plan_type(body: Mapping[str, Any]) -> str | None:
    plan = body.get("plan_type")
    return js_trim(clean(plan))[:40] or None if isinstance(plan, str) else None


def fetch_usage(account: Mapping[str, Any], *, base: str = CHATGPT_BASE, timeout: float = 5.0,
                opener: urllib.request.OpenerDirector | None = None) -> FetchOutcome:
    """One read-only usage request for one entry (none when its credential is unusable)."""
    blocked = request_blocker(account)
    if blocked:
        return FetchOutcome(skipped=blocked)
    target = workspace_id(account)
    token = account.get("accessToken")
    user = _claims(token).get("chatgpt_user_id") or _claims(token).get("user_id")
    request = urllib.request.Request(f"{base.rstrip('/')}/wham/usage", method="GET", headers={
        "authorization": f"Bearer {token}", "chatgpt-account-id": str(target),
        "cache-control": "no-cache", "accept": "application/json"})
    try:
        with (opener or _opener()).open(request, timeout=timeout) as response:
            body = json.loads(response.read())
        if not isinstance(body, dict):
            raise _InvalidBody()
        if body.get("account_id") != target or body.get("user_id") != user:
            raise _UnexpectedIdentity()
    except Exception as error:  # noqa: BLE001 - every failure becomes a classified outcome
        kind, retry_after = classify_error(error)
        if isinstance(error, urllib.error.HTTPError) and error.fp is not None:
            error.close()
        return FetchOutcome(error=kind, retry_after_s=retry_after)
    limits = body.get("rate_limit") if isinstance(body.get("rate_limit"), dict) else {}
    windows = place_windows([_reading(limits.get("primary_window")), _reading(limits.get("secondary_window"))])
    return FetchOutcome(quota=Quota(observed_at=time.time() * 1000, five_hour=windows.get("five_hour"),
                                    weekly=windows.get("weekly"), plan_type=_plan_type(body)))


def fetch_outcomes(accounts: list[Mapping[str, Any]], cancel: threading.Event, *, base: str = CHATGPT_BASE,
                   timeout: float = 5.0, opener: urllib.request.OpenerDirector | None = None,
                   stagger: float = 0.0) -> dict[str, FetchOutcome]:
    """Outcomes per entry, keyed by model.key(ref): at most three requests at once, the n-th
    launched no earlier than n × ``stagger`` seconds after the first. A cancelled pass makes no
    further request; the entries it skipped read as skipped ("cancelled")."""
    opener = opener or _opener()
    start = time.monotonic()

    def one(item: tuple[int, Mapping[str, Any]]) -> tuple[str, FetchOutcome]:
        index, account = item
        delay = start + index * stagger - time.monotonic()
        if (delay > 0 and cancel.wait(delay)) or cancel.is_set():
            return key(ref(account)), FetchOutcome(skipped="cancelled")
        return key(ref(account)), fetch_usage(account, base=base, timeout=timeout, opener=opener)

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(one, enumerate(accounts)))


def fetch_quotas(accounts: list[Mapping[str, Any]], cancel: threading.Event, *, base: str = CHATGPT_BASE,
                 timeout: float = 5.0, opener: urllib.request.OpenerDirector | None = None) -> dict[str, Quota]:
    """Live usage per entry, keyed by model.key(ref). Unusable credentials read as unavailable."""
    outcomes = fetch_outcomes(accounts, cancel, base=base, timeout=timeout, opener=opener)
    now = time.time() * 1000
    return {account_key: outcome.quota or Quota(observed_at=now, unavailable=True)
            for account_key, outcome in outcomes.items()}
