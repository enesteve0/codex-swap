"""Access-token refresh shared safely with codex-multi-auth's router (Phase 2).

Refresh tokens are single-use, so a refresh takes upstream's cross-process lease and a
follower reuses the leader's published result instead of spending the token again.

Ports auth/auth.js refreshAccessToken, refresh-queue.js, refresh-lease.js, the refresh
branch of runtime/rotation-token-refresh.js ensureFreshAccessToken, the pool write of
AccountManager.commitRefreshedAuth, storage/pending-auth.js recordPendingAuth and
runtime/native-login-sync.js.

Where Codex Swap deviates (docs/PYTHON-PORT.md): a refused refresh is classified as the official
Codex CLI classifies it (codex-rs login/src/auth/manager.rs), not by upstream's phrases alone; a
refresh token that is also Codex's own login (``auth.json``, read only) is never refreshed here; and a
lease left behind by an interrupted refresh is reported as needing sign-in instead of "busy".
"""
from __future__ import annotations

import copy
import errno
import hashlib
import hmac
import http.client
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

from .. import sessions
from ..fsutil import read_text_with_retry
from ..pool import paths, store
from ..pool._js import JS_WHITESPACE, MAX_SAFE_INTEGER, is_finite_number, is_number, is_safe_integer, js_trim
from ..pool.lock import PoolLockError, file_lock
from ..pool.record_id import derive_record_id, resolve_record_id
from ..pool.schema import find_matching_index, identity_ref
from . import oauth
from .claims import decode_jwt, extract_account_id, extract_email, sanitize_email

AUTH_BASE = "https://auth.openai.com"

REFRESH_TIMEOUT_S = 30.0  # refresh-queue.js: each refresh is aborted after maxEntryAgeMs (30 s)
AUTH_FAILURE_COOLDOWN_MS = 30_000  # rotation-token-refresh.js DEFAULT_AUTH_FAILURE_COOLDOWN_MS
INVALIDATION_COOLDOWN_MS = 5 * 60_000  # config.js tokenInvalidationCooldownMs
INVALIDATION_ERROR_CODE = "token_invalidated"  # accounts.js markAuthInvalidated
# request/rate-limit-decision.js TOKEN_INVALIDATION_PHRASES (case-insensitive substrings).
INVALIDATION_PHRASES = ("invalidated oauth token", "authentication token has been invalidated",
                        "oauth token has been invalidated", "token has been invalidated")
# The OAuth codes of a refresh the official Codex CLI treats as permanent ("sign in again"), at any
# status (codex-rs classify_refresh_token_failure), and the standard code it also treats so on a 400.
REFRESH_TOKEN_CODES = frozenset({"refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated"})
INVALID_GRANT = "invalid_grant"
MAX_AUTH_JSON_BYTES = 1024 * 1024
LEASE_TTL_MS = 30_000
LEASE_WAIT_MS = 35_000
LEASE_POLL_MS = 150
LEASE_RESULT_TTL_MS = 20_000
PENDING_AUTH_MAX_ENTRIES = 1000
_LOCK_TIMEOUT_S = 10.0  # pool and pending-auth lock waits

TokenResult = dict[str, Any]  # upstream's TokenResult: {"type": "success", ...} or {"type": "failed", ...}

_FAILURE_REASONS = frozenset({"coordination_error", "http_error", "invalid_response", "network_error",
                              "missing_refresh", "timeout", "unknown"})
_UNLINK_RETRYABLE = {errno.EBUSY, errno.EPERM, errno.EMFILE, errno.ENFILE}
_PENDING_ENTRY_KEYS = ("prior", "recordId", "refreshToken", "accessToken", "expiresAt", "at")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_LEADING_INT = re.compile(r"[+-]?[0-9]+")
_MESSAGES = {
    "coordination_error": "Another process is refreshing this login; try again shortly.",
    "lease_orphaned": "a refresh was interrupted — sign in again",
    "codex_login": "this login is also Codex's own sign-in; Codex refreshes it, so Codex Swap won't",
    "invalid_response": "The token endpoint returned an unexpected response.",
    "missing_refresh": "The token endpoint returned no refresh token.",
    "network_error": "The token endpoint could not be reached.",
    "unknown": "The token refresh did not finish in time.",
}
_PID_MAX = 2**31 - 1  # pid_t; a larger number in a lock names no process this check can trust

_logger = logging.getLogger("codex-swap")


class RefreshError(Exception):
    """A refresh failed; `invalidated` means the login must be signed in again. `reason` says why
    when it is not the token endpoint's answer:

    - "coordination_error": another process holds the refresh lease (nothing is wrong with the login);
    - "lease_orphaned": a refresh was interrupted and its lease can never be released (invalidated:
      the refresh token is never spent again, so only a new sign-in recovers);
    - "codex_login": the refresh token is also Codex's own login, which Codex refreshes (not invalidated).
    """

    def __init__(self, message: str, *, invalidated: bool = False, reason: str | None = None) -> None:
        super().__init__(message)
        self.invalidated = invalidated
        self.reason = reason


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _now(now_ms: int | None) -> int:
    return now_ms if now_ms is not None else _wall_ms()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _failed(reason: str, *, status: int | None = None, message: str | None = None) -> TokenResult:
    result: TokenResult = {"type": "failed", "reason": reason}
    if status is not None:
        result["statusCode"] = status
    if message:
        result["message"] = message
    return result


# --- The token request (auth/auth.js refreshAccessToken) ------------------------------------

