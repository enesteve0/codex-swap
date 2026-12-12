"""The router end to end, against a fake chatgpt.com backend on 127.0.0.1 (no real network).

The fake upstream decides per account, keyed by the bearer token the router presents. Token
refresh is stubbed: each test's pool holds unexpired access tokens.
"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import faulthandler
import gzip
import http.client
import json
import threading
import time
import urllib.parse
import zlib
from pathlib import Path
from typing import Any, Awaitable, Callable

import brotli
import pytest
from aiohttp import web

try:
    from compression import zstd
except ImportError:  # Python 3.12 and 3.13
    from backports import zstd  # type: ignore[no-redef]

from codex_swap import model
from codex_swap.auth import refresh
from codex_swap.pool import schema, store
from codex_swap.proxy import policy, start_proxy, wire
from codex_swap.runtime_state import read_runtime_state

A, B = "access-fixture-a", "access-fixture-b"
QUOTA_KEY_A = '["workspace","fixture-a","gpt-5.2"]'
Behavior = Callable[[web.Request], Awaitable[web.StreamResponse]]


def now_ms() -> int:
    return int(time.time() * 1000)


def event(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


CREATED = event({"type": "response.created", "response": {"id": "resp_fixture", "status": "in_progress"}})
DELTA = event({"type": "response.output_text.delta", "delta": "Hello"})
COMPLETED = event({"type": "response.completed", "response": {"id": "resp_fixture", "status": "completed"}})
JSON_REPLY = {"id": "fixture", "status": "completed", "output": []}


# The fake backend

def reply(status: int, payload: Any, headers: dict[str, str] | None = None) -> Behavior:
    async def behavior(request: web.Request) -> web.StreamResponse:
        return web.json_response(payload, status=status, headers=headers)
    return behavior


QUOTA = reply(429, {"error": {"type": "usage_limit_reached", "message": "Fixture is at quota"}}, {"retry-after": "60"})


async def answer(request: web.Request) -> web.StreamResponse:
    """A completed turn: SSE when the request asks to stream, JSON otherwise."""
    if json.loads(await request.read() or b"{}").get("stream") is not True:
        return web.json_response(JSON_REPLY)
    return await stream([CREATED, DELTA, COMPLETED])(request)


async def drop(request: web.Request) -> web.StreamResponse:
    """Close the connection before any response header."""
    assert request.transport
    request.transport.abort()
    return web.Response()


def stream(steps: list[Any], upstream: FakeUpstream | None = None) -> Behavior:
    """SSE built from steps: bytes are sent, a threading.Event is awaited, "abort" breaks the
    connection, "hang" waits (recording a cancellation on `upstream`)."""
    async def behavior(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        for step in steps:
            if isinstance(step, bytes):
                await response.write(step)
            elif isinstance(step, threading.Event):
                await asyncio.get_running_loop().run_in_executor(None, step.wait, 10)
            elif step == "abort":
                assert request.transport
                request.transport.abort()
                return response
            elif step == "hang":
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    assert upstream
                    upstream.cancelled.set()
                    raise
        await response.write_eof()
        return response
    return behavior


class FakeUpstream:
    """chatgpt.com/backend-api on 127.0.0.1, in its own thread like the router."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.behaviors: dict[str, Behavior] = {}
        self.cancelled = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.port = 0

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        runner = web.AppRunner(app, access_log=None, handler_cancellation=True, shutdown_timeout=0.5)
        self._loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", 0)
        self._loop.run_until_complete(site.start())
        self.port = runner.addresses[0][1]
        self._ready.set()
        self._loop.run_forever()
        self._loop.run_until_complete(runner.cleanup())
        self._loop.close()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.requests.append({"method": request.method, "path": request.path, "query": request.query_string,
                              "headers": dict(request.headers), "body": await request.read(), "token": token})
        return await self.behaviors.get(token, answer)(request)

    def start(self) -> None:
        self._thread.start()
        assert self._ready.wait(5)

    def stop(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/backend-api"

    @property
    def tokens(self) -> list[str]:
        """The account each Responses request reached, in order."""
        return [r["token"] for r in self.requests if r["path"] == "/backend-api/codex/responses"]


# Pool fixtures and a Codex stand-in

def account(name: str, **extra: Any) -> dict[str, Any]:
    return {"accountId": f"fixture-{name}", "recordId": f"fixture-{name}", "email": f"fixture-{name}@example.test",
            "refreshToken": f"refresh-fixture-{name}", "accessToken": f"access-fixture-{name}",
            "expiresAt": now_ms() + 3_600_000, "lastUsed": 0, "addedAt": 100, "enabled": True, **extra}


def write_pool(path: str, accounts: list[dict], **extra: Any) -> None:
    Path(path).write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0, **extra}), encoding="utf-8")


def read_pool(path: str) -> dict:
    pool = store.read_pool(path)
    assert pool
    return pool


def change(path: str, action: model.Operation, target: dict | None = None) -> None:
    """A dashboard edit, through the same transaction the dashboard uses."""
    store.transaction(lambda current: model.mutate(current, action, target and model.ref(target), now_ms()), path)


def jwt(claims: dict) -> str:
    encode = lambda part: base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{encode({'alg': 'none'})}.{encode(claims)}.signature"


class Reply:
    def __init__(self, response: http.client.HTTPResponse, body: bytes) -> None:
        self.status, self.headers, self.body = response.status, response.headers, body

    def json(self) -> Any:
        return json.loads(self.body)


