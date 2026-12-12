"""Live usage: read-only GETs, identity checks, window placement, bounded concurrency."""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

import pytest

import socket

from codex_swap.model import Quota, Window, key, ref
from codex_swap.usage import FetchOutcome, fetch_outcomes, fetch_quotas, fetch_usage, request_blocker, workspace_id

FAR = 4102444800000


def token(user: str = "user-1", account_id: str | None = None) -> str:
    claim: dict[str, Any] = {"chatgpt_user_id": user}
    if account_id:
        claim["chatgpt_account_id"] = account_id
    body = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": claim}).encode()).rstrip(b"=").decode()
    return f"e30.{body}.sig"


def account(workspace: str, user: str = "user-1", **extra: Any) -> dict:
    return {"recordId": "rec-" + workspace, "accountId": workspace, "refreshToken": "rt-" + workspace, "addedAt": 1,
            "lastUsed": 1, "accessToken": token(user), "expiresAt": FAR, **extra}


class FakeUsage:
    """A local stand-in for the usage endpoint that records requests and concurrency."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: dict[str, tuple] = {}  # workspace -> (status, body[, headers])
        self.delay = 0.0
        self.active = self.peak = 0
        self.lock = threading.Lock()
        self.on_request: Any = None

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                with fake.lock:
                    fake.active += 1
                    fake.peak = max(fake.peak, fake.active)
                    fake.requests.append({"path": self.path, **{k.lower(): v for k, v in self.headers.items()}})
                if fake.on_request is not None:
                    fake.on_request()
                time.sleep(fake.delay)
                status, body, *extra = fake.responses.get(self.headers.get("chatgpt-account-id", ""), (404, {}))
                with fake.lock:
                    fake.active -= 1
                if status == 302:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                    self.end_headers()
                    return
                payload = (body if isinstance(body, bytes) else json.dumps(body).encode())
                self.send_response(status)
                for name, value in (extra[0] if extra else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        return Handler


@pytest.fixture
def fake() -> Iterator[tuple[FakeUsage, str]]:
    usage = FakeUsage()

    class Quiet(ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:
            pass  # A client that timed out on purpose closes the connection mid-reply.

    server = Quiet(("127.0.0.1", 0), usage.handler())
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield usage, f"http://127.0.0.1:{server.server_address[1]}/backend-api"
    server.shutdown()


def usage_body(workspace: str, user: str = "user-1", primary: dict | None = None, secondary: dict | None = None) -> dict:
    return {"account_id": workspace, "user_id": user, "rate_limit": {"primary_window": primary, "secondary_window": secondary}}


def test_reads_both_windows_by_length_with_identity_checked(fake) -> None:
    usage, base = fake
    a = account("ws-a")
    usage.responses["ws-a"] = (200, usage_body("ws-a", primary={"used_percent": 70, "reset_at": 2000, "limit_window_seconds": 604800},
                                               secondary={"used_percent": 12.5, "reset_at": 1000, "limit_window_seconds": 18000}))
    result = fetch_quotas([a], threading.Event(), base=base)[key(ref(a))]
    assert result.five_hour == Window(12.5, 1_000_000) and result.weekly == Window(70, 2_000_000)
    assert not result.unavailable
    sent = usage.requests[0]
    assert sent["path"] == "/backend-api/wham/usage"
    assert sent["authorization"] == "Bearer " + a["accessToken"] and sent["chatgpt-account-id"] == "ws-a"


@pytest.mark.parametrize("response", [
    (200, usage_body("other-ws")), (200, usage_body("ws-a", user="someone-else")), (500, {}), (302, {}), (200, ["not", "a", "dict"]),
], ids=["wrong workspace", "wrong user", "server error", "redirect", "bad body"])
def test_unverifiable_responses_read_as_unavailable(fake, response) -> None:
    usage, base = fake
    a = account("ws-a")
    usage.responses["ws-a"] = response
    assert fetch_quotas([a], threading.Event(), base=base)[key(ref(a))].unavailable


@pytest.mark.parametrize("extra", [{"enabled": False}, {"authInvalidatedAt": 5}, {"expiresAt": 1}, {"accessToken": ""},
                                   {"workspaces": [{"id": "ws-a", "enabled": False}]}],
                         ids=["disabled", "invalidated", "expired", "no token", "workspace disabled"])
def test_unusable_credentials_make_no_request(fake, extra) -> None:
    usage, base = fake
    a = account("ws-a", **extra)
    assert fetch_quotas([a], threading.Event(), base=base)[key(ref(a))].unavailable
    assert usage.requests == []


def test_at_most_three_requests_at_once_and_cancel_skips_the_rest(fake) -> None:
    usage, base = fake
    usage.delay = 0.2
    accounts = [account(f"ws-{i}") for i in range(7)]
    for a in accounts:
        usage.responses[a["accountId"]] = (200, usage_body(a["accountId"], primary={"used_percent": 1}))
    results = fetch_quotas(accounts, threading.Event(), base=base)
    assert usage.peak == 3 and len(results) == 7 and not any(q.unavailable for q in results.values())
    cancelled = threading.Event()
    cancelled.set()
    usage.requests.clear()
    assert all(q.unavailable for q in fetch_quotas(accounts, cancelled, base=base).values())
    assert usage.requests == []


def test_workspace_id_follows_upstream_rules() -> None:
    assert workspace_id({"accountId": "  ws-1 "}) == "ws-1"
    assert workspace_id({"accessToken": token(account_id="from-token")}) == "from-token"
    assert workspace_id({"workspaces": [{"id": "a", "enabled": True}, {"id": "b", "enabled": True}], "currentWorkspaceIndex": 1}) == "b"
    org = {"accountId": "org-123", "accessToken": token(account_id="ws-native")}
    assert workspace_id(org) == "ws-native"
    assert workspace_id({**org, "codexCliMirror": {"forAccountId": "org-123", "accountId": "ws-mirror"}}) == "ws-mirror"
    assert workspace_id({"accountId": "org-123", "accessToken": token()}) is None


# Outcomes the usage store tells apart


def one(fake, response: tuple, **extra: Any) -> FetchOutcome:
    usage, base = fake
    a = account("ws-a", **extra)
    usage.responses["ws-a"] = response
    return fetch_usage(a, base=base)


@pytest.mark.parametrize(("response", "error", "retry_after"), [
    ((429, {}, {"Retry-After": "120"}), "http-429", 120.0),
    ((429, {}, {"Retry-After": "0"}), "http-429", 0.0),
    ((429, {}), "http-429", None),
    ((429, {}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), "http-429", None),
    ((503, {}, {"Retry-After": "30"}), "http-503", 30.0),
    ((500, {}), "http-500", None),
    ((302, {}), "http-302", None),
    ((200, b"not json"), "bad-response", None),
    ((200, ["not", "a", "dict"]), "bad-response", None),
    ((200, usage_body("other-ws")), "identity-mismatch", None),
    ((200, usage_body("ws-a", user="someone-else")), "identity-mismatch", None),
], ids=["429", "429 edge", "429 bare", "429 date", "503", "500", "redirect", "not json", "not a dict", "workspace",
        "user"])
def test_failures_are_classified_with_retry_after(fake, response, error: str, retry_after: float | None) -> None:
    assert one(fake, response) == FetchOutcome(error=error, retry_after_s=retry_after)


# The usage endpoint's refusals of a saved login, as it sends them (synthetic messages where the real
# one is not known).
REVOKED = {"error": {"message": "Encountered invalidated oauth token for user, failing request", "type": None,
                     "code": "token_revoked", "param": None}, "status": 401}
INVALIDATED = {"error": {"message": "fixture message", "type": None, "code": "token_invalidated", "param": None},
               "status": 401}
DEACTIVATED_WORKSPACE = {"detail": {"code": "deactivated_workspace"}}


@pytest.mark.parametrize(("response", "error", "code"), [
    ((401, REVOKED), "auth-revoked", "token_revoked"),
    ((401, INVALIDATED), "auth-revoked", "token_invalidated"),
    ((401, {"error": {"message": "Your authentication token has been invalidated. Please sign in again."}}),
     "auth-revoked", None),
    ((402, DEACTIVATED_WORKSPACE), "workspace-deactivated", "deactivated_workspace"),
    ((403, DEACTIVATED_WORKSPACE), "workspace-deactivated", "deactivated_workspace"),
    ((401, DEACTIVATED_WORKSPACE), "auth-unknown", "deactivated_workspace"),  # Only a 402 or 403 says that.
    ((401, {"code": "account_deactivated"}), "account-deactivated", "account_deactivated"),
    ((403, {"error": {"code": "ACCOUNT_SUSPENDED"}}), "account-deactivated", "ACCOUNT_SUSPENDED"),
    ((402, {"error": "account_deleted"}), "account-deactivated", "account_deleted"),
    ((401, {"error": {"message": "fixture", "code": "invalid_api_key"}}), "auth-unknown", "invalid_api_key"),
    ((401, {"error": "not a code, a sentence"}), "auth-unknown", None),
    ((401, b""), "auth-unknown", None),
    ((401, b"\xff\xfe not json"), "auth-unknown", None),
    ((403, b"<html><title>Just a moment...</title></html>"), "http-403", None),
    ((403, {"detail": {"code": "unsupported_country_region_territory"}}), "http-403",
     "unsupported_country_region_territory"),
    ((402, {}), "http-402", None),
], ids=["revoked", "invalidated", "invalidation message", "402 workspace", "403 workspace", "401 workspace",
        "account deactivated", "account suspended", "account deleted", "unknown 401 code", "a sentence",
        "empty 401", "unreadable 401", "403 challenge page", "403 other code", "402 bare"])
def test_a_refusal_of_the_login_is_classified_by_the_code_in_its_body(fake, response, error: str,
                                                                      code: str | None) -> None:
    outcome = one(fake, response)
    assert outcome == FetchOutcome(error=error, code=code)
    assert "Encountered" not in repr(outcome) and "fixture" not in repr(outcome), "only the kind and the code"


def test_an_error_body_is_read_only_so_far_and_never_raises() -> None:
    from codex_swap.usage import ERROR_BODY_MAX_BYTES, classify_auth
    padded = json.dumps({"code": "token_revoked", "padding": "x" * ERROR_BODY_MAX_BYTES}).encode()
    assert classify_auth(401, padded[:ERROR_BODY_MAX_BYTES]) == ("auth-unknown", None)  # Cut short: no JSON.
    # Too deep to parse: json raises RecursionError (at this depth on every supported Python).
    assert classify_auth(401, b"[" * 1_000_000 + b"]" * 1_000_000) == ("auth-unknown", None)
    assert classify_auth(401, json.dumps({"code": "x" * 65}).encode()) == ("auth-unknown", None)
    assert classify_auth(401, json.dumps({"code": "token_revoked\x1b[2J"}).encode()) == ("auth-unknown", None)


def test_network_failures_and_timeouts_are_their_own_kinds(fake) -> None:
    usage, base = fake
    with socket.socket() as probe:  # A port that is closed by the time the request runs.
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    assert fetch_usage(account("ws-a"), base=f"http://127.0.0.1:{closed}/backend-api").error == "network"
    usage.delay = 0.5
    usage.responses["ws-a"] = (200, usage_body("ws-a"))
    assert fetch_usage(account("ws-a"), base=base, timeout=0.1).error == "timeout"


def test_a_reading_carries_the_plan_and_window_lengths(fake) -> None:
    body = usage_body("ws-a", primary={"used_percent": 30, "reset_at": 1000, "limit_window_seconds": 18000},
                      secondary={"used_percent": 60, "reset_at": 9000, "limit_window_seconds": 604800})
    outcome = one(fake, (200, {**body, "plan_type": " plus\u202e "}))
    assert outcome.error is None and outcome.quota is not None
    assert outcome.quota.plan_type == "plus"  # Untrusted text: trimmed and stripped of controls.
    assert (outcome.quota.five_hour.length_seconds, outcome.quota.weekly.length_seconds) == (18000, 604800)
    assert one(fake, (200, usage_body("ws-a"))).quota.plan_type is None  # type: ignore[union-attr]
    assert one(fake, (200, {**usage_body("ws-a"), "plan_type": 7})).quota.plan_type is None  # type: ignore[union-attr]


@pytest.mark.parametrize(("extra", "reason"), [({"enabled": False}, "disabled"), ({"authInvalidatedAt": 5}, "needs-sign-in"),
                                               ({"expiresAt": 1}, "token-expired"), ({"accessToken": ""}, "no-token"),
                                               ({"accessToken": "e30.e30.sig"}, "no-user"),
                                               ({"workspaces": [{"id": "ws-a", "enabled": False}]}, "no-workspace")])
def test_unusable_credentials_are_skipped_with_a_reason(fake, extra, reason: str) -> None:
    usage, base = fake
    a = account("ws-a", **extra)
    assert request_blocker(a) == reason
    assert fetch_usage(a, base=base) == FetchOutcome(skipped=reason)
    assert usage.requests == []


class Launches:
    """An opener that records when each request is launched, then sends it."""

    def __init__(self) -> None:
        from codex_swap.usage import _opener
        self.opener = _opener()
        self.at: list[float] = []

    def open(self, request: Any, timeout: float) -> Any:
        self.at.append(time.monotonic())
        return self.opener.open(request, timeout=timeout)


def test_staggered_launches_and_a_cancel_during_the_stagger(fake) -> None:
    usage, base = fake
    accounts = [account(f"ws-{i}") for i in range(3)]
    for a in accounts:
        usage.responses[a["accountId"]] = (200, usage_body(a["accountId"], primary={"used_percent": 1}))
    launches = Launches()
    begun = time.monotonic()
    results = fetch_outcomes(accounts, threading.Event(), base=base, stagger=0.15, opener=launches)  # type: ignore[arg-type]
    assert all(outcome.quota for outcome in results.values())
    starts = sorted(launches.at)
    # Like Claude Swap's, the n-th launch waits for its slot, n × stagger after the pass began (not
    # after the previous launch, which a slow runner can start late). 20 ms covers Windows' clock.
    assert len(starts) == 3 and all(at - begun >= n * 0.15 - 0.02 for n, at in enumerate(starts))
    usage.requests.clear()
    cancel = threading.Event()
    usage.on_request = cancel.set  # Cancelled while the first request is being answered.
    results = fetch_outcomes(accounts, cancel, base=base, stagger=0.5)
    assert len(usage.requests) == 1
    assert [outcome.skipped for outcome in results.values()][1:] == ["cancelled", "cancelled"]


# The backend's store-backed usage


def test_backend_usage_reads_through_the_store_and_merges_the_cached_quota(fake, monkeypatch: pytest.MonkeyPatch) -> None:
    import functools
    from pathlib import Path

    from codex_swap import usage_store
    from codex_swap.local import LocalBackend
    from codex_swap.pool import paths

    usage, base = fake
    monkeypatch.setattr(usage_store, "fetch_outcomes", functools.partial(fetch_outcomes, base=base))
    on, off = account("ws-a", email="a@example.test"), account("ws-b", enabled=False)
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": [on, off], "activeIndex": 0}))
    usage.responses["ws-a"] = (200, {**usage_body("ws-a", primary={"used_percent": 12, "limit_window_seconds": 18000}),
                                     "plan_type": "pro"})
    fetches: list[int] = []
    found = LocalBackend().usage(threading.Event(), on_fetch=lambda: fetches.append(1))
    assert found[key(ref(on))].five_hour == Window(12.0) and found[key(ref(on))].plan_type == "pro"
    assert found[key(ref(off))].unavailable and not found[key(ref(off))].five_hour  # No request for it.
    assert len(usage.requests) == 1 and fetches == [1]
    LocalBackend().usage(threading.Event(), on_fetch=lambda: fetches.append(2))
    LocalBackend().usage(threading.Event(), force=True)
    assert len(usage.requests) == 1 and fetches == [1]  # Served from the store, refresh key or not.
    # codex-multi-auth's cache, refreshed while it routes, wins when it is newer.
    newer = int(time.time() * 1000) + 5000
    (Path(paths.multi_auth_dir()) / "quota-cache.json").write_text(json.dumps({"version": 1, "byEmail": {}, "byAccountId": {
        "ws-a": {"updatedAt": newer, "status": 200, "model": "gpt-5-codex", "planType": "pro",
                 "primary": {"usedPercent": 44, "windowMinutes": 300}, "secondary": {}}}}))
    merged = LocalBackend().usage(threading.Event())[key(ref(on))]
    assert merged.observed_at == newer and merged.five_hour == Window(44.0)


async def test_many_dashboard_ticks_make_one_request_per_account(fake, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real backend under the dashboard's tick: the store, not the tick rate, sets the request rate."""
    import functools
    from pathlib import Path

    from codex_swap import usage_store
    from codex_swap.local import LocalBackend
    from codex_swap.pool import paths
    from codex_swap.tui import CodexSwapApp

    usage, base = fake
    monkeypatch.setattr("codex_swap.tui.app.TICK_SECONDS", 0.05)
    monkeypatch.setattr(usage_store, "fetch_outcomes", functools.partial(fetch_outcomes, base=base))
    accounts = [account("ws-a", email="a@example.test"), account("ws-b", email="b@example.test")]
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0}))
    for a, used in zip(accounts, (42, 7)):
        usage.responses[a["accountId"]] = (200, usage_body(a["accountId"], primary={"used_percent": used}))

    class Counting(LocalBackend):
        passes = 0

        def usage(self, *args: Any, **kwargs: Any) -> dict:
            Counting.passes += 1
            return super().usage(*args, **kwargs)

    app = CodexSwapApp(Counting(), "watch")  # type: ignore[arg-type]
    async with app.run_test(size=(100, 32)) as pilot:
        for _ in range(1000):
            await pilot.pause(0.02)
            if Counting.passes >= 12:
                break
        assert Counting.passes >= 12
        assert sorted(r["chatgpt-account-id"] for r in usage.requests) == ["ws-a", "ws-b"]
        rows = app.accounts
        assert [app.quota(row).five_hour for row in rows] == [Window(42.0), Window(7.0)]  # type: ignore[union-attr]
        await pilot.press("f")  # Readings younger than three minutes are served even to the refresh key.
        passes = Counting.passes
        for _ in range(500):
            await pilot.pause(0.02)
            if Counting.passes >= passes + 3:
                break
        assert len(usage.requests) == 2