def _post_refresh(refresh_token: str, auth_base: str, timeout: float) -> tuple[int, bytes]:
    """(status, body) for any HTTP response, error bodies included.

    oauth._request drops error bodies, which the invalidation check needs. Raises OSError,
    http.client.HTTPException or ValueError when no complete response arrives in `timeout`.
    """
    url = f"{auth_base.rstrip('/')}/oauth/token"
    body = oauth.form_encode([("grant_type", "refresh_token"), ("refresh_token", refresh_token),
                        ("client_id", oauth.CLIENT_ID)])
    handlers: list[urllib.request.BaseHandler] = [urllib.request.HTTPSHandler(context=oauth.ssl_context())]
    if urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "::1", "localhost"):
        handlers.append(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, data=body.encode("ascii"), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    deadline = time.monotonic() + timeout
    try:
        response = urllib.request.build_opener(*handlers).open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        status, chunks = response.getcode(), []
        while chunk := response.read(65536):
            chunks.append(chunk)
            if time.monotonic() > deadline:
                raise TimeoutError("token refresh timed out")
    return status, b"".join(chunks)


def _valid_token_response(data: Any) -> bool:
    """OAuthTokenResponseSchema (schemas.js:338-345); unlike sign-in, refresh_token is optional."""
    if not isinstance(data, dict):
        return False
    access, expires_in = data.get("access_token"), data.get("expires_in")
    return (isinstance(access, str) and bool(access) and is_safe_integer(expires_in) and expires_in > 0
            and all(key not in data or isinstance(data[key], str)
                    for key in ("refresh_token", "id_token", "token_type", "scope")))


def parse_refresh_response(status: int, body: bytes, refresh_token: str, now_ms: int) -> TokenResult:
    """refreshAccessToken's response handling. A failure's `message` may hold the error body;
    it is only matched against the invalidation phrases, never shown."""
    if not 200 <= status < 300:
        return _failed("http_error", status=status, message=body.decode("utf-8-sig", "replace"))
    try:
        data = oauth.parse_response_json(body)
    except ValueError:
        return _failed("network_error", message="Token response is not JSON")  # response.json() threw
    if not _valid_token_response(data):
        return _failed("invalid_response", message="Response failed schema validation")
    # Only an absent refresh_token keeps the old one; an empty or blank one is a failure.
    refresh = js_trim(data["refresh_token"] if "refresh_token" in data else refresh_token)
    if not refresh:
        return _failed("missing_refresh", message="No refresh token in response or input")
    expires = float(now_ms) + float(data["expires_in"]) * 1000  # Date.now() + expires_in * 1000
    result: TokenResult = {"type": "success", "access": data["access_token"], "refresh": refresh,
                           "expires": int(expires) if expires <= MAX_SAFE_INTEGER else expires}
    if "id_token" in data:
        result["idToken"] = data["id_token"]
    result["multiAccount"] = True
    return result


def _request_refresh(refresh_token: str, auth_base: str, now_ms: int | None) -> TokenResult:
    try:
        status, body = _post_refresh(refresh_token, auth_base, REFRESH_TIMEOUT_S)
    except (OSError, http.client.HTTPException, ValueError) as error:
        if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError):
            return _failed("unknown", message=f"Refresh timeout after {int(REFRESH_TIMEOUT_S * 1000)}ms")
        return _failed("network_error", message="fetch failed")
    return parse_refresh_response(status, body, refresh_token, _now(now_ms))


def is_invalidation(message: str | None) -> bool:
    """isTokenInvalidationError: the failure explicitly says the login was revoked."""
    lower = (message or "").lower()
    return any(phrase in lower for phrase in INVALIDATION_PHRASES)


@dataclass(frozen=True)
class Failure:
    """How a failed refresh reads. `permanent`: the login must be signed in again. `code`: the OAuth
    code it carried, only when it is one this module acts on (REFRESH_TOKEN_CODES or invalid_grant),
    so no other text from a response body reaches the pool or the log."""

    permanent: bool
    code: str | None = None