def connect(handle: Any, method: str, path: str, *, body: bytes | None = None, headers: dict | None = None,
            auth: str | None = "key", timeout: float = 10) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    parts = urllib.parse.urlsplit(handle.base_url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    sent = {"content-type": "application/json"}
    if auth is not None:
        sent["authorization"] = f"Bearer {handle.client_key if auth == 'key' else auth}"
    connection.request(method, path, body=body, headers={**sent, **(headers or {})})
    return connection, connection.getresponse()


def call(handle: Any, path: str = "/responses", *, method: str = "POST", payload: Any = None, **options: Any) -> Reply:
    if payload is not None:
        options["body"] = json.dumps(payload).encode()
    connection, response = connect(handle, method, path, **options)
    try:
        return Reply(response, response.read())
    finally:
        connection.close()


def turn(handle: Any, text: str, *, stream_reply: bool = False) -> Reply:
    return call(handle, payload={"model": "gpt-6.2-sol", "input": text, "stream": stream_reply, "session_id": "same-thread"})


@pytest.fixture(autouse=True)
def bounded():
    """A hung test dumps every thread's stack and ends the run instead of stalling it."""
    faulthandler.dump_traceback_later(60, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture
def upstream():
    fake = FakeUpstream()
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def refreshes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {"fresh": [], "sync": 0, "fail": {}, "codex_home": []}

    def ensure_fresh(saved: dict, *, pool_path: str | None = None, codex_home: str | None = None, **_: Any) -> dict:
        calls["fresh"].append(saved["accessToken"])
        calls["codex_home"].append(codex_home)
        if saved["accessToken"] in calls["fail"]:
            raise calls["fail"][saved["accessToken"]]
        return saved

    def sync_native_login(*, pool_path: str | None = None, codex_home: str | None = None) -> bool:
        calls["sync"] += 1
        return False

    monkeypatch.setattr(refresh, "ensure_fresh", ensure_fresh)
    monkeypatch.setattr(refresh, "sync_native_login", sync_native_login)
    return calls


@pytest.fixture
def pool_path(temp_home: Path) -> str:
    return str(temp_home / ".codex" / "multi-auth" / "openai-codex-accounts.json")


@pytest.fixture
def proxy(upstream: FakeUpstream, refreshes: dict, pool_path: str, temp_home: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    handle = start_proxy(upstream_base=upstream.base_url, pool_path=pool_path, codex_home=str(temp_home / ".codex"))
    yield handle
    handle.stop()


@pytest.fixture
def two(pool_path: str) -> list[dict]:
    accounts = [account("a"), account("b")]
    write_pool(pool_path, accounts)
    return accounts


# Routing between accounts (port of the TypeScript routing test)

def test_a_switch_applies_between_turns_and_a_quota_rejection_falls_back(proxy, upstream, pool_path, two, refreshes):
    first = turn(proxy, "first")
    assert (first.status, first.json()) == (200, JSON_REPLY)  # a JSON reply gets nothing appended
    change(pool_path, "switch", two[1])
    assert turn(proxy, "same thread, switched").status == 200
    assert upstream.tokens == [A, B]

    change(pool_path, "switch", two[0])
    change(pool_path, "auto")
    upstream.behaviors[A] = QUOTA
    generation = read_pool(pool_path)["affinityGeneration"]
    before = now_ms()
    assert turn(proxy, "same thread, quota failure").status == 200
    assert upstream.tokens[2:] == [A, B]

    saved = read_pool(pool_path)
    deadline = saved["accounts"][0]["rateLimitResetTimes"][QUOTA_KEY_A]
    assert before + 60_000 <= deadline <= now_ms() + 60_000
    # The account that served out of turn becomes the cursor of the request's family (gpt-5.2,
    # like upstream); activeIndex follows the codex family, and the generation is left alone.
    families = saved["activeIndexByFamily"]
    assert (families["gpt-5.2"], families["codex"], saved["activeIndex"]) == (1, 0, 0)
    assert saved["accounts"][1]["lastSwitchReason"] == "rotation"
    assert saved["affinityGeneration"] == generation
    assert refreshes["sync"] == 0, "the router never copies Codex's own login into the pool"


def test_the_next_request_skips_a_rate_limited_account_without_asking_upstream(proxy, upstream, two):
    upstream.behaviors[A] = QUOTA
    assert turn(proxy, "one").status == 200
    assert turn(proxy, "two").status == 200
    assert upstream.tokens == [A, B, B]


def test_a_generation_bump_between_requests_changes_the_account(proxy, upstream, pool_path, two):
    assert turn(proxy, "before").status == 200

    def external_switch(pool: dict) -> dict:  # what codex-multi-auth's own `switch 2` writes
        pool.update(pinnedAccountIndex=1, affinityGeneration=pool.get("affinityGeneration", 0) + 1)
        return pool

    store.transaction(external_switch, pool_path)
    assert turn(proxy, "after").status == 200
    assert upstream.tokens == [A, B]
    assert read_pool(pool_path)["affinityGeneration"] == 1


def test_each_route_starts_at_its_familys_cursor(proxy, upstream, pool_path):
    write_pool(pool_path, [account("a"), account("b")], activeIndexByFamily={"codex": 0, "gpt-5.2": 1})
    assert turn(proxy, "turn").status == 200  # Responses: the gpt-5.2 cursor
    assert call(proxy, "/models", method="GET").status == 200  # other routes: the codex cursor
    assert [r["token"] for r in upstream.requests] == [B, A]


def test_the_cursor_is_not_rewritten_when_the_cursor_account_serves(proxy, pool_path, two):
    text = Path(pool_path).read_text(encoding="utf-8")
    assert turn(proxy, "turn").status == 200
    assert Path(pool_path).read_text(encoding="utf-8") == text


# Pinned mode and exhaustion: always a 429, never a 503

def test_a_pin_never_rotates_and_reports_the_pinned_account(proxy, upstream, pool_path, two):
    change(pool_path, "switch", two[0])
    upstream.behaviors[A] = QUOTA
    rejected = turn(proxy, "pinned")
    error = rejected.json()["error"]
    assert rejected.status == 429
    assert (error["code"], error["reason"], error["pinnedAccountIndex"]) == ("codex_pinned_account_unavailable", "rate-limited", 0)
    assert "Pinned account 1 is currently unavailable (rate-limited)" in error["message"]
    assert error["retry_after_ms"] > 50_000
    assert upstream.tokens == [A]
    assert QUOTA_KEY_A in read_pool(pool_path)["accounts"][0]["rateLimitResetTimes"]

    again = turn(proxy, "still pinned")
    assert (again.status, again.json()["error"]["code"]) == (429, "codex_pinned_account_unavailable")
    assert upstream.tokens == [A]


def test_a_pinned_account_that_cannot_serve_is_reported_without_an_upstream_request(proxy, upstream, pool_path):
    write_pool(pool_path, [account("a", enabled=False), account("b")], pinnedAccountIndex=0)
    rejected = turn(proxy, "pinned")
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["reason"], error["reset_at"]) == (
        429, "codex_pinned_account_unavailable", "disabled", None)
    assert upstream.requests == []


def test_an_exhausted_pool_answers_429_with_the_skip_reasons(proxy, upstream, pool_path):
    later = now_ms() + 120_000
    write_pool(pool_path, [account("a", rateLimitResetTimes={QUOTA_KEY_A: later}),
                           account("b", coolingDownUntil=later, cooldownReason="auth-failure")])
    rejected = turn(proxy, "nobody")
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["reason"]) == (429, "codex_runtime_rotation_pool_exhausted", "no-account")
    assert error["account_skip_reasons"] == {"0": "rate-limited", "1": "cooling-down:auth-failure"}
    assert 100_000 < error["retry_after_ms"] <= 120_000
    assert upstream.requests == []


def test_without_a_pool_the_request_is_refused_with_429(proxy, upstream):
    rejected = turn(proxy, "empty")
    assert (rejected.status, rejected.json()["error"]["code"]) == (429, "codex_runtime_rotation_pool_exhausted")
    assert upstream.requests == []


def test_at_most_four_accounts_are_tried(proxy, upstream, pool_path):
    names = "abcde"
    write_pool(pool_path, [account(name) for name in names])
    for name in names:
        upstream.behaviors[f"access-fixture-{name}"] = QUOTA
    rejected = turn(proxy, "everyone is out")
    assert (rejected.status, rejected.json()["error"]["reason"]) == (429, "budget")
    assert upstream.tokens == [f"access-fixture-{name}" for name in "abcd"]


# Failures before the response: what moves and what passes through

@pytest.mark.parametrize("status, payload", [
    (429, {"error": {"code": "rate_limit_exceeded", "message": "Model is at capacity. Please slow down."}}),
    (503, {"error": {"message": "Service temporarily unavailable"}}),
    (400, {"error": {"message": "Unsupported parameter"}}),
])
def test_capacity_429s_server_errors_and_client_errors_pass_through_unmarked(proxy, upstream, pool_path, two, status, payload):
    upstream.behaviors[A] = reply(status, payload, {"retry-after": "7"})
    saved = Path(pool_path).read_text(encoding="utf-8")
    passed = turn(proxy, "turn")
    assert (passed.status, passed.json(), passed.headers["retry-after"]) == (status, payload, "7")
    assert upstream.tokens == [A]
    assert Path(pool_path).read_text(encoding="utf-8") == saved


INVALIDATED_401 = reply(401, {"error": {"message": "Your authentication token has been invalidated.",
                                        "code": "token_invalidated"}})


def without_cooldown(path: str, slot: int) -> None:
    """As if the invalidation's five-minute cooldown had run out: only `authInvalidatedAt` remains."""
    def change(pool: dict) -> dict:
        for name in ("coolingDownUntil", "cooldownReason"):
            pool["accounts"][slot].pop(name, None)
        return pool
    store.transaction(change, path)


def test_an_invalidated_token_ends_the_request_and_the_next_request_skips_the_login(proxy, upstream, pool_path, two):
    """In automatic mode too, a 401 that invalidates the login ends the request, as upstream's does:
    another account's token right after a revocation is how a cascade of invalidations starts. Never
    upstream's 401 either (Codex would refresh its own login): a 400 Codex shows. The account is marked
    as upstream marks it, and the next request skips it through that mark, the cooldown aside."""
    upstream.behaviors[A] = INVALIDATED_401
    before = now_ms()
    rejected = turn(proxy, "turn")
    assert (rejected.status, rejected.json()) == (400, {"error": {
        "message": "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1. Your next request uses "
                   "another account.",
        "code": "codex_account_needs_sign_in", "accountIndex": 0, "reason": policy.AUTH_INVALIDATION_MARKER,
        "account_skip_reasons": {"0": policy.AUTH_INVALIDATION_MARKER}}})
    assert rejected.headers["content-type"].startswith("application/json")
    assert upstream.tokens == [A], "no other account's token in the same request"
    saved = read_pool(pool_path)["accounts"][0]
    assert saved["authInvalidationErrorCode"] == "token_invalidated"
    assert before <= saved["authInvalidatedAt"] <= now_ms()
    assert (saved["cooldownReason"], saved["coolingDownUntil"] - saved["authInvalidatedAt"]) == ("auth-failure", 300_000)
    assert model.health(saved, now_ms()) == "Needs sign-in"
    without_cooldown(pool_path, 0)
    assert turn(proxy, "next").status == 200 and upstream.tokens == [A, B], "the authInvalidatedAt gate skips it"
    assert read_pool(pool_path)["activeIndexByFamily"]["gpt-5.2"] == 1, "b served out of turn: the cursor follows"


def test_an_invalidated_login_whose_mark_was_not_saved_promises_nothing(proxy, upstream, pool_path, two, monkeypatch):
    """A busy pool can keep the mark from landing (the router's edits are best effort): the next request
    may meet the same login again, so the answer does not promise another account."""
    from codex_swap.proxy import server
    monkeypatch.setattr(server.Router, "_edit_now", lambda self, target, edit: None)
    upstream.behaviors[A] = INVALIDATED_401
    rejected = turn(proxy, "turn")
    assert (rejected.status, rejected.json()["error"]["message"]) == (
        400, "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1")
    assert upstream.tokens == [A] and "authInvalidatedAt" not in read_pool(pool_path)["accounts"][0]


def test_a_login_invalidated_mid_request_that_left_the_pool_still_ends_the_request(proxy, upstream, pool_path):
    """Removed while its attempt was in flight: there is no slot to name, and still no other account's
    token in that request. The pool's 429 answers it."""
    rows = three(pool_path)
    arrived, release = hold(upstream, A, INVALIDATED_401)
    rejected = during(lambda: turn(proxy, "turn"), arrived, release,
                      lambda: store.transaction(lambda pool: model.mutate(pool, "remove", model.ref(rows[0]), now_ms()),
                                                pool_path))
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["reason"]) == (429, "codex_runtime_rotation_pool_exhausted", "auth-failure")
    assert upstream.tokens == [A] and names(read_pool(pool_path)) == "bc"


