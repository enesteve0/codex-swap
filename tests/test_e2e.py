"""End to end: launcher -> real router -> fake upstream, driven by a stub Codex client.

The stub behaves like Codex 0.172 as captured in the Phase 0 gate: it reads the router address
from its -c arguments, authenticates with its own auth.json token, and sends a zstd-compressed
streaming Responses request.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import sys
import threading
from functools import partial
from pathlib import Path
from typing import Any, Iterator

import pytest
from aiohttp import web

from codex_swap import launcher
from codex_swap.pool import paths, store
from codex_swap.proxy import start_proxy

STUB = r'''
import json, os, re, sys, urllib.request
try:
    from compression import zstd
except ImportError:
    from backports import zstd
base = next(re.match(r'openai_base_url="(.*)"', a).group(1) for a in sys.argv if a.startswith("openai_base_url="))
token = json.load(open(os.path.join(os.environ["CODEX_HOME"], "auth.json")))["tokens"]["access_token"]
body = zstd.compress(json.dumps({"model": "gpt-6.2-sol", "input": "hi", "stream": True, "store": False}).encode())
request = urllib.request.Request(base + "/responses", data=body, method="POST", headers={
    "authorization": "Bearer " + token, "content-type": "application/json", "content-encoding": "zstd",
    "accept": "text/event-stream"})
with urllib.request.urlopen(request, timeout=30) as response:
    text = response.read().decode()
json.dump({"status": response.status, "completed": "response.completed" in text, "text": text},
          open(os.environ["CODEX_SWAP_TEST_RECORD"], "w"))
'''


def jwt(claims: dict[str, Any]) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"e30.{body}.sig"


def account(name: str) -> dict[str, Any]:
    return {"recordId": f"record-{name}", "accountId": f"ws-{name}", "email": f"{name}@example.test",
            "accessToken": jwt({"https://api.openai.com/auth": {"chatgpt_account_id": f"ws-{name}", "chatgpt_user_id": name}}),
            "refreshToken": f"rt-{name}", "expiresAt": 4102444800000, "addedAt": 1, "lastUsed": 1, "enabled": True,
            "workspaces": [{"id": f"ws-{name}", "name": name.upper(), "enabled": True}]}


class Upstream:
    """Fake chatgpt.com/backend-api: per-account behaviour keyed by the bearer token."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        self.limited: set[str] = set()

    async def responses(self, request: web.Request) -> web.StreamResponse:
        token = request.headers["authorization"].removeprefix("Bearer ")
        self.seen.append({"token": token, "account": request.headers.get("chatgpt-account-id"), "body": await request.json()})
        if token in self.limited:
            return web.json_response({"error": {"type": "usage_limit_reached", "message": "limit"}}, status=429,
                                     headers={"retry-after": "120"})
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        for event in ("response.created", "response.output_text.delta", "response.completed"):
            await response.write(f"event: {event}\ndata: {json.dumps({'type': event})}\n\n".encode())
        await response.write_eof()
        return response


@pytest.fixture
def upstream() -> Iterator[tuple[Upstream, str]]:
    fake = Upstream()
    app = web.Application()
    app.router.add_post("/backend-api/codex/responses", fake.responses)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield fake, f"http://127.0.0.1:{port}/backend-api"
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.run_until_complete(runner.cleanup())
    loop.close()


@pytest.fixture
def home(temp_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # Everything below runs on the fixture home only.
    assert Path(paths.pool_path()).resolve().is_relative_to(temp_home.resolve())
    assert Path(paths.codex_home()).resolve().is_relative_to(temp_home.resolve())
    a, b = account("a"), account("b")
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": [a, b], "activeIndex": 0,
                                                   "activeIndexByFamily": {"codex": 0, "gpt-5.2": 0}}))
    (temp_home / ".codex" / "auth.json").write_text(json.dumps(
        {"auth_mode": "chatgpt", "tokens": {"access_token": a["accessToken"], "refresh_token": a["refreshToken"],
                                            "id_token": a["accessToken"], "account_id": "ws-a"}}))
    script = tmp_path / "codex-stub"
    script.write_text(f"#!{sys.executable}\n{STUB}")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    record = tmp_path / "record.json"
    monkeypatch.setenv("CODEX_SWAP_REAL_CODEX_BIN", str(script))
    monkeypatch.setenv("CODEX_SWAP_TEST_RECORD", str(record))
    for stream in (sys.stdin, sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True, raising=False)
    return {"a": a, "b": b, "record": record}


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stub Codex is a POSIX script")


def test_a_turn_streams_through_the_router_with_the_selected_account(home, upstream) -> None:
    fake, base = upstream
    assert launcher.launch([], start=partial(start_proxy, upstream_base=base)) == 0
    record = json.loads(home["record"].read_text())
    assert record["status"] == 200 and record["completed"]
    assert [(s["token"], s["account"]) for s in fake.seen] == [(home["a"]["accessToken"], "ws-a")]
    assert fake.seen[0]["body"]["input"] == "hi", "the zstd body reached upstream decoded"


@pytest.mark.parametrize("selector", ["2", "b@example.test"])
def test_a_session_account_serves_this_terminal_and_leaves_the_pool_selection_alone(home, upstream, selector) -> None:
    fake, base = upstream
    before = Path(paths.pool_path()).read_text()
    assert launcher.launch([], account=selector, start=partial(start_proxy, upstream_base=base)) == 0
    record = json.loads(home["record"].read_text())
    assert record["status"] == 200 and record["completed"]
    assert [(s["token"], s["account"]) for s in fake.seen] == [(home["b"]["accessToken"], "ws-b")]
    assert Path(paths.pool_path()).read_text() == before, "no pin, cursor or generation is written"


def test_a_session_account_at_its_limit_fails_closed_instead_of_falling_back(home, upstream) -> None:
    fake, base = upstream
    fake.limited.add(home["b"]["accessToken"])
    assert launcher.launch([], account="2", start=partial(start_proxy, upstream_base=base)) != 0
    assert [s["account"] for s in fake.seen] == ["ws-b"], "never account a"


def test_a_quota_rejection_falls_back_to_the_next_account_within_one_request(home, upstream) -> None:
    fake, base = upstream
    fake.limited.add(home["a"]["accessToken"])
    assert launcher.launch([], start=partial(start_proxy, upstream_base=base)) == 0
    assert json.loads(home["record"].read_text())["completed"]
    assert [s["account"] for s in fake.seen] == ["ws-a", "ws-b"]
    pool = store.read_pool()
    assert pool["accounts"][0].get("rateLimitResetTimes"), "account A is marked rate-limited in the shared pool"
    assert "affinityGeneration" not in pool, "routing never bumps the manual-selection generation"