def refresh_error_code(body: str | None) -> str | None:
    """A refused refresh's OAuth code as codex-rs reads it (extract_refresh_token_error_code): the
    `error` string, else `error.code`, else a top-level `code`; trimmed and lower-cased."""
    if not body or not js_trim(body):
        return None
    try:
        data = store.parse_json(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if isinstance(error, str):
        code: Any = error
    elif isinstance(error, dict) and isinstance(error.get("code"), str):
        code = error["code"]
    else:
        code = data.get("code")
    return (js_trim(code).lower() or None) if isinstance(code, str) else None


def classify_failure(result: Mapping[str, Any]) -> Failure:
    """Whether a failed refresh means the login must be signed in again, as the official Codex CLI
    decides it, and the code that says so. Only an HTTP answer can, in this order:

    - a refresh-token code (REFRESH_TOKEN_CODES) at any status;
    - any 401;
    - invalid_grant on a 400, or on a 403 (a 403 without one of these codes can be an edge proxy's
      challenge, never a verdict on the login);
    - a 429 or a 5xx is transient;
    - anything else keeps codex-multi-auth's invalidation phrases.
    """
    if result.get("reason") != "http_error":
        return Failure(False)
    status, body = result.get("statusCode"), result.get("message")
    code = refresh_error_code(body if isinstance(body, str) else None)
    known = code if code in REFRESH_TOKEN_CODES or code == INVALID_GRANT else None
    if code in REFRESH_TOKEN_CODES or status == 401 or (status in (400, 403) and code == INVALID_GRANT):
        return Failure(True, known)
    if status == 429 or (is_number(status) and 500 <= status <= 599):
        return Failure(False, known)
    return Failure(is_invalidation(body if isinstance(body, str) else None), known)


def _failure_message(result: TokenResult, invalidated: bool) -> str:
    if invalidated:
        return "This login was invalidated by OpenAI; sign in again."
    if result.get("reason") == "http_error":
        return f"The token endpoint refused the refresh (HTTP {result.get('statusCode')})."
    return _MESSAGES.get(result.get("reason", ""), "The token refresh failed.")


# --- Cross-process lease (refresh-lease.js) -------------------------------------------------

def _env_int(name: str) -> int | None:
    """Number.parseInt(value, 10): a leading integer after whitespace, else None."""
    value = os.environ.get(name)
    match = _LEADING_INT.match(value.lstrip(JS_WHITESPACE)) if value is not None else None
    return int(match[0]) if match else None


def _env_or(name: str, default: int) -> int:
    value = _env_int(name)
    return default if value is None else value


@dataclass(frozen=True)
class _LeaseSettings:
    directory: str
    ttl_ms: int
    wait_ms: int
    poll_ms: int
    result_ttl_ms: int

    @classmethod
    def from_environment(cls) -> _LeaseSettings:
        """RefreshLeaseCoordinator.fromEnvironment, always enabled: Python never refreshes unleased."""
        directory = js_trim(os.environ.get("CODEX_AUTH_REFRESH_LEASE_DIR", ""))
        return cls(directory=directory or os.path.join(paths.multi_auth_dir(), "refresh-leases"),
                   ttl_ms=max(1_000, _env_or("CODEX_AUTH_REFRESH_LEASE_TTL_MS", LEASE_TTL_MS)),
                   wait_ms=max(0, _env_or("CODEX_AUTH_REFRESH_LEASE_WAIT_MS", LEASE_WAIT_MS)),
                   poll_ms=max(50, _env_or("CODEX_AUTH_REFRESH_LEASE_POLL_MS", LEASE_POLL_MS)),
                   result_ttl_ms=max(1_000, _env_or("CODEX_AUTH_REFRESH_LEASE_RESULT_TTL_MS", LEASE_RESULT_TTL_MS)))

    def lock_path(self, token_hash: str) -> str:
        return os.path.join(self.directory, f"{token_hash}.lock")

    def result_path(self, token_hash: str) -> str:
        return os.path.join(self.directory, f"{token_hash}.result.json")


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return store.parse_json(handle.read())
    except (OSError, ValueError):
        return None


def _safe_unlink(path: str, attempts: int = 4, base_ms: int = 15) -> bool:
    for attempt in range(attempts):
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return True
        except OSError as error:
            retryable = error.errno in _UNLINK_RETRYABLE or isinstance(error, PermissionError)
            if not retryable or attempt + 1 >= attempts:
                return False
            time.sleep(base_ms * 2 ** attempt / 1000)
    return False


def _parse_token_result(value: Any) -> TokenResult | None:
    """TokenResultSchema (schemas.js:308-330) with zod's stripping of unknown keys."""
    if not isinstance(value, dict):
        return None
    if value.get("type") == "success":
        access, refresh, expires = value.get("access"), value.get("refresh"), value.get("expires")
        if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh
                and is_safe_integer(expires) and expires > 0):
            return None
        if ("idToken" in value and not isinstance(value["idToken"], str)) or (
                "multiAccount" in value and not isinstance(value["multiAccount"], bool)):
            return None
        result: TokenResult = {"type": "success", "access": access, "refresh": refresh, "expires": int(expires)}
        result.update((key, value[key]) for key in ("idToken", "multiAccount") if key in value)
        return result
    if value.get("type") == "failed":
        if (("reason" in value and value["reason"] not in _FAILURE_REASONS)
                or ("statusCode" in value and not is_finite_number(value["statusCode"]))
                or ("message" in value and not isinstance(value["message"], str))):
            return None
        return {"type": "failed", **{key: value[key] for key in ("reason", "statusCode", "message") if key in value}}
    return None