def test_an_invalidated_login_with_no_other_account_promises_none(proxy, upstream, pool_path):
    write_pool(pool_path, [account("a"), account("b", enabled=False)])
    upstream.behaviors[A] = INVALIDATED_401
    rejected = turn(proxy, "turn")
    assert (rejected.status, rejected.json()["error"]["message"]) == (
        400, "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1")
    assert upstream.tokens == [A]


def test_an_invalidated_login_is_named_by_its_slot_after_a_reorder_during_the_attempt(proxy, upstream, pool_path):
    rows = three(pool_path)
    arrived, release = hold(upstream, A, INVALIDATED_401)
    rejected = during(lambda: turn(proxy, "turn"), arrived, release,
                      lambda: store.transaction(lambda pool: model.swap(pool, model.ref(rows[0]), model.ref(rows[2])), pool_path))
    error = rejected.json()["error"]
    assert (rejected.status, error["accountIndex"], error["account_skip_reasons"]) == (
        400, 2, {"2": policy.AUTH_INVALIDATION_MARKER})
    assert error["message"] == ("Account 3 (fixture-a@example.test) needs sign-in — run coswap add 3. Your next request "
                                "uses another account.")
    saved = read_pool(pool_path)
    assert (names(saved), bool(saved["accounts"][2].get("authInvalidatedAt"))) == ("cba", True)
    assert upstream.tokens == [A]


def test_a_pinned_login_that_needs_sign_in_gets_a_400_naming_the_remedy(proxy, upstream, pool_path, two):
    """Codex shows a 400's message and does not retry it. The same answer while the mark lasts, with
    no request upstream."""
    change(pool_path, "switch", two[0])
    upstream.behaviors[A] = INVALIDATED_401
    rejected = turn(proxy, "pinned")
    error = rejected.json()["error"]
    assert rejected.status == 400
    assert error == {"message": "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1",
                     "code": "codex_pinned_account_unavailable", "pinnedAccountIndex": 0,
                     "reason": policy.AUTH_INVALIDATION_MARKER, "pin_source": "manual", "reset_at": None,
                     "retry_after_ms": None, "account_skip_reasons": {"0": policy.AUTH_INVALIDATION_MARKER}}
    assert rejected.headers["content-type"].startswith("application/json")
    assert upstream.tokens == [A], "a pin never falls back"
    assert read_pool(pool_path)["accounts"][0]["authInvalidationErrorCode"] == "token_invalidated"
    again = turn(proxy, "still pinned")
    assert (again.status, again.json()) == (400, rejected.json())
    assert upstream.tokens == [A]


def test_a_plain_401_cools_the_account_down_and_moves_on(proxy, upstream, pool_path, two):
    upstream.behaviors[A] = reply(401, {"error": {"message": "Unauthorized"}})
    before = now_ms()
    assert turn(proxy, "turn").status == 200
    assert upstream.tokens == [A, B]
    saved = read_pool(pool_path)["accounts"][0]
    assert saved["cooldownReason"] == "auth-failure"
    assert before + 30_000 <= saved["coolingDownUntil"] <= now_ms() + 30_000
    assert "authInvalidatedAt" not in saved


def test_a_transport_error_before_headers_cools_down_and_moves_on(proxy, upstream, pool_path, two):
    upstream.behaviors[A] = drop
    before = now_ms()
    assert turn(proxy, "turn").status == 200
    assert upstream.tokens == [A, B]
    saved = read_pool(pool_path)["accounts"][0]
    assert saved["cooldownReason"] == "network-error"
    assert before + 6_000 <= saved["coolingDownUntil"] <= now_ms() + 6_000


# Every kind of route Codex Swap routes (route()), as Codex sends it, and whether it may move to
# another account.
ROUTES = {
    "responses": (lambda handle: turn(handle, "turn"), True),
    "models": (lambda handle: call(handle, "/models?client_version=0.172.0", method="GET"), False),
    "images": (lambda handle: call(handle, "/v1/images/generations", payload={"prompt": "a fixture"}), False),
    "transcribe": (lambda handle: call(handle, "/transcribe", payload={"audio": "fixture"}), False),
    "thread goal": (lambda handle: call(handle, "/thread/goal/get?thread_id=t1", method="GET"), False),
    "search": (lambda handle: call(handle, "/alpha/search", payload={"q": "fixture"}), False),
    "realtime": (lambda handle: call(handle, "/v1/realtime/calls", payload={"sdp": "fixture"}), False),
}
PLAIN_401_REPLY = reply(401, {"error": {"message": "Unauthorized"}})


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("kind", ["invalidated", "plain"])
@pytest.mark.parametrize("mode", ["automatic", "pinned", "everyone fails"])
def test_no_pool_login_problem_ever_reaches_codex_as_a_401(proxy, upstream, pool_path, two, route, kind, mode):
    """Codex answers a 401 by refreshing its own login (auth.json) and retrying, about six times a
    turn, which spends the user's sign-in over a pool account's problem. So an upstream 401 is the
    account's, marked as upstream marks it. One that invalidates the login ends the request with a 400,
    pinned or not, as upstream ends it (with a 401). Any other moves a Responses request in automatic
    mode on to the next account, else ends in the pin's or the pool's 429. The only 401 the router
    sends is its own, to a caller that is not Codex."""
    send, rotating = ROUTES[route]
    rejection = INVALIDATED_401 if kind == "invalidated" else PLAIN_401_REPLY
    upstream.behaviors[A] = rejection
    if mode == "pinned":
        change(pool_path, "switch", two[0])
    if mode == "everyone fails":
        upstream.behaviors[B] = rejection
    answer_ = send(proxy)
    assert answer_.status != 401
    if kind == "invalidated":
        assert (answer_.status, answer_.json()["error"]["code"]) == (
            400, "codex_pinned_account_unavailable" if mode == "pinned" else "codex_account_needs_sign_in")
        assert [r["token"] for r in upstream.requests] == [A], "never another account's token after a revocation"
    elif mode == "pinned":
        assert (answer_.status, answer_.json()["error"]["code"]) == (429, "codex_pinned_account_unavailable")
        assert [r["token"] for r in upstream.requests] == [A]
    elif mode == "automatic" and rotating:
        assert answer_.status == 200 and [r["token"] for r in upstream.requests] == [A, B]
    else:  # a route that goes to its account once, or a pool where every account failed
        assert (answer_.status, answer_.json()["error"]["code"]) == (429, "codex_runtime_rotation_pool_exhausted")
        assert [r["token"] for r in upstream.requests] == ([A, B] if rotating else [A])
    saved = read_pool(pool_path)["accounts"][0]
    assert (saved.get("authInvalidationErrorCode"), saved["cooldownReason"]) == (
        "token_invalidated" if kind == "invalidated" else None, "auth-failure")


