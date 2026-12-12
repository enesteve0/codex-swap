"""The router's request handling: client auth, routes, account attempts and streaming.

A port of handleRequestInner (runtime-rotation-proxy.js) reduced to Codex Swap's product
rules. Every request re-reads the shared pool, so a switch, pin or generation bump written
by the dashboard or by codex-multi-auth applies to the next request; the router keeps no
routing state of its own between requests. Blocking work (pool reads and writes, token
refresh, file reads) runs in the default executor, never on the event loop.

A router started for a ``coswap run`` session account (``session_account``, an account identity)
routes every request to that account alone, as upstream does for its ephemeral ``forcedAccountIndex``:
the account is found by identity in each fresh read, a request that cannot be served fails with the
pinned-unavailable body (pin source "forced"), and the selection is never written.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import time
from typing import Any, Callable

import aiohttp
from aiohttp import web
from yarl import URL

from ..auth import refresh
from ..auth.claims import decode_jwt
from ..model import AccountRef, index_of, key, ref
from ..pool import store
from ..pool._js import is_finite_number, js_trim
from ..pool.lock import PoolLockError, file_lock
from ..runtime_state import inference_key, persisted_inference_time
from ..usage import workspace_id
from . import policy, wire

RESPONSES_PATHS = frozenset({"/responses", "/codex/responses", "/v1/responses", "/v1/codex/responses"})
MODELS_PATHS = frozenset({"/models", "/v1/models"})
IMAGE_PATHS = frozenset({"/images/generations", "/images/edits", "/v1/images/generations", "/v1/images/edits"})
THREAD_GOAL_PATHS = frozenset({"/thread/goal/get", "/thread/goal/set", "/codex/thread/goal/get",
                               "/codex/thread/goal/set"})
SEARCH_PATHS = frozenset({"/alpha/search", "/codex/alpha/search"})
REALTIME_PATHS = frozenset({"/live", "/v1/live", "/realtime/calls", "/v1/realtime/calls", "/codex/realtime/calls"})
REDIRECTS = frozenset({301, 302, 303, 307, 308})
CONNECT_TIMEOUT_S = 60
STREAM_STALL_TIMEOUT_S = 45  # upstream's streamStallTimeoutMs: the longest silence on a read
WRITE_TIMEOUT_S = 5.0
MAX_ERROR_BODY_BYTES = 1024 * 1024
MAX_NATIVE_AUTH_BYTES = 1024 * 1024
_BEARER = re.compile(r"Bearer\s+(.+)", re.IGNORECASE)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _same(left: str | None, right: str) -> bool:
    return left is not None and hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _bearer(header: str | None) -> str | None:
    match = _BEARER.fullmatch(header or "")
    return js_trim(match[1]) or None if match else None


def route(method: str, path: str) -> tuple[str, bool] | None:
    """The upstream path for an accepted Codex request, and whether it may try another account.

    Only Responses requests move between accounts; the others go to the selected account once.
    """
    if method == "POST" and path in RESPONSES_PATHS:
        return "/codex/responses", True
    if method == "GET" and path in MODELS_PATHS:
        return "/codex/models", False
    if method == "POST" and path in IMAGE_PATHS:
        return "/codex" + path.removeprefix("/v1"), False
    if method == "POST" and path == "/transcribe":
        return "/transcribe", False
    if method in ("GET", "POST") and path in THREAD_GOAL_PATHS:
        return (path if path.startswith("/codex/") else "/codex" + path), False
    if method == "POST" and path in SEARCH_PATHS:
        return "/codex/alpha/search", False
    if method == "POST" and path in REALTIME_PATHS:
        return "/codex/realtime/calls", False
    return None


def _request_model(body: bytes) -> str | None:
    try:
        parsed = json.loads(body) if body else None
    except (ValueError, RecursionError):
        return None
    model = parsed.get("model") if isinstance(parsed, dict) else None
    return js_trim(model) or None if isinstance(model, str) else None


def _tls_context() -> ssl.SSLContext:
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover - truststore is a dependency
        return ssl.create_default_context()


def save_inference_time(directory: str, account_key: str, at: int) -> None:
    """saveInferenceRequestTime (runtime/inference-activity.js): read-max-write under the file
    lock, so a concurrent router can't replace a newer time with an older one."""
    folder = os.path.join(directory, "inference-activity")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, account_key.removeprefix("sha256:") + ".json")
    with file_lock(path):
        timestamp = max(at, persisted_inference_time(directory, account_key) or 0)
        temp = f"{path}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        try:
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
                handle.write(json.dumps(timestamp) + "\n")
            os.replace(temp, path)
        finally:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass


async def _read_error_body(upstream: aiohttp.ClientResponse) -> bytes:
    """readErrorBody: at most 1 MiB; a stalled or broken body yields what arrived."""
    body = bytearray()
    try:
        while len(body) <= MAX_ERROR_BODY_BYTES and (chunk := await upstream.content.readany()):
            body += chunk
    except (aiohttp.ClientError, TimeoutError):
        pass
    finally:
        upstream.close()
    return bytes(body[:MAX_ERROR_BODY_BYTES])


class Router:
    def __init__(self, upstream_base: str, pool_path: str, codex_home: str, client_key: str,
                 session_account: str | None = None) -> None:
        self.upstream_base = upstream_base.rstrip("/")
        self.pool_path = pool_path
        self.codex_home = codex_home
        self.client_key = client_key
        # The forced pin: an account identity (model.identity), over the stored pin, for this router only.
        self.session_account = session_account
        self.session: aiohttp.ClientSession | None = None

    async def open(self) -> None:
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=_tls_context()), trust_env=True, cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_TIMEOUT_S, sock_read=STREAM_STALL_TIMEOUT_S))

    async def close(self) -> None:
        if self.session:
            await self.session.close()

    async def handle(self, request: web.Request) -> web.StreamResponse:
        try:
            return await self._handle(request)
        except wire.BodyError as error:
            return wire.error_response(error.status, error.code, str(error))
        except web.HTTPRequestEntityTooLarge:
            return wire.error_response(413, "runtime_rotation_proxy_payload_too_large",
                                       "Runtime rotation proxy request body is too large.")
        except store.PoolUnreadable:
            return wire.error_response(429, "native_account_storage_unavailable",
                                       "Account storage could not be read. Check it in Codex Swap, then retry.")
        except Exception:  # Nothing may print: Codex owns the terminal. No byte has been sent yet.
            return wire.error_response(500, "codex_runtime_rotation_proxy_error",
                                       "Runtime rotation proxy failed before forwarding the request.")

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        # Authenticate before anything else, so an unknown caller can't probe paths.
        bearer, api_key = _bearer(request.headers.get("authorization")), request.headers.get("x-api-key")
        if not (_same(bearer, self.client_key) or _same(api_key, self.client_key)):
            if not bearer or not await self._blocking(self._known_token, bearer):
                return wire.error_response(401, "runtime_rotation_proxy_unauthorized",
                                           "Runtime rotation proxy rejected an unauthenticated local request.")
        if (request.method == "GET" and request.path in RESPONSES_PATHS
                and request.headers.get("upgrade", "").lower() == "websocket"):
            # Codex falls back to HTTP streaming on 426.
            response = wire.error_response(426, "runtime_rotation_proxy_http_required",
                                           "Use HTTP streaming for Responses API requests.")
            response.force_close()
            return response
        target = route(request.method, request.path)
        if target is None:
            return wire.error_response(404, "runtime_rotation_proxy_not_found",
                                       "Runtime rotation proxy only accepts Responses API, images, transcription, "
                                       "web search, voice calls, model discovery, and Codex thread goal requests.")
        path, rotating = target
        body = await request.read() if request.method == "POST" else b""
        body = await self._blocking(wire.decode_body, body, request.headers.get("content-encoding"))
        model = await self._blocking(_request_model, body) if rotating else None
        if rotating and model is None:
            return wire.error_response(400, "invalid_request_body", "Responses requests require a JSON object with a model.")
        return await self._dispatch(request, path, rotating, body, model)

    async def _dispatch(self, request: web.Request, path: str, rotating: bool, body: bytes,
                        model: str | None) -> web.StreamResponse:
        """Try eligible accounts until one is accepted; never after a response has started."""
        assert self.session
        # Unlike upstream, never copy Codex's own login into the pool: Codex Swap never writes
        # auth.json, so the two stay independent logins instead of sharing a single-use refresh token.
        url = URL(self.upstream_base + path + (f"?{request.rel_url.raw_query_string}"
                                               if request.rel_url.raw_query_string else ""), encoded=True)
        # Upstream keys a Responses request by its model's family, every other route by "codex".
        family = policy.model_family(model) if rotating else policy.CODEX_FAMILY
        tried: set[str] = set()
        skips: dict[str, str] = {}  # by account key: a reorder mid-request must not move a reason
        attempts, budget, failure = 0, None, None
        signed_out: str | None = None  # the account a 401 just invalidated: the request ends with it
        while True:
            now = _now_ms()
            pool = await self._blocking(store.read_pool, self.pool_path)
            pin = policy.effective_pin(pool, self.session_account)
            if signed_out is not None:
                return self._signed_out(pool, pin, signed_out, family, model, skips, now)
            if budget is None:
                # Pinned mode, a session's forced pin included, never rotates; automatic mode tries at
                # most four accounts.
                budget = min(policy.MAX_ATTEMPTS if rotating and pin is None else 1,
                             policy.eligible_count(pool, family, model, now, self.session_account))
            choice = policy.choose(pool, family, model, tried, skips, now, self.session_account)
            if choice is None or attempts >= budget:
                return self._unavailable(pool, pin, family, model, skips, now,
                                         "budget" if choice is not None else failure or "no-account")
            index, account = choice
            attempts += 1
            attempt = [key(ref(account))]  # the account's keys, for `tried` and its skip reason
            tried.update(attempt)
            try:
                fresh = await self._blocking(functools.partial(refresh.ensure_fresh, account, pool_path=self.pool_path,
                                                               codex_home=self.codex_home))
            except refresh.RefreshError as error:
                # ensure_fresh already saved what upstream saves for a failed refresh, and deliberately
                # nothing for a lease or for Codex's own login. A refresh the token endpoint refused for
                # good ends the request, as a 401 that invalidates the login does (and as upstream's
                # does): presenting the next account's token right after a revocation is how a cascade
                # starts. An interrupted refresh's lease or Codex's own login revoked nothing, so those
                # go on to the next account; a pin ends in _unavailable.
                reason = (policy.AUTH_INVALIDATION_MARKER if error.invalidated
                          else policy.CODEX_LOGIN if error.reason == "codex_login" else "auth-failure")
                skips.update(dict.fromkeys(attempt, reason))
                if error.invalidated and error.reason is None:
                    signed_out = attempt[0]
                    continue
                failure = "auth-failure"
                continue
            # A refresh can rotate a legacy row's token, which changes its derived identity.
            serving = ref(fresh)
            attempt.append(key(serving))
            tried.update(attempt)
            token, workspace = fresh.get("accessToken"), workspace_id(fresh)
            if not isinstance(token, str) or not token or workspace is None:
                now = _now_ms()
                await self._edit(serving, lambda pool, row: policy.mark_auth_cooldown(row, policy.AUTH_FAILURE_COOLDOWN_MS, now))
                skips.update(dict.fromkeys(attempt, "auth-failure"))
                failure = "auth-failure"
                continue
            try:
                upstream = await self.session.request(
                    request.method, url, headers=wire.outbound_headers(request.headers, token, workspace),
                    data=body if request.method == "POST" else None, allow_redirects=False)
            except (aiohttp.ClientError, TimeoutError, OSError):
                if not rotating:
                    return wire.error_response(502, "upstream_transport_error",
                                               "Upstream transport failed; not retried by the proxy.")
                now = _now_ms()
                await self._edit(serving, lambda pool, row: policy.mark_network_cooldown(row, now))
                skips.update(dict.fromkeys(attempt, "network-error"))
                failure = "network-error"
                continue
            if upstream.status in REDIRECTS:
                # The bearer token must never follow a redirect; not an account problem either.
                upstream.close()
                return wire.error_response(502, "upstream_redirect_rejected",
                                           "Upstream endpoint attempted a redirect; redirects are never followed.")
            if upstream.status == 401 or (rotating and upstream.status == 429):
                raw = await _read_error_body(upstream)
                text, now = raw.decode("utf-8", "replace"), _now_ms()
                if upstream.status == 429 and not policy.is_quota_429(429, text):
                    # Capacity, not this account's quota: Codex backs off on its own.
                    return web.Response(status=429, reason=upstream.reason, body=raw,
                                        headers=wire.client_headers(upstream.headers))
                if upstream.status == 429:
                    retry_ms = (policy.retry_after_header_ms(upstream.headers, now)
                                or policy.retry_after_body_ms(text, now) or policy.DEFAULT_RETRY_AFTER_MS)
                    await self._edit(serving, lambda pool, row: policy.mark_rate_limited(row, retry_ms, family, model, workspace, now))
                    skips.update(dict.fromkeys(attempt, "rate-limited"))
                    failure = "rate-limit"
                    continue
                # A 401, on any route, is this pool login's problem and never reaches Codex: Codex
                # answers a 401 by refreshing its own login and retrying. Mark the account as upstream
                # does. One that invalidates the login ends the request, as upstream's does: presenting
                # each account's token in turn right after a revocation is how a cascade of
                # invalidations starts. Answered from the next read, so a reorder cannot misname it.
                if policy.is_token_invalidation(text):
                    code = policy.error_code(text) or "token_invalidated"
                    await self._edit(serving, lambda pool, row: policy.mark_invalidated(row, code, now))
                    skips.update(dict.fromkeys(attempt, policy.AUTH_INVALIDATION_MARKER))
                    signed_out = key(serving)
                    continue
                await self._edit(serving, lambda pool, row: policy.mark_auth_cooldown(row, policy.AUTH_FAILURE_COOLDOWN_MS, now))
                skips.update(dict.fromkeys(attempt, "auth-failure"))
                failure = "auth-failure"
                continue
            if rotating and 200 <= upstream.status < 300:
                try:
                    await self._blocking(self._record_success, serving, fresh, pool, index, family)
                except BaseException:  # Codex went away before the response started
                    upstream.close()
                    raise
            return await self._forward(request, upstream, sse=rotating)

    async def _forward(self, request: web.Request, upstream: aiohttp.ClientResponse, sse: bool) -> web.StreamResponse:
        """Stream the accepted response chunk by chunk as it arrives.

        From prepare() on, the request is never sent again. An upstream failure aborts Codex's
        connection; a stream that ends without a terminal event gets upstream's error event."""
        response = web.StreamResponse(status=upstream.status, reason=upstream.reason,
                                      headers=wire.client_headers(upstream.headers))
        content_type = upstream.headers.get("content-type", "").lower()
        scanner = wire.TerminalScanner() if sse and "text/event-stream" in content_type else None
        finished = False
        try:
            await response.prepare(request)
            while True:
                try:
                    chunk = await upstream.content.readany()
                except (aiohttp.ClientError, TimeoutError):
                    break
                if not chunk:
                    finished = True
                    break
                if scanner:
                    scanner.push(chunk)
                await response.write(chunk)
            if finished:
                if scanner and not scanner.complete():
                    await response.write(wire.MISSING_TERMINAL_EVENT)
                await response.write_eof()
            elif request.transport is not None:
                request.transport.abort()
        except ConnectionError:
            pass  # Codex went away; closing the upstream response below cancels it.
        except Exception:
            if request.transport is not None:
                request.transport.abort()
        finally:
            if finished:
                upstream.release()
            else:
                upstream.close()
        return response

    def _unavailable(self, pool: store.Pool | None, pin: policy.Pin | None, family: str, model: str | None,
                     skips: dict[str, str], now: int, reason: str) -> web.Response:
        """No account may take the request: a 429, since Codex retries a 503 about 30 times, or a 400
        when the pin's login needs sign-in or is also Codex's own, which no wait cures (never a 401,
        which would send Codex to refresh its own login). Skip reasons are reported at each account's
        slot in `pool`, the latest read."""
        slots = policy.skips_by_slot(pool, skips)
        if pin is not None:
            pinned = pool["accounts"][pin.index] if pool and pin.index is not None else None
            if pinned is not None and slots.get(pin.index) == policy.AUTH_INVALIDATION_MARKER:
                return wire.json_response(400, policy.needs_sign_in(pin.index, pinned, slots, forced=pin.forced))
            if pinned is not None and slots.get(pin.index) == policy.CODEX_LOGIN:
                return wire.json_response(400, policy.codex_own_login(pin.index, pinned, slots, forced=pin.forced))
            reset_at = policy.recovery_at(pinned, family, model, now) if pinned is not None else None
            return wire.json_response(429, policy.pinned_unavailable(pin.index, slots, reset_at, now, forced=pin.forced))
        return wire.json_response(429, policy.pool_exhausted(reason, policy.min_wait_ms(pool, family, model, now), slots))

    def _signed_out(self, pool: store.Pool | None, pin: policy.Pin | None, identity: str, family: str,
                    model: str | None, skips: dict[str, str], now: int) -> web.Response:
        """The answer once a 401 invalidated the login of the account `identity` names: a 400, never a
        401 and never another account. The account is named by its slot in `pool`, read after the mark.
        In automatic mode the body adds that the next request uses another account, only when the mark
        was saved and another account is eligible. An account that has left the pool meanwhile gets
        _unavailable's answer."""
        accounts = pool["accounts"] if pool else []
        index = index_of(accounts, identity)
        if index is None:
            return self._unavailable(pool, pin, family, model, skips, now, "auth-failure")
        slots, account = policy.skips_by_slot(pool, skips), accounts[index]
        if pin is not None and pin.index == index:
            return wire.json_response(400, policy.needs_sign_in(index, account, slots, forced=pin.forced))
        moves_on = (policy.invalidated(account)
                    and policy.eligible_count(pool, family, model, now, self.session_account) > 0)
        return wire.json_response(400, policy.signed_out(index, account, slots, moves_on=moves_on))

    # Blocking helpers, run in the executor.

    async def _blocking(self, function: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, functools.partial(function, *args))

    def _known_token(self, bearer: str) -> bool:
        """A live pool token, or Codex's own unexpired login (native-client-auth.js)."""
        now = _now_ms()
        try:
            pool = store.read_pool(self.pool_path)
        except store.PoolUnreadable:
            pool = None
        for account in pool["accounts"] if pool else []:
            token, expires = account.get("accessToken"), account.get("expiresAt")
            if (account.get("enabled") is not False and not account.get("authInvalidatedAt") and isinstance(token, str)
                    and token and is_finite_number(expires) and expires > now and _same(bearer, token)):
                return True
        return self._native_token(bearer, now)

    def _native_token(self, bearer: str, now: int) -> bool:
        """isNativeClientToken: trust the exact token in auth.json, never the bearer's claims."""
        for attempt in range(3):
            try:
                with open(os.path.join(self.codex_home, "auth.json"), "rb") as handle:
                    raw = handle.read(MAX_NATIVE_AUTH_BYTES + 1)
                auth = None if len(raw) > MAX_NATIVE_AUTH_BYTES else json.loads(raw)
                break
            except FileNotFoundError:
                return False
            except (ValueError, OSError):  # mid-rewrite, or a Windows sharing error
                if attempt == 2:
                    return False
                time.sleep(0.05)
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        token = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not isinstance(token, str) or not token:
            return False
        claims = decode_jwt(token)
        expiry = claims.get("exp") if isinstance(claims, dict) else None
        if not is_finite_number(expiry) or expiry * 1000 <= now:
            return False
        digest = lambda text: hashlib.sha256(text.encode("utf-8")).digest()  # noqa: E731
        return hmac.compare_digest(digest(bearer), digest(token))

    def _edit_now(self, target: AccountRef, edit: Callable[[store.Pool, dict], object]) -> None:
        """Apply `edit(pool, row)` to the saved row matching `target` exactly, in its own
        transaction. Best effort: the request goes on if the pool is busy or unreadable."""
        def change(pool: store.Pool) -> store.Pool | None:
            rows = [row for row in pool["accounts"] if ref(row) == target]
            return pool if len(rows) == 1 and edit(pool, rows[0]) is not False else None
        try:
            store.transaction(change, self.pool_path, timeout=WRITE_TIMEOUT_S)
        except (PoolLockError, store.PoolUnreadable, OSError):
            pass

    async def _edit(self, target: AccountRef, edit: Callable[[store.Pool, dict], object]) -> None:
        await self._blocking(self._edit_now, target, edit)

    def _record_success(self, target: AccountRef, account: dict, pool: store.Pool | None, index: int,
                        family: str) -> None:
        """Move the cursor to an account that served out of turn (never under a pin, a session's forced
        pin included), and note the request for the dashboard's Last routed."""
        now = _now_ms()
        try:
            forced = self.session_account
            if pool and policy.effective_pin(pool, forced) is None and policy.cursor(pool, family) != index:
                self._edit_now(target, lambda fresh, row: policy.move_cursor(fresh, row, family, now, forced))
            save_inference_time(os.path.dirname(self.pool_path), inference_key(account), now)
        except Exception:  # Bookkeeping must never fail an accepted response.
            pass