def _read_fresh_result(settings: _LeaseSettings, token_hash: str) -> TokenResult | None:
    """A published result younger than the result TTL; an expired one is removed."""
    path = settings.result_path(token_hash)
    if not os.path.exists(path):
        return None
    raw = _read_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("tokenHash"), str) or not raw["tokenHash"]:
        return None
    created, result = raw.get("createdAt"), _parse_token_result(raw.get("result"))
    if not is_finite_number(created) or result is None or raw["tokenHash"] != token_hash:
        return None
    if _wall_ms() - int(created // 1) > settings.result_ttl_ms:
        _safe_unlink(path)
        return None
    return result


def _lock_payload(raw: Any) -> dict[str, Any] | None:
    """parseLeasePayload; a missing nonce reads as "" (locks written before nonces existed)."""
    if not isinstance(raw, dict):
        return None
    token_hash = raw.get("tokenHash") if isinstance(raw.get("tokenHash"), str) else ""
    if not token_hash or not all(is_finite_number(raw.get(key)) for key in ("pid", "acquiredAt", "expiresAt")):
        return None
    return {"tokenHash": token_hash, "nonce": raw.get("nonce") if isinstance(raw.get("nonce"), str) else "",
            "pid": math.floor(raw["pid"]), "expiresAt": math.floor(raw["expiresAt"])}


def _orphaned(settings: _LeaseSettings, token_hash: str) -> bool:
    """Whether the lock is past its lease and its owner process is gone. Such a lock is never
    released: nobody holds it any more, and it is never stolen (the owner may have spent the token
    before it died). Anything uncertain reads as a lease still held: an unreadable or foreign
    payload, a pid this check cannot ask about, a check that fails, or a live process, even one
    that only reuses a dead owner's pid."""
    payload = _lock_payload(_read_json(settings.lock_path(token_hash)))
    if payload is None or payload["tokenHash"] != token_hash or _wall_ms() < payload["expiresAt"]:
        return False
    if not 0 < payload["pid"] <= _PID_MAX:
        return False
    try:
        return not sessions.pid_alive(payload["pid"])
    except (OSError, OverflowError, ValueError):
        return False


def _owns_lock(settings: _LeaseSettings, token_hash: str, nonce: str) -> bool:
    parsed = _lock_payload(_read_json(settings.lock_path(token_hash)))
    if parsed is None:
        return True  # Unreadable or gone: nothing of anyone else's to protect.
    if parsed["tokenHash"] != token_hash:
        return False
    return parsed["nonce"] in ("", nonce)


def _write_result(settings: _LeaseSettings, token_hash: str, result: TokenResult) -> None:
    path = settings.result_path(token_hash)
    temp = f"{path}.{os.getpid()}.{_wall_ms()}.tmp"
    payload = json.dumps({"tokenHash": token_hash, "createdAt": _wall_ms(), "result": result},
                         ensure_ascii=False, separators=(",", ":"))
    try:
        store.write_private(temp, payload + "\n")
        os.replace(temp, path)
    finally:
        _safe_unlink(temp)


def _release(settings: _LeaseSettings, token_hash: str, nonce: str, result: TokenResult | None) -> None:
    """Publish a success, then drop the lock if it is still ours. A failure publishes nothing;
    a success that could not be published keeps the lock, since its token may be spent."""
    published = result is None or result.get("type") != "success"
    try:
        if result is not None and result.get("type") == "success":
            _write_result(settings, token_hash, result)
            published = True
    finally:
        if published and _owns_lock(settings, token_hash, nonce):
            _safe_unlink(settings.lock_path(token_hash))


def _prune_results(settings: _LeaseSettings) -> None:
    """Best effort: remove result files far past their lifetime. Locks are never pruned."""
    max_age_ms = max(settings.ttl_ms, settings.result_ttl_ms) * 2
    try:
        entries = list(os.scandir(settings.directory))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.name.endswith(".result.json") and entry.is_file() and \
                    _wall_ms() - entry.stat().st_mtime_ns / 1e6 > max_age_ms:
                _safe_unlink(entry.path)
        except OSError:
            pass


def _acquire(refresh_token: str, settings: _LeaseSettings) -> tuple[str, Any]:
    """("owner", nonce), ("follower", result), ("blocked", None) or ("orphaned", None).

    A lock is never stolen or pruned, however old: even a dead owner may have spent the token
    before losing its response. Once the wait runs out, a lock past its lease whose owner process is
    gone is "orphaned" rather than "blocked": waiting longer would never help. Raises OSError when
    the lease directory cannot be made.
    """
    if not js_trim(refresh_token):
        return "blocked", None
    token_hash = _sha256(refresh_token)
    lock = settings.lock_path(token_hash)
    os.makedirs(settings.directory, mode=0o700, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(settings.directory, 0o700)
        except OSError:
            pass
    _prune_results(settings)
    deadline = _wall_ms() + settings.wait_ms
    while True:
        cached = _read_fresh_result(settings, token_hash)
        if cached:
            return "follower", cached
        try:
            descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if _wall_ms() >= deadline:
                return ("orphaned" if _orphaned(settings, token_hash) else "blocked"), None
            time.sleep(settings.poll_ms / 1000)
            continue
        except OSError:
            return "blocked", None
        nonce = str(uuid.uuid4())
        try:
            now = _wall_ms()
            payload = {"tokenHash": token_hash, "pid": os.getpid(), "acquiredAt": now,
                       "expiresAt": now + settings.ttl_ms, "nonce": nonce}
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
                handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
        except OSError:
            _safe_unlink(lock)  # Ours, and no OAuth request was sent: safe to remove.
            return "blocked", None
        # The previous owner may have published between the first read and our open.
        published = _read_fresh_result(settings, token_hash)
        if published:
            _release(settings, token_hash, nonce, None)
            return "follower", published
        return "owner", nonce


def _refresh_with_lease(refresh_token: str, auth_base: str, now_ms: int | None) -> TokenResult:
    """RefreshQueue.refresh's body: one OAuth request per refresh token across processes."""
    settings = _LeaseSettings.from_environment()
    try:
        role, value = _acquire(refresh_token, settings)
    except OSError:
        return _failed("coordination_error", message="Refresh lease acquisition failed.")
    if role == "follower":
        return value
    if role == "blocked":
        return _failed("coordination_error", message="Refresh blocked by lease coordination.")
    if role == "orphaned":
        # Upstream's "blocked" too; `orphaned` (never published: failures never are) tells ensure_fresh.
        return {**_failed("coordination_error", message="Refresh blocked by an interrupted refresh's lease."),
                "orphaned": True}
    token_hash, result = _sha256(refresh_token), None
    try:
        result = _request_refresh(refresh_token, auth_base, now_ms)
        try:
            _release(settings, token_hash, value, result)
        except OSError:
            pass  # The lock stays (see _release); the caller still gets the result.
        return result
    finally:
        if result is None:
            _release(settings, token_hash, value, None)


# --- In-process dedupe (refresh-queue.js) ---------------------------------------------------

class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: TokenResult = _failed("unknown", message="Refresh interrupted")


_flights: dict[str, _Flight] = {}
_rotated: dict[str, tuple[float, TokenResult]] = {}  # spent refresh token -> (monotonic s, success)
_flights_lock = threading.Lock()


def _refresh(refresh_token: str, auth_base: str, now_ms: int | None) -> TokenResult:
    """One refresh per token at a time in this process; a token this process just rotated
    resolves to its successor's result instead of being spent again."""
    with _flights_lock:
        now = time.monotonic()
        for token, (at, _) in list(_rotated.items()):
            if now - at > LEASE_RESULT_TTL_MS / 1000:
                del _rotated[token]
        if refresh_token in _rotated:
            return _rotated[refresh_token][1]
        flight = _flights.get(refresh_token)
        leader = flight is None
        if leader:
            flight = _flights[refresh_token] = _Flight()
    assert flight is not None
    if not leader:
        flight.done.wait()
        return flight.result
    try:
        flight.result = _refresh_with_lease(refresh_token, auth_base, now_ms)
    finally:
        with _flights_lock:
            del _flights[refresh_token]
            if flight.result.get("type") == "success" and flight.result["refresh"] != refresh_token:
                _rotated[refresh_token] = (time.monotonic(), flight.result)
        flight.done.set()
    return flight.result


def _reset_for_tests() -> None:
    with _flights_lock:
        _flights.clear()
        _rotated.clear()
    with _codex_logins_lock:
        _codex_logins_noted.clear()
    with _native_lock:
        _native_seen.clear()


# --- Finding the row (accounts.js findAccountIndexByIdentity) -------------------------------

def _string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _identity_candidates(source: Mapping[str, Any], result: TokenResult | None) -> list[dict[str, str | None]]:
    """buildAccountIdentityCandidates: the row as known, then filled in from the new tokens."""
    access = result["access"] if result else None
    derived = {"accountId": js_trim(extract_account_id(access) or "") or None,
               "email": sanitize_email(extract_email(access, None)) if access else None,
               "refreshToken": result["refresh"] if result else None}
    known = {"accountId": _string(source.get("accountId")), "email": sanitize_email(_string(source.get("email"))),
             "refreshToken": _string(source.get("refreshToken"))}

    def first(*values: str | None) -> str | None:
        return next((value for value in values if value is not None), None)

    candidates, seen = [], set()
    for candidate in (
            known,
            {"accountId": first(known["accountId"], derived["accountId"]), "email": first(known["email"], derived["email"]),
             "refreshToken": known["refreshToken"]},
            {"accountId": first(derived["accountId"], known["accountId"]), "email": first(derived["email"], known["email"]),
             "refreshToken": known["refreshToken"]},
            {"accountId": first(derived["accountId"], known["accountId"]), "email": first(derived["email"], known["email"]),
             "refreshToken": first(derived["refreshToken"], known["refreshToken"])}):
        key = tuple(candidate.values())
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)
    return candidates


def _find_row(accounts: list[dict[str, Any]], source: Mapping[str, Any], result: TokenResult | None) -> int | None:
    """A stored recordId first (the strongest identity), then upstream's identity candidates."""
    record_id = js_trim(source["recordId"]) if isinstance(source.get("recordId"), str) else ""
    if record_id:
        matches = [index for index, row in enumerate(accounts) if resolve_record_id(row) == record_id]
        if len(matches) == 1:
            return matches[0]
    refs = [identity_ref({key: _string(row.get(key)) for key in ("accountId", "email", "refreshToken")})
            for row in accounts]
    for candidate in _identity_candidates(source, result):
        index = find_matching_index(accounts, refs, identity_ref(candidate))
        if index is not None:
            return index
    return None


# --- ensure_fresh ---------------------------------------------------------------------------

def _usable(account: Mapping[str, Any], now: int, skew_ms: int) -> bool:
    access, expires = account.get("accessToken"), account.get("expiresAt")
    return (isinstance(access, str) and bool(js_trim(access)) and is_number(expires)
            and expires > now + max(0, skew_ms))


def _apply_rotation(row: dict[str, Any], result: TokenResult, now: int) -> None:
    """commitRefreshedAuth's row update (accounts.js:1462-1489)."""
    if not (isinstance(row.get("recordId"), str) and js_trim(row["recordId"])):
        # A legacy row's derived id hashes the refresh token: store it before rotating.
        row["recordId"] = derive_record_id(row)
    # Rotation proves auth health only; a live network/server/rate-limit backoff stays.
    keep_cooldown = (row.get("cooldownReason") is not None and row["cooldownReason"] != "auth-failure"
                     and is_number(row.get("coolingDownUntil")) and row["coolingDownUntil"] > now)
    row["refreshToken"], row["accessToken"], row["expiresAt"] = result["refresh"], result["access"], result["expires"]
    account_id = js_trim(extract_account_id(result["access"]) or "") or None
    source, current = row.get("accountIdSource"), row.get("accountId")
    if account_id and (not current or not source or source in ("token", "id_token")):
        row["accountId"], row["accountIdSource"] = account_id, "token"
    email = sanitize_email(extract_email(result["access"], None))
    if email:
        row["email"] = email
    if row.get("enabled") is not False:
        row.pop("enabled", None)
    row.pop("authInvalidatedAt", None)
    row.pop("authInvalidationErrorCode", None)
    if not keep_cooldown:
        row.pop("coolingDownUntil", None)
        row.pop("cooldownReason", None)


def _latest_row(path: str, account: Mapping[str, Any]) -> tuple[dict[str, Any] | None, int | None]:
    """The account's row as saved now, which may already hold a newer credential, and its index."""
    try:
        pool = store.read_pool(path)
    except (store.PoolUnreadable, OSError):
        return None, None
    if not pool:
        return None, None
    index = _find_row(pool["accounts"], account, None)
    return (pool["accounts"][index], index) if index is not None else (None, None)


def _journal(path: str, source: Mapping[str, Any], result: TokenResult, now: int) -> None:
    """Keep a rotated credential the pool could not take; the next load applies it."""
    try:
        record_pending_auth(path, prior_refresh_token=source["refreshToken"], record_id=resolve_record_id(source),
                            refresh_token=result["refresh"], access_token=result["access"],
                            expires_at=result["expires"], at=now)
    except (OSError, PoolLockError, ValueError, RuntimeError):
        pass  # Upstream logs this; the credential then lives only in the returned account.


def _persist_success(path: str, source: dict[str, Any], result: TokenResult, now: int, skew_ms: int) -> dict[str, Any]:
    spent = source["refreshToken"]
    found: dict[str, Any] = {}

    def change(pool: store.Pool) -> store.Pool | None:
        index = _find_row(pool["accounts"], source, result)
        if index is None:
            return None
        row = found["row"] = pool["accounts"][index]
        if row.get("refreshToken") != spent:
            return None  # Already saved by a lease peer, or replaced by a newer login.
        _apply_rotation(row, result, now)
        return pool

    try:
        store.transaction(change, path, timeout=_LOCK_TIMEOUT_S)
    except (PoolLockError, store.PoolUnreadable, OSError):
        _journal(path, source, result, now)
        found.clear()
    row = found.get("row")
    if row is None:
        fresh = copy.deepcopy(source)
        _apply_rotation(fresh, result, now)
        return fresh
    if row.get("refreshToken") == result["refresh"]:
        if row.get("enabled") is False:
            raise RefreshError("This account was disabled while its login was refreshed.")
        return copy.deepcopy(row)
    if _usable(row, now, skew_ms):
        return copy.deepcopy(row)
    raise RefreshError("This login changed while it was being refreshed; try again.")


@dataclass
class _FailureWrite:
    """What a failure's pool write found: the row's index, and the row as saved when it no longer
    holds the refused credential."""

    index: int | None = None
    changed: dict[str, Any] | None = None


def _persist_failure(path: str, source: dict[str, Any], failure: Failure, now: int) -> _FailureWrite:
    """Cool the account down (extend only); on a permanent failure also mark it invalidated, under
    codex-multi-auth's field names. Both only while the row, re-read inside the transaction, still
    holds the refused credential: a credential another holder rotated meanwhile, or a new login,
    is never marked dead for an answer about the old one (upstream's credentialChangedWhileRefreshing)."""
    cooldown_ms = INVALIDATION_COOLDOWN_MS if failure.permanent else AUTH_FAILURE_COOLDOWN_MS
    found = _FailureWrite()

    def change(pool: store.Pool) -> store.Pool | None:
        index = _find_row(pool["accounts"], source, None)
        if index is None:
            return None
        row = pool["accounts"][index]
        found.index = index
        if row.get("enabled") is False:
            return None  # Disabled meanwhile.
        if any(row.get(key) != source.get(key) for key in ("refreshToken", "accessToken", "expiresAt")):
            found.changed = copy.deepcopy(row)
            return None  # Rotated by another holder, or replaced by a new login meanwhile.
        if failure.permanent:
            row["authInvalidatedAt"], row["authInvalidationErrorCode"] = now, failure.code or INVALIDATION_ERROR_CODE
        existing = row.get("coolingDownUntil")
        if now + cooldown_ms > (existing if is_number(existing) else 0):
            row["coolingDownUntil"], row["cooldownReason"] = now + cooldown_ms, "auth-failure"
        return pool

    try:
        store.transaction(change, path, timeout=_LOCK_TIMEOUT_S)
    except (PoolLockError, store.PoolUnreadable, OSError):
        pass  # The cooldown is advisory; upstream's debounced save also gives up.
    return found


def _codex_login_hash(codex_home: str | None) -> str | None:
    """A SHA-256 of the refresh token in Codex's own login (`auth.json` in CODEX_HOME, else ~/.codex),
    read and never written; None when there is none to compare (missing, unreadable, torn, or a
    keyring login)."""
    path = os.path.join(codex_home or paths.codex_home(), "auth.json")
    try:
        if os.path.getsize(path) > MAX_AUTH_JSON_BYTES:
            return None
        auth = store.parse_json(read_text_with_retry(path).removeprefix("﻿"))
    except (OSError, ValueError, RecursionError):
        return None
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    token = tokens.get("refresh_token") if isinstance(tokens, dict) else None
    return _sha256(token) if isinstance(token, str) and token else None


def _slot(index: int | None) -> str:
    return f"account #{index + 1}" if index is not None else "an account"


_codex_logins_noted: set[str] = set()  # refresh-token hashes already logged as Codex's own, in this process
_codex_logins_lock = threading.Lock()


def _note_codex_login(token_hash: str, index: int | None) -> None:
    """Log a refused refresh of Codex's own login once per credential (per process), not per retry:
    a router asks on every request that reaches the account, and the engine on every retry."""
    with _codex_logins_lock:
        if token_hash in _codex_logins_noted:
            return
        _codex_logins_noted.add(token_hash)
    _logger.info("Not refreshing %s: its login is also Codex's own sign-in, which Codex refreshes", _slot(index))


def _log_failure(index: int | None, result: TokenResult, failure: Failure, changed: bool) -> None:
    """The failure's status and OAuth code by slot. Never the body: a code only from the allow-list."""
    detail = (f"HTTP {result.get('statusCode')}, {failure.code or 'no recognized code'}"
              if result.get("reason") == "http_error" else str(result.get("reason") or "unknown"))
    if changed:
        _logger.info("Token refresh for %s failed (%s), but a newer login was saved meanwhile; using that",
                     _slot(index), detail)
    elif failure.permanent:
        _logger.warning("Token refresh for %s was refused (%s): sign in again", _slot(index), detail)
    else:
        _logger.info("Token refresh for %s failed (%s); it is retried later", _slot(index), detail)


def ensure_fresh(account: dict[str, Any], *, pool_path: str | None = None, skew_ms: int = 60_000,
                 auth_base: str = AUTH_BASE, now_ms: int | None = None, codex_home: str | None = None) -> dict[str, Any]:
    """Return `account` with an access token valid for at least `skew_ms`, refreshing and
    persisting rotated credentials when needed.

    Raises RefreshError when no usable token can be had; failures other than the lease's and the
    refusal below also cool the account down in the pool, and a permanent one marks it invalidated
    (classify_failure). A refresh token that is also Codex's own login (`auth.json` in `codex_home`,
    else CODEX_HOME or ~/.codex) is refused before any lease or request: Codex refreshes it, and a
    refresh here would spend Codex's login. `now_ms` fixes the clock for expiry checks and the
    timestamps written (tests); the lease always runs on the wall clock, as other processes do.
    """
    now = _now(now_ms)
    if _usable(account, now, skew_ms):
        return account
    path = pool_path or paths.pool_path()
    latest, index = _latest_row(path, account)
    source = latest or copy.deepcopy(account)
    if source.get("enabled") is False:
        raise RefreshError("This account is disabled.")
    if _usable(source, now, skew_ms):
        return source  # Another process refreshed it, or a newer login was saved.
    token = source.get("refreshToken")
    if not isinstance(token, str):
        raise RefreshError("This account has no refresh token; sign in again.")
    codex_login = _codex_login_hash(codex_home)
    if codex_login is not None and hmac.compare_digest(codex_login, _sha256(token)):
        _note_codex_login(codex_login, index)
        raise RefreshError(_MESSAGES["codex_login"], reason="codex_login")
    result = _refresh(token, auth_base, now_ms)
    if result.get("type") != "success":
        if result.get("reason") == "coordination_error":
            if result.get("orphaned"):
                # Nothing is written: the lock is local, and is left as it is (never stolen).
                _logger.warning("Token refresh for %s is blocked for good: an interrupted refresh left its "
                                "lease behind; sign in again", _slot(index))
                raise RefreshError(_MESSAGES["lease_orphaned"], invalidated=True, reason="lease_orphaned")
            raise RefreshError(_MESSAGES["coordination_error"], reason="coordination_error")  # Says nothing about the login.
        failure = classify_failure(result)
        written = _persist_failure(path, source, failure, _now(now_ms))
        _log_failure(written.index if written.index is not None else index, result, failure, written.changed is not None)
        if written.changed is not None:
            # Another holder rotated the credential, or a new login replaced it: as _persist_success
            # does, the saved credential is the account's now when it is usable.
            if _usable(written.changed, _now(now_ms), skew_ms):
                return written.changed
            raise RefreshError("This login changed while it was being refreshed; try again.")
        raise RefreshError(_failure_message(result, failure.permanent), invalidated=failure.permanent)
    return _persist_success(path, source, result, _now(now_ms), skew_ms)


# --- Pending rotated credentials (storage/pending-auth.js) ----------------------------------

def _pending_entry(value: Any) -> dict[str, Any] | None:
    """entrySchema: known keys only, in schema order, recordId trimmed."""
    if not isinstance(value, dict):
        return None
    prior, record_id = value.get("prior"), value.get("recordId")
    if not (isinstance(prior, str) and _HEX64.fullmatch(prior)):
        return None
    if "recordId" in value and not (isinstance(record_id, str) and js_trim(record_id)):
        return None
    if not all(isinstance(value.get(key), str) and value[key] for key in ("refreshToken", "accessToken")):
        return None
    if not all(is_finite_number(value.get(key)) for key in ("expiresAt", "at")):
        return None
    entry = {key: value[key] for key in _PENDING_ENTRY_KEYS if key in value}
    if "recordId" in entry:
        entry["recordId"] = js_trim(record_id)
    return entry


def _read_pending(path: str) -> list[dict[str, Any]]:
    """Only a missing file is empty; a torn or invalid one raises so it is never replaced."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = store.parse_json(handle.read())
    except FileNotFoundError:
        return []
    if not isinstance(data, dict) or data.get("version") != 1 or isinstance(data.get("version"), bool) \
            or not isinstance(data.get("entries"), list):
        raise ValueError("pending rotated credentials are not readable")
    entries = [_pending_entry(entry) for entry in data["entries"]]
    if any(entry is None for entry in entries):
        raise ValueError("pending rotated credentials are not readable")
    return entries  # type: ignore[return-value]


def _write_pending(path: str, entries: list[dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    temp = f"{path}.{os.getpid()}.{_wall_ms()}.{secrets.token_hex(4)}.tmp"
    content = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        store.retry_transient(lambda: os.replace(temp, path))
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass


def record_pending_auth(pool_path: str, *, prior_refresh_token: str, refresh_token: str, access_token: str,
                        expires_at: int | float, at: int, record_id: str | None = None) -> None:
    """recordPendingAuth: journal a rotated credential beside the pool under its own lock.

    Raises ValueError when the pool was reset or the journal is unreadable (it is then left
    alone), PoolLockError when its lock stays busy, and OSError on write failures.
    """
    path = store.pending_auth_path(pool_path)
    with file_lock(path, timeout=_LOCK_TIMEOUT_S):
        if os.path.exists(store.reset_marker_path(pool_path)):
            raise ValueError("Account pool was reset; rotated credentials were not retained.")
        prior = _sha256(prior_refresh_token)
        rotated = _sha256(refresh_token)
        entries = [entry for entry in _read_pending(path) if entry["prior"] not in (prior, rotated)]
        # Rotating a token that is itself only journaled: extend that entry to the newest
        # credential too, so a recovery source still holding the middle token self-heals.
        chained = next((entry for entry in entries if entry["refreshToken"] == prior_refresh_token), None)
        if chained is not None:
            chained_record = chained.get("recordId", record_id)
            chained.update(recordId=chained_record, refreshToken=refresh_token, accessToken=access_token,
                           expiresAt=expires_at, at=at)
            if chained_record is None:
                del chained["recordId"]
        current: dict[str, Any] = {"prior": prior, "recordId": record_id, "refreshToken": refresh_token,
                                   "accessToken": access_token, "expiresAt": expires_at, "at": at}
        if record_id is None:
            del current["recordId"]
        entries.append(current)
        excess = len(entries) - PENDING_AUTH_MAX_ENTRIES
        if excess > 0:
            # Drop the oldest other entries, never the credential being recorded now.
            dropped = {id(entry) for entry in sorted((e for e in entries if e is not current),
                                                     key=lambda e: e["at"])[:excess]}
            entries = [entry for entry in entries if id(entry) not in dropped]
        _write_pending(path, entries)


# --- Native login sync (runtime/native-login-sync.js) ---------------------------------------

_native_seen: dict[tuple[str, str], tuple[Any, ...]] = {}
_native_lock = threading.Lock()


def _stat_signature(path: str) -> tuple[int, ...] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _auth_json_path(codex_home: str | None) -> str:
    if codex_home:
        return os.path.join(codex_home, "auth.json")
    override = js_trim(os.environ.get("CODEX_CLI_AUTH_PATH", ""))
    return override or os.path.join(paths.codex_home(), "auth.json")


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, ValueError):
        return None


def _claim(token: Any, name: str) -> Any:
    decoded = decode_jwt(token) if isinstance(token, str) and token else None
    return decoded.get(name) if isinstance(decoded, dict) else None


def _native_tokens(raw: str) -> dict[str, Any] | None:
    """The auth.json credential when it is unexpired and names one identity, else None."""
    try:
        auth = store.parse_json(raw)
    except ValueError:
        return None
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict):
        return None
    access, refresh, id_token = tokens.get("access_token"), tokens.get("refresh_token"), tokens.get("id_token")
    if not isinstance(access, str) or not isinstance(refresh, str) or not refresh:
        return None
    issued, expires = _claim(access, "iat"), _claim(access, "exp")
    if not is_finite_number(issued) or not is_finite_number(expires) or expires * 1000 <= _wall_ms():
        return None
    account_id = extract_account_id(access)
    email = sanitize_email(extract_email(access, None))
    id_email = sanitize_email(extract_email(None, id_token)) if isinstance(id_token, str) else None
    if (id_email and email and id_email != email) or not account_id or not email:
        return None
    return {"access": access, "refresh": refresh, "issued": issued, "expires": expires,
            "accountId": account_id, "email": email}


def _native_match(pool: Mapping[str, Any], native: Mapping[str, Any]) -> dict[str, Any] | None:
    """The one enabled row of this identity holding an older access token."""
    matches = [row for row in pool["accounts"]
               if row.get("accountId") == native["accountId"] and sanitize_email(_string(row.get("email"))) == native["email"]]
    if len(matches) != 1:
        return None
    row = matches[0]
    old_issued = _claim(row.get("accessToken"), "iat")
    if row.get("enabled") is False or row.get("accessToken") == native["access"] or not is_number(old_issued) \
            or native["issued"] <= old_issued:
        return None
    return row


def _adopt_native(path: str, auth_path: str) -> bool:
    raw = _read_text(auth_path)
    native = _native_tokens(raw) if raw is not None else None
    if native is None:
        return False
    pool = store.read_pool(path)
    if not pool or _native_match(pool, native) is None:
        return False
    adopted: list[bool] = []

    def change(current: store.Pool) -> store.Pool | None:
        if _read_text(auth_path) != raw:
            return None
        row = _native_match(current, native)
        if row is None:
            return None
        expires_at = native["expires"] * 1000
        row["accessToken"], row["refreshToken"] = native["access"], native["refresh"]
        row["expiresAt"] = int(expires_at) if float(expires_at).is_integer() else expires_at
        row.pop("authInvalidatedAt", None)
        row.pop("authInvalidationErrorCode", None)
        if row.get("cooldownReason") == "auth-failure":
            row.pop("cooldownReason", None)
            row.pop("coolingDownUntil", None)
        adopted.append(True)
        return current

    store.transaction(change, path, timeout=_LOCK_TIMEOUT_S)
    return bool(adopted)


def sync_native_login(*, pool_path: str | None = None, codex_home: str | None = None) -> bool:
    """Adopt a newer token pair from Codex's auth.json into its matching pool row. True if changed."""
    path = pool_path or paths.pool_path()
    auth_path = _auth_json_path(codex_home)
    key = (auth_path, path)
    signature = tuple(_stat_signature(p) for p in (auth_path, path, store.pending_auth_path(path)))
    with _native_lock:
        if signature[0] is None or _native_seen.get(key) == signature:
            return False  # No auth.json, or nothing changed since the last look found nothing.
    try:
        changed = _adopt_native(path, auth_path)
    except (PoolLockError, store.PoolUnreadable, OSError):
        return False  # Retried on the next call.
    if not changed:
        with _native_lock:
            _native_seen[key] = signature
    return changed