def test_the_router_refreshes_with_its_own_codex_home(proxy, two, refreshes, temp_home):
    """The Codex home the router was started with, resolved once, is the one whose auth.json the refresh
    compares against, so a login that is also Codex's own is never refreshed by the router."""
    assert turn(proxy, "turn").status == 200
    assert call(proxy, "/models", method="GET").status == 200
    assert refreshes["codex_home"] == [str(temp_home / ".codex")] * 2


def test_a_capacity_429_costs_the_account_nothing_and_the_next_request_stays_on_it(proxy, upstream, pool_path, two):
    """Capacity is OpenAI's, not the account's: passed through for Codex's own backoff, with no rate-limit
    marker, cooldown or cursor move, so the next request goes to the same account."""
    capacity = reply(429, {"error": {"type": "server_error", "code": "server_is_overloaded",
                                     "message": "Our servers are currently overloaded. Please try again later."}},
                     {"retry-after": "3"})
    upstream.behaviors[A] = capacity
    saved = Path(pool_path).read_text(encoding="utf-8")
    passed = turn(proxy, "busy")
    assert (passed.status, passed.json()["error"]["code"], passed.headers["retry-after"]) == (
        429, "server_is_overloaded", "3")
    assert upstream.tokens == [A], "no switch"
    assert Path(pool_path).read_text(encoding="utf-8") == saved, "no penalty"
    del upstream.behaviors[A]
    assert turn(proxy, "again").status == 200 and upstream.tokens == [A, A]


OVERLOADED = event({"type": "response.failed", "response": {"id": "resp_fixture", "status": "failed", "error": {
    "code": "server_is_overloaded", "message": "Our servers are currently overloaded. Please try again later."}}})


def test_an_in_stream_overload_costs_the_account_nothing_and_the_next_request_stays_on_it(proxy, upstream, pool_path,
                                                                                          two):
    """An overload reported inside a started stream reaches Codex as sent (its own terminal event, so
    nothing is appended), and is no verdict on the account: no marker, no cooldown, no switch."""
    upstream.behaviors[A] = stream([CREATED, OVERLOADED])
    saved = Path(pool_path).read_text(encoding="utf-8")
    failed = turn(proxy, "turn", stream_reply=True)
    assert (failed.status, failed.body) == (200, CREATED + OVERLOADED)
    assert upstream.tokens == [A]
    assert Path(pool_path).read_text(encoding="utf-8") == saved
    del upstream.behaviors[A]
    assert turn(proxy, "again").status == 200 and upstream.tokens == [A, A]


@pytest.mark.parametrize("error", [
    refresh.RefreshError("refresh failed"),
    refresh.RefreshError("a refresh was interrupted — sign in again", invalidated=True, reason="lease_orphaned"),
    refresh.RefreshError("this login is also Codex's own sign-in", reason="codex_login"),
], ids=["failed", "orphaned-lease", "codex-login"])
def test_a_failed_refresh_moves_on_and_leaves_the_pool_to_ensure_fresh(proxy, upstream, pool_path, two, refreshes,
                                                                      error):
    # ensure_fresh saves its own failure markers, and none for a lease or Codex's own login. None of these
    # was a revocation by the token endpoint, so the request goes on to the next account.
    refreshes["fail"][A] = error
    saved = Path(pool_path).read_text(encoding="utf-8")
    assert turn(proxy, "turn").status == 200
    assert upstream.tokens == [B]
    assert read_pool(pool_path)["accounts"][0] == json.loads(saved)["accounts"][0]


def test_a_refresh_refused_for_good_ends_an_automatic_request_without_another_account(proxy, upstream, pool_path,
                                                                                     two, refreshes):
    """A refresh the token endpoint refused for good ends the request like a revoking 401: no other
    account's token is presented right after a revocation (upstream stops there too). The fake
    ensure_fresh saves no mark, so the 400 does not promise that the next request moves on."""
    refreshes["fail"][A] = refresh.RefreshError("refused for good", invalidated=True)
    saved = Path(pool_path).read_text(encoding="utf-8")
    rejected = turn(proxy, "turn")
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["reason"]) == (
        400, "codex_account_needs_sign_in", policy.AUTH_INVALIDATION_MARKER)
    assert error["message"] == "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1"
    assert upstream.requests == []
    assert Path(pool_path).read_text(encoding="utf-8") == saved


PINNED_REFRESH_FAILURES = {
    "refused": (refresh.RefreshError("refused for good", invalidated=True), 400, policy.AUTH_INVALIDATION_MARKER,
                "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1"),
    "orphaned-lease": (refresh.RefreshError("interrupted", invalidated=True, reason="lease_orphaned"), 400,
                       policy.AUTH_INVALIDATION_MARKER, "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1"),
    "codex-login": (refresh.RefreshError("Codex's own", reason="codex_login"), 400, policy.CODEX_LOGIN,
                    "Account 1 (fixture-a@example.test) is also Codex's own sign-in, which Codex refreshes itself; sign it "
                    "in again with coswap add 1 to give the pool its own login."),
    "failed": (refresh.RefreshError("refresh failed"), 429, "auth-failure", None),
}


@pytest.mark.parametrize("case", PINNED_REFRESH_FAILURES)
def test_a_failed_refresh_of_the_pinned_account_is_reported_not_rotated(proxy, upstream, pool_path, two, refreshes,
                                                                        case):
    """A refresh token that needs sign-in (refused for good, or locked by an interrupted refresh's lease)
    gets the pin's sign-in 400, one that is also Codex's own login its own 400; any other failure the pin's 429."""
    error, status, reason, message = PINNED_REFRESH_FAILURES[case]
    change(pool_path, "switch", two[0])
    refreshes["fail"][A] = error
    saved = Path(pool_path).read_text(encoding="utf-8")
    rejected = turn(proxy, "turn")
    assert (rejected.status, rejected.json()["error"]["code"], rejected.json()["error"]["reason"]) == (
        status, "codex_pinned_account_unavailable", reason)
    if message is not None:
        assert rejected.json()["error"]["message"] == message
    assert upstream.requests == [] and Path(pool_path).read_text(encoding="utf-8") == saved


def test_codexs_own_login_on_every_account_is_the_pools_429_with_its_reason(proxy, upstream, pool_path, two, refreshes):
    """Automatic mode never answers the pin's 400: with no other account left, the pool's 429 names why."""
    for token in (A, B):
        refreshes["fail"][token] = refresh.RefreshError("Codex's own", reason="codex_login")
    rejected = turn(proxy, "turn")
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["account_skip_reasons"]) == (
        429, "codex_runtime_rotation_pool_exhausted", {"0": policy.CODEX_LOGIN, "1": policy.CODEX_LOGIN})
    assert upstream.requests == []


def test_a_redirect_is_refused_without_following_it_or_blaming_the_account(proxy, upstream, pool_path, two):
    upstream.behaviors[A] = reply(302, {}, {"location": "https://elsewhere.example/steal"})
    saved = Path(pool_path).read_text(encoding="utf-8")
    refused = turn(proxy, "turn")
    assert (refused.status, refused.json()["error"]["code"]) == (502, "upstream_redirect_rejected")
    assert "location" not in refused.headers
    assert upstream.tokens == [A]
    assert Path(pool_path).read_text(encoding="utf-8") == saved


# Streaming: incremental, never replayed once started

def test_sse_chunks_reach_codex_as_they_arrive(proxy, upstream, two):
    release = threading.Event()
    upstream.behaviors[A] = stream([CREATED, release, DELTA, COMPLETED])
    payload = {"model": "gpt-6.2-sol", "input": "hi", "stream": True}
    connection, response = connect(proxy, "POST", "/responses", body=json.dumps(payload).encode(), timeout=5)
    try:
        assert response.status == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        # Upstream holds the rest until this test has the first event: buffering would time out.
        assert response.readline() + response.readline() == CREATED
        release.set()
        assert response.read() == DELTA + COMPLETED
    finally:
        release.set()
        connection.close()