# Refusals through the store, with the real request


class StoreClock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def test_a_bare_403_only_backs_off_like_any_failure(fake) -> None:
    """A 403 that names no code may be an edge proxy's challenge: today's backoff, and the last reading
    stays trusted while it fails, as for any failure. Nothing waits for a new credential."""
    import functools

    from codex_swap.usage_store import BACKOFF_BASE_S, UsageStore, collect_usage

    usage, base = fake
    clock = StoreClock()
    store = UsageStore(clock=clock)
    a = account("ws-a")
    fetch = functools.partial(fetch_outcomes, base=base)

    def collect() -> Any:
        return collect_usage(store, [a], threading.Event(), fetch=fetch, rng=lambda: 0.5, force=True)[key(ref(a))]

    usage.responses["ws-a"] = (200, usage_body("ws-a", primary={"used_percent": 10, "limit_window_seconds": 18000}))
    collect()
    clock.now += 300
    usage.responses["ws-a"] = (403, b"<html><title>Just a moment...</title></html>")
    entry = collect()
    assert (entry.last_error, entry.error_code, entry.sentinel) == ("http-403", None, None)
    assert entry.backoff_until == clock.now + BACKOFF_BASE_S
    assert entry.trust_extended and isinstance(entry.decision_value(), Quota)
    clock.now += BACKOFF_BASE_S - 1
    collect()
    assert len(usage.requests) == 2
    clock.now += 1
    collect()
    assert len(usage.requests) == 3, "retried after the usual backoff"


