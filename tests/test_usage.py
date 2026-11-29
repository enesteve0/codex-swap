"""Live usage: read-only GETs, identity checks, window placement, bounded concurrency."""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

import pytest

from codex_swap.model import Window, key, ref
from codex_swap.usage import fetch_quotas, workspace_id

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
        self.responses: dict[str, tuple[int, Any]] = {}
        self.delay = 0.0
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                with fake.lock:
                    fake.active += 1
                    fake.peak = max(fake.peak, fake.active)
                    fake.requests.append({"path": self.path, **{k.lower(): v for k, v in self.headers.items()}})
                time.sleep(fake.delay)
                status, body = fake.responses.get(self.headers.get("chatgpt-account-id", ""), (404, {}))
                with fake.lock:
                    fake.active -= 1
                if status == 302:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                    self.end_headers()
                    return
                payload = json.dumps(body).encode()
                self.send_response(status)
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
    server = ThreadingHTTPServer(("127.0.0.1", 0), usage.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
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