def test_a_stream_that_breaks_after_headers_is_never_replayed(proxy, upstream, two, capfd):
    release = threading.Event()
    upstream.behaviors[A] = stream([CREATED, release, "abort"])
    payload = {"model": "gpt-6.2-sol", "input": "hi", "stream": True}
    connection, response = connect(proxy, "POST", "/responses", body=json.dumps(payload).encode())
    try:
        assert response.status == 200
        assert response.readline() + response.readline() == CREATED
        release.set()  # upstream breaks the connection only once Codex holds output
        with pytest.raises((http.client.IncompleteRead, ConnectionError)):
            response.read()
    finally:
        release.set()
        connection.close()
    time.sleep(0.3)
    assert upstream.tokens == [A]
    assert capfd.readouterr().err == ""


def test_a_stream_without_a_terminal_event_ends_with_upstreams_error_event(proxy, upstream, two):
    upstream.behaviors[A] = stream([CREATED, DELTA])
    reply_ = turn(proxy, "turn", stream_reply=True)
    assert reply_.body == CREATED + DELTA + wire.MISSING_TERMINAL_EVENT
    assert json.loads(wire.MISSING_TERMINAL_EVENT[6:])["error"]["code"] == "upstream_missing_terminal"


def test_a_codex_disconnect_cancels_the_upstream_request(proxy, upstream, two, capfd):
    upstream.behaviors[A] = stream([CREATED, "hang"], upstream)
    payload = {"model": "gpt-6.2-sol", "input": "hi", "stream": True}
    connection, response = connect(proxy, "POST", "/responses", body=json.dumps(payload).encode())
    assert response.readline() + response.readline() == CREATED
    response.close()
    connection.close()
    assert upstream.cancelled.wait(5)
    assert upstream.tokens == [A]
    assert capfd.readouterr().err == ""


# Request handling

@pytest.mark.parametrize("coding, compress", [
    ("zstd", zstd.compress), ("br", brotli.compress), ("gzip", gzip.compress), ("deflate", zlib.compress)])
def test_compressed_request_bodies_reach_upstream_decoded(proxy, upstream, two, coding, compress):
    plain = json.dumps({"model": "gpt-6.2-sol", "input": "x" * 5000, "stream": False}).encode()
    assert call(proxy, body=compress(plain), headers={"content-encoding": coding}).status == 200
    sent = upstream.requests[-1]
    assert sent["body"] == plain
    headers = {name.lower(): value for name, value in sent["headers"].items()}
    assert "content-encoding" not in headers
    assert headers["content-length"] == str(len(plain))


@pytest.mark.parametrize("coding, body, status, code", [
    ("compress", b"x", 415, "unsupported_content_encoding"),
    ("zstd", b"not zstd", 400, "invalid_request_body"),
])
def test_undecodable_request_bodies_are_refused(proxy, upstream, two, coding, body, status, code):
    refused = call(proxy, body=body, headers={"content-encoding": coding})
    assert (refused.status, refused.json()["error"]["code"]) == (status, code)
    assert upstream.requests == []


def test_a_responses_request_without_a_model_is_refused(proxy, upstream, two):
    refused = call(proxy, payload={"input": "hi"})
    assert (refused.status, refused.json()["error"]["code"]) == (400, "invalid_request_body")
    assert upstream.requests == []


def test_upstream_gets_the_accounts_credentials_and_none_of_codexs(proxy, upstream, two):
    payload = json.dumps({"model": "gpt-6.2-sol", "input": "hi"}).encode()
    assert call(proxy, "/v1/responses", body=payload, auth=None, headers={
        "x-api-key": proxy.client_key, "cookie": "session=local", "proxy-authorization": "Basic local",
        "x-openai-actor-authorization": "local-capability", "chatgpt-account-id": "codex-own",
        "OpenAI-Beta": "responses_websockets=2026-02-06", "session_id": "thread-1"}).status == 200
    sent = {name.lower(): value for name, value in upstream.requests[-1]["headers"].items()}
    assert upstream.requests[-1]["path"] == "/backend-api/codex/responses"
    assert (sent["authorization"], sent["chatgpt-account-id"]) == (f"Bearer {A}", "fixture-a")
    assert (sent["openai-beta"], sent["originator"], sent["session_id"]) == ("responses=experimental", "codex_cli_rs", "thread-1")
    assert not {"x-api-key", "cookie", "proxy-authorization", "x-openai-actor-authorization"} & set(sent)


def test_a_websocket_upgrade_is_answered_with_426(proxy, upstream, two):
    refused = call(proxy, method="GET", headers={
        "upgrade": "websocket", "connection": "Upgrade", "sec-websocket-version": "13",
        "sec-websocket-key": base64.b64encode(b"0123456789abcdef").decode()})
    assert (refused.status, refused.json()["error"]["code"]) == (426, "runtime_rotation_proxy_http_required")
    assert upstream.requests == []


def test_models_come_from_the_selected_account_as_is(proxy, upstream, pool_path, two):
    catalog = {"models": [{"slug": "gpt-6.2-sol", "display_name": "Fixture Sol"}]}
    upstream.behaviors[B] = reply(200, catalog, {"etag": '"catalog-1"'})
    change(pool_path, "switch", two[1])
    listed = call(proxy, "/models?client_version=0.172.0", method="GET")
    assert (listed.status, listed.json(), listed.headers["etag"]) == (200, catalog, '"catalog-1"')
    sent = upstream.requests[-1]
    assert (sent["method"], sent["path"], sent["query"], sent["token"]) == (
        "GET", "/backend-api/codex/models", "client_version=0.172.0", B)


def test_other_codex_paths_pass_through_once_with_the_selected_account(proxy, upstream, pool_path, two):
    upstream.behaviors[A] = QUOTA
    passed = call(proxy, "/v1/images/generations", payload={"prompt": "a fixture"})
    assert (passed.status, passed.json()["error"]["type"]) == (429, "usage_limit_reached")
    assert call(proxy, "/alpha/search", payload={"q": "fixture"}).status == 429
    assert call(proxy, "/thread/goal/get?thread_id=t1", method="GET").status == 429
    assert [(r["path"], r["token"]) for r in upstream.requests] == [
        ("/backend-api/codex/images/generations", A), ("/backend-api/codex/alpha/search", A),
        ("/backend-api/codex/thread/goal/get", A)]
    assert "rateLimitResetTimes" not in read_pool(pool_path)["accounts"][0]


# Client authentication