def test_the_dashboard_reads_a_refusal_with_its_code(fake, monkeypatch: pytest.MonkeyPatch) -> None:
    """LocalBackend.usage carries a refusal of the login to the cards (Quota.last_error and error_code),
    also once it is a sentinel that stops every request."""
    import functools
    from pathlib import Path

    from codex_swap import usage_store
    from codex_swap.local import LocalBackend
    from codex_swap.pool import paths

    usage, base = fake
    monkeypatch.setattr(usage_store, "fetch_outcomes", functools.partial(fetch_outcomes, base=base))
    a = account("ws-a", email="a@example.test")
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": [a], "activeIndex": 0}))
    usage.responses["ws-a"] = (401, REVOKED)
    shown = LocalBackend().usage(threading.Event())[key(ref(a))]
    assert (shown.last_error, shown.error_code, shown.unavailable) == ("auth-revoked", "token_revoked", True)
    assert LocalBackend().usage(threading.Event(), force=True)[key(ref(a))].last_error == "auth-revoked"
    assert len(usage.requests) == 1, "never asked again"


def test_no_response_body_reaches_the_cache_or_the_log(fake, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    import functools
    import logging
    from pathlib import Path

    from codex_swap import data_paths, usage_store
    from codex_swap.local import LocalBackend
    from codex_swap.pool import paths

    usage, base = fake
    monkeypatch.setattr(usage_store, "fetch_outcomes", functools.partial(fetch_outcomes, base=base))
    a = account("ws-a", email="a@example.test")
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": [a], "activeIndex": 0}))
    usage.responses["ws-a"] = (401, REVOKED)
    with caplog.at_level(logging.WARNING, logger="codex-swap"):
        LocalBackend().usage(threading.Event())
    stored = data_paths.usage_cache_path().read_text()
    assert '"lastError": "auth-revoked"' in stored and '"lastErrorCode": "token_revoked"' in stored
    assert "Usage fetch failed for account #1: auth-revoked (token_revoked)" in caplog.text
    for text in (stored, caplog.text):
        assert "Encountered" not in text and "invalidated oauth" not in text and a["accessToken"] not in text
        assert a["refreshToken"] not in text