def test_codex_is_accepted_with_the_client_key_a_live_pool_token_or_its_own_login(proxy, upstream, pool_path, temp_home):
    write_pool(pool_path, [account("a"), account("b", enabled=False), account("c", expiresAt=now_ms() - 1),
                           account("d", authInvalidatedAt=now_ms())])
    native, stale = jwt({"exp": time.time() + 600}), jwt({"exp": time.time() - 1})
    (temp_home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": native}}), encoding="utf-8")
    status = lambda **options: call(proxy, "/models", method="GET", **options).status  # noqa: E731
    assert status() == 200
    assert status(auth=None, headers={"x-api-key": proxy.client_key}) == 200
    assert status(auth=A) == 200
    assert status(auth=native) == 200
    for rejected in ("access-fixture-b", "access-fixture-c", "access-fixture-d", "someone-else", stale):
        assert status(auth=rejected) == 401, rejected
    assert status(auth=None) == 401
    assert status(auth=None, headers={"x-api-key": "wrong"}) == 401
    (temp_home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": stale}}), encoding="utf-8")
    assert status(auth=stale) == 401


def test_unknown_callers_get_401_before_any_path_is_revealed(proxy, two):
    unknown = call(proxy, "/nowhere", method="GET", auth="someone-else")
    assert (unknown.status, unknown.json()["error"]["code"]) == (401, "runtime_rotation_proxy_unauthorized")
    missing = call(proxy, "/nowhere", method="GET")
    assert (missing.status, missing.json()["error"]["code"]) == (404, "runtime_rotation_proxy_not_found")
    assert call(proxy, "/responses", method="GET").status == 404


# Pool reorders (model.swap and model.move). The router keeps no slot of its own between
# requests, and within one request it follows each account by identity. The codex-multi-auth
# side of the same rule is tests/test_reorder.py.

C = "access-fixture-c"
QUOTA_KEY = '["workspace","fixture-{}","gpt-5.2"]'
PLAIN_401 = reply(401, {"error": {"message": "Unauthorized"}})


def three(pool_path: str, **extra: Any) -> list[dict]:
    accounts = [account("a"), account("b"), account("c")]
    write_pool(pool_path, accounts, **extra)
    return accounts


def names(pool: dict) -> str:
    return "".join(row["accountId"].removeprefix("fixture-") for row in pool["accounts"])


def named(pool: dict, slot: object) -> str | None:
    return pool["accounts"][slot]["accountId"].removeprefix("fixture-") if isinstance(slot, int) else None


def appended(pool: dict) -> dict:
    """What the login write does for a new account: append it, selection untouched."""
    return {**pool, "accounts": pool["accounts"] + [account("d")]}


# Each reorder of [a, b, c], with the pinned slot it is tested with and the order it leaves.
REORDERS: dict[str, tuple[int, list[Callable[[dict, list[dict]], dict]], str]] = {
    "swap": (0, [lambda pool, rows: model.swap(pool, model.ref(rows[0]), model.ref(rows[2]))], "cba"),
    "move": (0, [lambda pool, rows: model.move(pool, model.ref(rows[0]), 3)], "bca"),
    "insert": (2, [lambda pool, rows: appended(pool),
                   lambda pool, rows: model.move(pool, model.ref(account("d")), 2)], "adbc"),
    "remove": (2, [lambda pool, rows: model.mutate(pool, "remove", model.ref(rows[0]), now_ms())], "bc"),
}


def reorder(pool_path: str, name: str, rows: list[dict]) -> None:
    for step in REORDERS[name][1]:
        store.transaction(lambda pool: step(pool, rows), pool_path)


def hold(upstream: FakeUpstream, token: str, then: Behavior = answer) -> tuple[threading.Event, threading.Event]:
    """Hold `token`'s next request before any response header; returns (arrived, release)."""
    arrived, release = threading.Event(), threading.Event()

    async def behavior(request: web.Request) -> web.StreamResponse:
        arrived.set()
        await asyncio.get_running_loop().run_in_executor(None, release.wait, 10)
        return await then(request)
    upstream.behaviors[token] = behavior
    return arrived, release


def during(request: Callable[[], Reply], arrived: threading.Event, release: threading.Event,
           write: Callable[[], None]) -> Reply:
    """Run `request` in the background, apply `write` while its attempt is held, then finish it."""
    with concurrent.futures.ThreadPoolExecutor(1) as executor:
        pending = executor.submit(request)
        assert arrived.wait(10)
        write()
        release.set()
        return pending.result(10)


@pytest.mark.parametrize("name", REORDERS)
def test_after_a_reorder_the_next_request_goes_to_the_pinned_account(proxy, upstream, pool_path, name):
    pinned, _, order = REORDERS[name]
    rows = three(pool_path, pinnedAccountIndex=pinned)
    token = rows[pinned]["accessToken"]
    assert turn(proxy, "before").status == 200
    reorder(pool_path, name, rows)
    saved = read_pool(pool_path)
    assert names(saved) == order
    assert named(saved, saved["pinnedAccountIndex"]) == named({"accounts": rows}, pinned)
    assert turn(proxy, "after").status == 200
    assert call(proxy, "/models", method="GET").status == 200
    assert [r["token"] for r in upstream.requests] == [token, token, token]


@pytest.mark.parametrize("name", REORDERS)
def test_after_a_reorder_each_family_starts_at_the_same_account(proxy, upstream, pool_path, name):
    families = {family: 1 for family in schema.MODEL_FAMILIES} | {"gpt-5.2": 2}
    rows = three(pool_path, activeIndex=1, activeIndexByFamily=families)
    reorder(pool_path, name, rows)
    before = Path(pool_path).read_text(encoding="utf-8")
    assert turn(proxy, "responses").status == 200  # gpt-5.2: c
    assert call(proxy, "/models", method="GET").status == 200  # codex: b
    assert [r["token"] for r in upstream.requests] == [C, B]
    assert Path(pool_path).read_text(encoding="utf-8") == before, "a cursor account served: nothing to rewrite"


def test_a_reorder_during_a_pinned_attempt_reports_the_pin_by_its_new_slot(proxy, upstream, pool_path):
    rows = three(pool_path, pinnedAccountIndex=0)
    arrived, release = hold(upstream, A, QUOTA)
    rejected = during(lambda: turn(proxy, "pinned"), arrived, release,
                      lambda: store.transaction(lambda pool: model.swap(pool, model.ref(rows[0]), model.ref(rows[2])), pool_path))
    error = rejected.json()["error"]
    assert rejected.status == 429
    assert (error["pinnedAccountIndex"], error["reason"], error["account_skip_reasons"]) == (2, "rate-limited", {"2": "rate-limited"})
    assert "Pinned account 3 is currently unavailable (rate-limited)" in error["message"]
    saved = read_pool(pool_path)
    assert (names(saved), named(saved, saved["pinnedAccountIndex"])) == ("cba", "a")
    assert QUOTA_KEY.format("a") in saved["accounts"][2]["rateLimitResetTimes"]
    assert "rateLimitResetTimes" not in saved["accounts"][0]


def test_a_reorder_during_an_attempt_keeps_each_skip_reason_with_its_account(proxy, upstream, pool_path):
    rows = three(pool_path, activeIndexByFamily={family: 0 for family in schema.MODEL_FAMILIES})
    upstream.behaviors[A] = QUOTA
    upstream.behaviors[C] = QUOTA
    arrived, release = hold(upstream, B, PLAIN_401)
    rejected = during(lambda: turn(proxy, "nobody"), arrived, release,
                      lambda: store.transaction(lambda pool: model.swap(pool, model.ref(rows[0]), model.ref(rows[1])), pool_path))
    error = rejected.json()["error"]
    assert (rejected.status, error["code"]) == (429, "codex_runtime_rotation_pool_exhausted")
    # Now [b, a, c]: b failed sign-in, a and c are at quota.
    assert error["account_skip_reasons"] == {"0": "auth-failure", "1": "rate-limited", "2": "rate-limited"}
    assert upstream.tokens == [A, B, C]


def test_a_reorder_during_an_out_of_turn_attempt_moves_the_cursor_to_the_serving_account(proxy, upstream, pool_path):
    rows = three(pool_path, activeIndexByFamily={family: 0 for family in schema.MODEL_FAMILIES})
    upstream.behaviors[A] = QUOTA
    arrived, release = hold(upstream, B)
    served = during(lambda: turn(proxy, "out of turn"), arrived, release,
                    lambda: store.transaction(lambda pool: model.swap(pool, model.ref(rows[0]), model.ref(rows[1])), pool_path))
    assert served.status == 200 and upstream.tokens == [A, B]
    saved = read_pool(pool_path)
    assert names(saved) == "bac"
    # b served out of turn: its family's cursor names b, the others still name a.
    assert named(saved, saved["activeIndexByFamily"]["gpt-5.2"]) == "b"
    assert {named(saved, saved["activeIndexByFamily"][family]) for family in schema.MODEL_FAMILIES if family != "gpt-5.2"} == {"a"}
    assert named(saved, saved["activeIndex"]) == "a"
    assert QUOTA_KEY.format("a") in saved["accounts"][1]["rateLimitResetTimes"]
    assert saved["accounts"][0]["lastSwitchReason"] == "rotation"


# A `coswap run` session's account: upstream's ephemeral forced pin (forcedAccountIndex, issue #623),
# named by identity and passed to start_proxy. tests/test_session_pin.py proves the same cases against
# codex-multi-auth's real router.

REAL_ENSURE_FRESH = refresh.ensure_fresh  # before the `refreshes` fixture stubs it


def selection(pool: dict) -> dict:
    """Every field a session request must leave alone: the pin, every cursor, the generation, and the
    per-row marks a cursor move stamps (lastSwitchReason, lastUsed)."""
    return {"pinnedAccountIndex": pool.get("pinnedAccountIndex"), "activeIndex": pool.get("activeIndex"),
            "activeIndexByFamily": pool.get("activeIndexByFamily"), "affinityGeneration": pool.get("affinityGeneration"),
            "rows": [(row.get("lastSwitchReason"), row.get("lastUsed")) for row in pool["accounts"]]}


@pytest.fixture
def session(upstream: FakeUpstream, refreshes: dict, pool_path: str, temp_home: Path, monkeypatch: pytest.MonkeyPatch):
    """Starts a router whose session account is `row` (by identity); every router stops at the end."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    handles: list[Any] = []

    def start(row: dict) -> Any:
        handle = start_proxy(upstream_base=upstream.base_url, pool_path=pool_path,
                             codex_home=str(temp_home / ".codex"), session_account=model.identity(row))
        handles.append(handle)
        return handle
    yield start
    for handle in handles:
        handle.stop()


@pytest.fixture
def cursor_moves(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Every cursor edit the router asks for, even one move_cursor itself would refuse."""
    calls: list[tuple] = []
    real = policy.move_cursor

    def spy(pool: dict, row: dict, family: str, now: int, forced: str | None = None) -> bool:
        calls.append((row.get("accountId"), family, forced))
        return real(pool, row, family, now, forced)
    monkeypatch.setattr(policy, "move_cursor", spy)
    return calls


@pytest.mark.parametrize("mode", ["pinned", "automatic"])
def test_a_session_account_takes_every_request_and_writes_no_selection(session, upstream, pool_path, cursor_moves, mode):
    families = {family: 0 for family in schema.MODEL_FAMILIES}
    rows = three(pool_path, activeIndexByFamily=families, affinityGeneration=7,
                 **({"pinnedAccountIndex": 0} if mode == "pinned" else {}))
    before = selection(read_pool(pool_path))
    handle = session(rows[2])
    assert turn(handle, "responses").status == 200
    assert call(handle, "/models", method="GET").status == 200
    assert [r["token"] for r in upstream.requests] == [C, C], "c out of turn, over a pin on a, for every route"
    assert selection(read_pool(pool_path)) == before
    assert cursor_moves == [], "no cursor edit is even attempted for a session request"


def test_a_session_account_is_still_a_pin_through_its_network_error_cooldown(session, upstream, pool_path):
    """The only routable account is the session's, and only as a pin (upstream's allowPinnedCooldown)."""
    later = now_ms() + 60_000
    rows = [account("a", rateLimitResetTimes={QUOTA_KEY.format("a"): later}),
            account("b", rateLimitResetTimes={QUOTA_KEY.format("b"): later}),
            account("c", coolingDownUntil=later, cooldownReason="network-error")]
    write_pool(pool_path, rows)
    assert turn(session(rows[2]), "retry").status == 200
    assert upstream.tokens == [C]


def test_a_session_account_that_hits_its_limit_fails_closed_and_keeps_the_bookkeeping(session, upstream, pool_path):
    rows = three(pool_path)
    upstream.behaviors[C] = QUOTA
    before = selection(read_pool(pool_path))
    handle = session(rows[2])
    rejected = turn(handle, "limited")
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["pin_source"], error["reason"], error["pinnedAccountIndex"]) == (
        429, "codex_pinned_account_unavailable", "forced", "rate-limited", 2)
    assert error["message"].endswith("; the pin was set by this session's launcher, so relaunch to select a different account.")
    assert upstream.tokens == [C], "never another account"
    saved = read_pool(pool_path)
    assert QUOTA_KEY.format("c") in saved["accounts"][2]["rateLimitResetTimes"], "rate-limit bookkeeping goes on"
    assert selection(saved) == before
    # The marker now holds it back before any upstream request, still as a forced pin, not pool exhaustion.
    again = turn(handle, "still limited")
    assert (again.status, again.json()["error"]["code"], again.json()["error"]["pin_source"]) == (
        429, "codex_pinned_account_unavailable", "forced")
    assert upstream.tokens == [C]


@pytest.mark.parametrize("state", ["removed", "disabled", "workspace-disabled", "needs sign-in", "rate-limited"])
def test_a_session_account_that_left_or_cannot_serve_fails_closed(session, upstream, pool_path, state):
    rows = three(pool_path)
    handle = session(rows[1])
    later = now_ms() + 120_000
    edits = {
        "removed": lambda pool: model.mutate(pool, "remove", model.ref(rows[1]), now_ms()),
        "disabled": lambda pool: model.mutate(pool, "disable", model.ref(rows[1]), now_ms()),
        "workspace-disabled": lambda pool: {**pool, "accounts": [pool["accounts"][0], {
            **pool["accounts"][1], "workspaces": [{"id": "fixture-b", "enabled": False}]}, pool["accounts"][2]]},
        "needs sign-in": lambda pool: {**pool, "accounts": [pool["accounts"][0], {
            **pool["accounts"][1], "authInvalidatedAt": now_ms()}, pool["accounts"][2]]},
        "rate-limited": lambda pool: {**pool, "accounts": [pool["accounts"][0], {
            **pool["accounts"][1], "rateLimitResetTimes": {QUOTA_KEY.format("b"): later}}, pool["accounts"][2]]},
    }
    store.transaction(edits[state], pool_path)
    rejected = turn(handle, "turn")
    error = rejected.json()["error"]
    expected = {"removed": (None, "missing"), "disabled": (1, "disabled"), "rate-limited": (1, "rate-limited"),
                "workspace-disabled": (1, "workspace-disabled"), "needs sign-in": (1, policy.AUTH_INVALIDATION_MARKER)}
    # A login that needs sign-in is a 400 no wait cures, naming the remedy; the rest are the pin's 429.
    assert (rejected.status, error["code"], error["pin_source"]) == (
        400 if state == "needs sign-in" else 429, "codex_pinned_account_unavailable", "forced")
    assert (error["pinnedAccountIndex"], error["reason"]) == expected[state]
    if state == "removed":
        assert error["message"] == ("The pinned account is currently unavailable (missing); the pin was set by this "
                                    "session's launcher, so relaunch to select a different account.")
    if state == "needs sign-in":
        assert error["message"] == "Account 2 (fixture-b@example.test) needs sign-in — run coswap add 2"
    assert upstream.requests == [], "never another account"


def test_a_session_account_that_is_also_codexs_own_login_fails_closed_with_its_remedy(session, upstream, pool_path,
                                                                                    refreshes):
    rows = three(pool_path)
    refreshes["fail"][B] = refresh.RefreshError("Codex's own", reason="codex_login")
    rejected = turn(session(rows[1]), "turn")
    error = rejected.json()["error"]
    assert (rejected.status, error["code"], error["pin_source"], error["pinnedAccountIndex"], error["reason"]) == (
        400, "codex_pinned_account_unavailable", "forced", 1, policy.CODEX_LOGIN)
    assert error["message"] == ("Account 2 (fixture-b@example.test) is also Codex's own sign-in, which Codex refreshes "
                                "itself; sign it in again with coswap add 2 to give the pool its own login.")
    assert upstream.requests == [], "never another account"


def test_a_session_follows_its_account_across_reorders_removals_and_new_credentials(session, upstream, pool_path):
    """By identity in every fresh read: a swap, a move, another account's removal, a token refresh of a
    legacy row (no stored recordId), then signing in again to it."""
    import test_refresh
    from codex_swap.auth.claims import CLAIM_PATH
    from codex_swap.auth.login import Selection, apply_login
    from codex_swap.auth.oauth import Tokens

    legacy = {key: value for key, value in account("b").items() if key != "recordId"}
    rows = [account("a"), legacy, account("c")]
    write_pool(pool_path, rows)
    handle = session(legacy)

    def served() -> tuple[str, str | None]:
        """The token and workspace of the last request, and the session account's saved token now."""
        assert turn(handle, "turn").status == 200
        last = upstream.requests[-1]
        current = next(row for row in read_pool(pool_path)["accounts"] if row["accountId"] == "fixture-b")
        assert last["token"] == current["accessToken"]
        return last["token"], last["headers"].get("chatgpt-account-id")

    assert served() == (B, "fixture-b")
    store.transaction(lambda pool: model.swap(pool, model.ref(rows[0]), model.ref(legacy)), pool_path)  # [b, a, c]
    assert served() == (B, "fixture-b")
    store.transaction(lambda pool: model.move(pool, model.ref(legacy), 3), pool_path)  # [c, a, b]
    assert served() == (B, "fixture-b")
    store.transaction(lambda pool: model.mutate(pool, "remove", model.ref(rows[0]), now_ms()), pool_path)  # [c, b]
    assert served() == (B, "fixture-b")

    endpoint = test_refresh.FakeTokenEndpoint()
    try:
        refreshed = test_refresh.access_token("fixture-b", "fixture-b@example.test")
        endpoint.replies["refresh-fixture-b"] = test_refresh.Reply(body=test_refresh.token_body(refreshed, "refresh-b-2"))
        current = next(row for row in read_pool(pool_path)["accounts"] if row["accountId"] == "fixture-b")
        REAL_ENSURE_FRESH(current, pool_path=pool_path, auth_base=endpoint.base, skew_ms=24 * 3_600_000)
    finally:
        endpoint.close()
    assert endpoint.count("refresh-fixture-b") == 1
    assert served() == (refreshed, "fixture-b")

    again = test_refresh.access_token("fixture-b", "fixture-b@example.test", nonce="sign-in-again")
    tokens = Tokens(access=again, refresh="refresh-b-3", expires=now_ms() + 3_600_000,
                    id_token=jwt({"email": "fixture-b@example.test", CLAIM_PATH: {"chatgpt_account_id": "fixture-b"}}))
    target = model.ref(next(row for row in read_pool(pool_path)["accounts"] if row["accountId"] == "fixture-b"))
    store.transaction(lambda pool: apply_login(pool, tokens, Selection(), now_ms(), target=target, expected={
        "accountId": "fixture-b", "email": "fixture-b@example.test"})[0], pool_path)
    assert served() == (again, "fixture-b")
    assert [r["headers"].get("chatgpt-account-id") for r in upstream.requests] == ["fixture-b"] * 6


def test_signing_in_again_to_a_legacy_row_gives_it_a_new_identity_and_the_session_fails_closed(session, upstream,
                                                                                                   pool_path):
    """The one case a session cannot follow: a row with no stored recordId (saved by an old
    codex-multi-auth) whose login is written again before any refresh stored its derived id. The login
    write, like upstream's (tests/test_auth_oracle.py), keeps no recordId, so the derived identity hashes
    the new refresh token. The session then fails closed; it never reaches another account."""
    from codex_swap.auth.claims import CLAIM_PATH
    from codex_swap.auth.login import Selection, apply_login
    from codex_swap.auth.oauth import Tokens

    legacy = {key: value for key, value in account("b").items() if key != "recordId"}
    write_pool(pool_path, [account("a"), legacy, account("c")])
    handle = session(legacy)
    assert turn(handle, "before").status == 200 and upstream.tokens == [B]
    tokens = Tokens(access=jwt({CLAIM_PATH: {"chatgpt_account_id": "fixture-b"}}), refresh="refresh-b-new",
                    expires=now_ms() + 3_600_000, id_token=jwt({"email": "fixture-b@example.test"}))
    store.transaction(lambda pool: apply_login(pool, tokens, Selection(), now_ms(), target=model.ref(legacy), expected={
        "accountId": "fixture-b", "email": "fixture-b@example.test"})[0], pool_path)
    assert "recordId" not in read_pool(pool_path)["accounts"][1]
    rejected = turn(handle, "after")
    error = rejected.json()["error"]
    assert (rejected.status, error["reason"], error["pinnedAccountIndex"], error["pin_source"]) == (
        429, "missing", None, "forced")
    assert upstream.tokens == [B], "no request after the identity changed"


def test_a_reorder_during_a_session_attempt_reports_the_account_by_its_new_slot(session, upstream, pool_path):
    rows = three(pool_path)
    handle = session(rows[0])
    arrived, release = hold(upstream, A, QUOTA)
    rejected = during(lambda: turn(handle, "pinned"), arrived, release,
                      lambda: store.transaction(lambda pool: model.swap(pool, model.ref(rows[0]), model.ref(rows[2])), pool_path))
    error = rejected.json()["error"]
    assert (rejected.status, error["pin_source"], error["pinnedAccountIndex"], error["account_skip_reasons"]) == (
        429, "forced", 2, {"2": "rate-limited"})
    assert QUOTA_KEY.format("a") in read_pool(pool_path)["accounts"][2]["rateLimitResetTimes"]


def test_a_session_request_is_recorded_for_last_routed(session, upstream, pool_path, temp_home):
    rows = three(pool_path)
    before = now_ms()
    assert turn(session(rows[2]), "turn").status == 200
    routed = read_runtime_state(read_pool(pool_path), str(temp_home / ".codex" / "multi-auth")).last_inference_at
    assert routed[:2] == [None, None] and before <= routed[2] <= now_ms()


# Bookkeeping for the dashboard and lifecycle

def test_the_serving_account_is_recorded_for_last_routed(proxy, upstream, pool_path, temp_home, two):
    upstream.behaviors[A] = QUOTA
    before = now_ms()
    assert turn(proxy, "turn").status == 200
    pool = read_pool(pool_path)
    routed = read_runtime_state(pool, str(temp_home / ".codex" / "multi-auth")).last_inference_at
    assert routed[0] is None
    assert before <= routed[1] <= now_ms()


def test_the_real_refresh_functions_plug_in(upstream, pool_path, temp_home, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    errors: list[BaseException] = []

    def spy(function: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return function(*args, **kwargs)
            except BaseException as error:
                errors.append(error)
                raise
        return wrapped

    monkeypatch.setattr(refresh, "ensure_fresh", spy(refresh.ensure_fresh))
    monkeypatch.setattr(refresh, "sync_native_login", spy(refresh.sync_native_login))
    accounts = [account("a"), account("b")]
    write_pool(pool_path, accounts)
    unrelated = jwt({"exp": time.time() + 600, "https://api.openai.com/auth": {"chatgpt_account_id": "someone-else"}})
    (temp_home / ".codex" / "auth.json").write_text(json.dumps(
        {"tokens": {"access_token": unrelated, "refresh_token": "refresh-someone-else", "account_id": "someone-else"}}),
        encoding="utf-8")
    handle = start_proxy(upstream_base=upstream.base_url, pool_path=pool_path, codex_home=str(temp_home / ".codex"))
    try:
        assert turn(handle, "turn").status == 200
    finally:
        handle.stop()
    assert upstream.tokens == [A]
    assert errors == []
    assert read_pool(pool_path)["accounts"][0]["accessToken"] == A  # unexpired: no refresh


def test_stop_is_idempotent_and_closes_the_port(upstream, pool_path, monkeypatch, refreshes):
    handle = start_proxy(upstream_base=upstream.base_url, pool_path=pool_path)
    try:
        assert handle.base_url.startswith("http://127.0.0.1:") and len(handle.client_key) >= 32
    finally:
        handle.stop()  # straight after startup: a stop must never be lost
    handle.stop()
    with pytest.raises(OSError):
        call(handle, "/models", method="GET", timeout=2)


def test_credentials_only_go_to_https_or_a_loopback_test_server():
    with pytest.raises(ValueError):
        start_proxy(upstream_base="http://chatgpt.com/backend-api")


def test_codex_own_newer_login_is_never_copied_into_the_pool(upstream, pool_path, temp_home):
    """Codex's login and a pool row for the same workspace stay independent token families.

    The tokens are shaped so upstream's native-login sync would adopt Codex's newer login
    (same account id and email, later iat), which is exactly what the router must not do.
    """
    now = time.time()
    claims = lambda issued, expires: {"iat": issued, "exp": expires, "email": "fixture-a@example.test",  # noqa: E731
                                      "https://api.openai.com/auth": {"chatgpt_account_id": "fixture-a"}}
    pooled = jwt(claims(now - 3_600, now + 3_600))
    write_pool(pool_path, [account("a", accessToken=pooled), account("b")])
    newer = jwt(claims(now, now + 86_400 * 9))
    (temp_home / ".codex" / "auth.json").write_text(json.dumps(
        {"auth_mode": "chatgpt", "tokens": {"access_token": newer, "refresh_token": "refresh-native-newer",
                                            "account_id": "fixture-a"}}), encoding="utf-8")
    assert refresh._native_match(read_pool(pool_path), refresh._native_tokens(  # sync WOULD adopt it
        (temp_home / ".codex" / "auth.json").read_text())) is not None
    handle = start_proxy(upstream_base=upstream.base_url, pool_path=pool_path, codex_home=str(temp_home / ".codex"))
    try:
        assert turn(handle, "turn").status == 200
    finally:
        handle.stop()
    after = read_pool(pool_path)["accounts"][0]
    assert (after["accessToken"], after["refreshToken"]) == (pooled, "refresh-fixture-a")
