"""Token refresh: request, lease, dedupe, persistence and native sync, against a local fake
token endpoint (never auth.openai.com). Upstream interop lives in test_refresh_oracle.py."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from codex_swap.auth import refresh
from codex_swap.pool import lock, paths, store
from codex_swap.pool.record_id import derive_record_id

CLAIM = "https://api.openai.com/auth"
NOW = 1_800_000_000_000
FAR = 4_102_444_800_000  # 2100-01-01


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(payload: Any) -> str:
    return f"eyJhbGciOiJub25lIn0.{b64(json.dumps(payload).encode())}.sig"


def access_token(account_id: str = "acct-1", email: str | None = "one@example.test", **claims: Any) -> str:
    auth: dict[str, Any] = {"chatgpt_account_id": account_id}
    if email:
        auth["email"] = email
    return jwt({CLAIM: auth, **claims})


def token_body(access: str, refresh_token: str | None = "rt-next", expires_in: Any = 3600, **extra: Any) -> dict:
    body = {"access_token": access, "expires_in": expires_in, "token_type": "Bearer", **extra}
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    return body


@dataclass
class Reply:
    status: int = 200
    body: Any = None  # dict -> JSON, str/bytes -> raw
    delay: float = 0.0
    close: bool = False  # drop the connection without answering


@dataclass
class FakeTokenEndpoint:
    """A local /oauth/token that answers per refresh token and records every request."""
    replies: dict[str, Reply] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)
    arrived: threading.Event = field(default_factory=threading.Event)
    gate: threading.Event | None = None  # when set, replies wait for it

    def __post_init__(self) -> None:
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server naming)
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                form = dict(urllib.parse.parse_qsl(raw, keep_blank_values=True))
                owner.requests.append({"path": self.path, "form": form, "raw": raw,
                                       "contentType": self.headers.get("Content-Type")})
                owner.arrived.set()
                reply = owner.replies.get(form.get("refresh_token", ""), Reply(body=token_body(access_token())))
                if owner.gate is not None:
                    owner.gate.wait(30)
                time.sleep(reply.delay)
                if reply.close:
                    self.close_connection = True
                    return
                body = reply.body if reply.body is not None else token_body(access_token())
                data = json.dumps(body).encode() if isinstance(body, dict) else body.encode() if isinstance(body, str) else body
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def count(self, token: str | None = None) -> int:
        return sum(1 for r in self.requests if token is None or r["form"].get("refresh_token") == token)

    def close(self) -> None:
        if self.gate is not None:
            self.gate.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def endpoint() -> Any:
    fake = FakeTokenEndpoint()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def fresh_module_state() -> Any:
    refresh._reset_for_tests()
    yield
    refresh._reset_for_tests()


def row(**fields: Any) -> dict[str, Any]:
    base = {"refreshToken": "rt-1", "accessToken": access_token(), "expiresAt": NOW - 1, "accountId": "acct-1",
            "accountIdSource": "token", "email": "one@example.test", "addedAt": 1, "lastUsed": 1}
    base.update(fields)
    return {key: value for key, value in base.items() if value is not None}


def write_pool(*accounts: dict[str, Any], **extra: Any) -> str:
    path = paths.pool_path()
    store.transaction(lambda _: {"version": 3, "accounts": [dict(a) for a in accounts], "activeIndex": 0, **extra}, path)
    return path


def lease_dir() -> Path:
    return Path(paths.multi_auth_dir()) / "refresh-leases"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- The request --------------------------------------------------------------------------

def test_refresh_request_is_upstreams_form_post(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["rt 1/+"] = Reply(body=token_body(access_token(), "rt-2", id_token="idt"))
    result = refresh._request_refresh("rt 1/+", endpoint.base, NOW)
    assert endpoint.requests == [{
        "path": "/oauth/token", "contentType": "application/x-www-form-urlencoded",
        "form": {"grant_type": "refresh_token", "refresh_token": "rt 1/+", "client_id": "app_EMoamEEZ73f0CkXaXp7hrann"},
        "raw": "grant_type=refresh_token&refresh_token=rt+1%2F%2B&client_id=app_EMoamEEZ73f0CkXaXp7hrann"}]
    assert result == {"type": "success", "access": access_token(), "refresh": "rt-2", "expires": NOW + 3_600_000,
                      "idToken": "idt", "multiAccount": True}


@pytest.mark.parametrize("body, expected", [
    (token_body("at", None), {"type": "success", "access": "at", "refresh": "rt-old", "expires": NOW + 3_600_000, "multiAccount": True}),
    (token_body("at", "  rt-new \n"), {"type": "success", "access": "at", "refresh": "rt-new", "expires": NOW + 3_600_000, "multiAccount": True}),
    (token_body("at", ""), {"type": "failed", "reason": "missing_refresh", "message": "No refresh token in response or input"}),
    (token_body("at", "   "), {"type": "failed", "reason": "missing_refresh", "message": "No refresh token in response or input"}),
    ({**token_body("at"), "refresh_token": None}, {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
    (token_body("", "r"), {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
    (token_body("at", "r", expires_in=0), {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
    (token_body("at", "r", expires_in=1.5), {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
    (token_body("at", "r", expires_in="3600"), {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
    (token_body("at", "r", id_token=None), {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
    ([1], {"type": "failed", "reason": "invalid_response", "message": "Response failed schema validation"}),
])
def test_refresh_response_rules(body: Any, expected: dict) -> None:
    assert refresh.parse_refresh_response(200, json.dumps(body).encode(), " rt-old ", NOW) == expected


def test_error_status_keeps_the_body_for_classification_only() -> None:
    failed = refresh.parse_refresh_response(401, b"\xef\xbb\xbf{\"error\":\"Token has been invalidated\"}", "rt", NOW)
    assert failed == {"type": "failed", "reason": "http_error", "statusCode": 401,
                      "message": "{\"error\":\"Token has been invalidated\"}"}
    assert refresh.parse_refresh_response(500, b"", "rt", NOW) == {"type": "failed", "reason": "http_error", "statusCode": 500}
    assert refresh.parse_refresh_response(200, b"not json", "rt", NOW)["reason"] == "network_error"


def test_unreachable_endpoint_is_a_network_error(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["rt-drop"] = Reply(close=True)
    assert refresh._request_refresh("rt-drop", endpoint.base, NOW) == {
        "type": "failed", "reason": "network_error", "message": "fetch failed"}
    closed = FakeTokenEndpoint()
    closed.close()
    assert refresh._request_refresh("rt", closed.base, NOW)["reason"] == "network_error"


def test_slow_endpoint_times_out(endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refresh, "REFRESH_TIMEOUT_S", 0.3)
    endpoint.replies["rt-slow"] = Reply(delay=1.0)
    assert refresh._request_refresh("rt-slow", endpoint.base, NOW) == {
        "type": "failed", "reason": "unknown", "message": "Refresh timeout after 300ms"}


@pytest.mark.parametrize("message, invalidated", [
    ("Your authentication token has been invalidated. Please try signing in again.", True),
    ('{"error":{"message":"Encountered invalidated oauth token for user","code":"token_invalidated"}}', True),
    ("OAUTH TOKEN HAS BEEN INVALIDATED", True),
    ('{"error":"invalid_grant","error_description":"Refresh token has been revoked"}', False),
    ('{"error":{"code":"refresh_token_reused","message":"Your refresh token has already been used"}}', False),
    ("token was invalidated", False),
    (None, False),
])
def test_invalidation_phrases(message: str | None, invalidated: bool) -> None:
    assert refresh.is_invalidation(message) is invalidated


# --- The lease ----------------------------------------------------------------------------

def test_leader_publishes_its_result_and_releases_the_lock(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["rt-1"] = Reply(body=token_body(access_token(), "rt-2"))
    result = refresh._refresh_with_lease("rt-1", endpoint.base, NOW)
    files = sorted(os.listdir(lease_dir()))
    assert files == [f"{sha('rt-1')}.result.json"]
    published = json.loads((lease_dir() / files[0]).read_text())
    assert published["tokenHash"] == sha("rt-1") and published["result"] == result
    assert abs(published["createdAt"] - time.time() * 1000) < 5_000
    assert (lease_dir() / files[0]).read_text().endswith("}\n")
    if os.name != "nt":
        assert os.stat(lease_dir()).st_mode & 0o777 == 0o700
        assert os.stat(lease_dir() / files[0]).st_mode & 0o777 == 0o600
    # A second caller with the same (now spent) token follows the published result.
    assert refresh._refresh_with_lease("rt-1", endpoint.base, NOW) == result
    assert endpoint.count() == 1


def test_a_failed_refresh_publishes_nothing_and_releases_the_lock(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["rt-1"] = Reply(status=400, body={"error": "invalid_grant"})
    assert refresh._refresh_with_lease("rt-1", endpoint.base, NOW)["reason"] == "http_error"
    assert os.listdir(lease_dir()) == []
    refresh._refresh_with_lease("rt-1", endpoint.base, NOW)
    assert endpoint.count() == 2  # The next caller becomes the leader and retries at once.


def test_the_lock_payload_is_upstreams(endpoint: FakeTokenEndpoint) -> None:
    endpoint.gate = threading.Event()
    worker = threading.Thread(target=refresh._refresh_with_lease, args=("rt-1", endpoint.base, NOW))
    worker.start()
    assert endpoint.arrived.wait(10)
    payload = json.loads((lease_dir() / f"{sha('rt-1')}.lock").read_text())
    endpoint.gate.set()
    worker.join(10)
    assert set(payload) == {"tokenHash", "pid", "acquiredAt", "expiresAt", "nonce"}
    assert payload["tokenHash"] == sha("rt-1") and payload["pid"] == os.getpid()
    assert payload["expiresAt"] - payload["acquiredAt"] == 30_000 and len(payload["nonce"]) == 36


def test_a_lock_that_changed_hands_is_not_removed(endpoint: FakeTokenEndpoint) -> None:
    settings = refresh._LeaseSettings.from_environment()
    role, nonce = refresh._acquire("rt-1", settings)
    assert role == "owner"
    lock_file = lease_dir() / f"{sha('rt-1')}.lock"
    other = {"tokenHash": sha("rt-1"), "pid": 1, "acquiredAt": 1, "expiresAt": 2, "nonce": "someone-else"}
    lock_file.write_text(json.dumps(other))
    refresh._release(settings, sha("rt-1"), nonce, {"type": "failed", "reason": "network_error"})
    assert json.loads(lock_file.read_text()) == other
    lock_file.write_text(json.dumps({**other, "nonce": ""}))  # A pre-nonce lock: best-effort cleanup.
    refresh._release(settings, sha("rt-1"), "x" * 36, None)
    assert not lock_file.exists()


def test_an_unpublishable_success_keeps_the_lock(endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> None:
        raise OSError("disk full")
    monkeypatch.setattr(refresh, "_write_result", broken)
    result = refresh._refresh_with_lease("rt-1", endpoint.base, NOW)
    assert result["type"] == "success"
    assert (lease_dir() / f"{sha('rt-1')}.lock").exists()  # The token is spent: never re-spend it.


def test_lease_waits_are_bounded_and_never_steal(endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_AUTH_REFRESH_LEASE_WAIT_MS", "400")
    monkeypatch.setenv("CODEX_AUTH_REFRESH_LEASE_POLL_MS", "10")  # clamped to 50
    lease_dir().mkdir(parents=True)
    dead = {"tokenHash": sha("rt-1"), "pid": 999_999_999, "acquiredAt": 1, "expiresAt": 2, "nonce": "dead"}
    (lease_dir() / f"{sha('rt-1')}.lock").write_text(json.dumps(dead) + "\n")
    started = time.monotonic()
    assert refresh._refresh_with_lease("rt-1", endpoint.base, NOW) == {
        "type": "failed", "reason": "coordination_error", "message": "Refresh blocked by lease coordination."}
    assert 0.35 < time.monotonic() - started < 15  # generous: slow CI runners
    assert endpoint.count() == 0 and json.loads((lease_dir() / f"{sha('rt-1')}.lock").read_text()) == dead


def test_lease_settings_follow_upstream_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    defaults = refresh._LeaseSettings.from_environment()
    assert (defaults.ttl_ms, defaults.wait_ms, defaults.poll_ms, defaults.result_ttl_ms) == (30_000, 35_000, 150, 20_000)
    assert defaults.directory == os.path.join(paths.multi_auth_dir(), "refresh-leases")
    for name, value in {"DIR": f"  {tmp_path}  ", "TTL_MS": "5", "WAIT_MS": " -3x", "POLL_MS": "77.9",
                        "RESULT_TTL_MS": "abc"}.items():
        monkeypatch.setenv(f"CODEX_AUTH_REFRESH_LEASE_{name}", value)
    custom = refresh._LeaseSettings.from_environment()
    assert (custom.directory, custom.ttl_ms, custom.wait_ms, custom.poll_ms, custom.result_ttl_ms) == (
        str(tmp_path), 1_000, 0, 77, 20_000)


@pytest.mark.parametrize("age_ms, used", [(5_000, True), (21_000, False)])
def test_published_results_live_twenty_seconds(endpoint: FakeTokenEndpoint, age_ms: int, used: bool) -> None:
    lease_dir().mkdir(parents=True)
    published = {"type": "success", "access": "at-pub", "refresh": "rt-pub", "expires": FAR, "multiAccount": True}
    result_file = lease_dir() / f"{sha('rt-1')}.result.json"
    result_file.write_text(json.dumps({"tokenHash": sha("rt-1"), "createdAt": time.time() * 1000 - age_ms,
                                       "result": published}))
    result = refresh._refresh_with_lease("rt-1", endpoint.base, NOW)
    assert (result == published) is used
    assert endpoint.count() == (0 if used else 1)


@pytest.mark.parametrize("payload", [
    {"tokenHash": "other", "createdAt": 0, "result": {}},
    {"tokenHash": "", "result": {"type": "success", "access": "a", "refresh": "r", "expires": 1}},
    {"result": {"type": "success", "access": "a", "refresh": "r", "expires": 1.5}},
    {"result": {"type": "success", "access": "a", "refresh": "r", "expires": 1, "idToken": None}},
    {"result": {"type": "success", "access": "", "refresh": "r", "expires": 1}},
    {"result": {"type": "failed", "reason": "nope"}},
    "not an object",
])
def test_malformed_results_are_ignored(endpoint: FakeTokenEndpoint, payload: Any) -> None:
    lease_dir().mkdir(parents=True)
    if isinstance(payload, dict):
        payload = {"tokenHash": sha("rt-1"), "createdAt": time.time() * 1000, **payload}
        if payload["tokenHash"] == "other":
            payload["result"] = {"type": "success", "access": "a", "refresh": "r", "expires": 1}
    (lease_dir() / f"{sha('rt-1')}.result.json").write_text(json.dumps(payload))
    assert refresh._refresh_with_lease("rt-1", endpoint.base, NOW)["type"] == "success"
    assert endpoint.count() == 1


def test_parallel_callers_share_one_request(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["rt-1"] = Reply(body=token_body(access_token(), "rt-2"), delay=0.3)
    results: list[dict] = []
    threads = [threading.Thread(target=lambda: results.append(refresh._refresh("rt-1", endpoint.base, NOW)))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert endpoint.count() == 1 and len(results) == 8 and all(r == results[0] for r in results)
    # The spent token now maps to its successor in this process, even with the lease file gone.
    for name in os.listdir(lease_dir()):
        os.unlink(lease_dir() / name)
    assert refresh._refresh("rt-1", endpoint.base, NOW) == results[0]
    assert endpoint.count() == 1


# --- ensure_fresh: persistence ------------------------------------------------------------

def test_a_usable_token_is_returned_without_any_request(endpoint: FakeTokenEndpoint) -> None:
    account = row(expiresAt=NOW + 61_000)
    assert refresh.ensure_fresh(account, auth_base=endpoint.base, now_ms=NOW) is account
    assert endpoint.count() == 0
    # Within the 60 s skew, or without an access token, it refreshes (no pool: nothing saved).
    assert refresh.ensure_fresh(row(expiresAt=NOW + 60_000), auth_base=endpoint.base, now_ms=NOW)["refreshToken"] == "rt-next"
    assert refresh.ensure_fresh(row(refreshToken="rt-9", accessToken=" ", expiresAt=FAR), auth_base=endpoint.base,
                                now_ms=NOW)["refreshToken"] == "rt-next"
    assert endpoint.count() == 2 and store.read_pool() is None


def test_rotation_is_persisted_and_returned(endpoint: FakeTokenEndpoint) -> None:
    new_access = access_token("acct-1", "One@Example.test")
    endpoint.replies["rt-1"] = Reply(body=token_body(new_access, "rt-2"))
    legacy = row(enabled=True, authInvalidatedAt=5, authInvalidationErrorCode="token_invalidated",
                 coolingDownUntil=NOW + 9_000, cooldownReason="auth-failure")
    path = write_pool(legacy, row(refreshToken="rt-other", accountId="acct-2", email="two@example.test"))
    fresh = refresh.ensure_fresh(store.read_pool(path)["accounts"][0], auth_base=endpoint.base, now_ms=NOW)
    saved = store.read_pool(path)["accounts"][0]
    assert fresh == saved
    assert saved == {"refreshToken": "rt-2", "accessToken": new_access, "expiresAt": NOW + 3_600_000,
                     "accountId": "acct-1", "accountIdSource": "token", "email": "one@example.test", "addedAt": 1,
                     "lastUsed": 1, "recordId": derive_record_id(legacy)}
    assert endpoint.count() == 1


def test_a_live_non_auth_cooldown_survives_rotation(endpoint: FakeTokenEndpoint) -> None:
    path = write_pool(row(coolingDownUntil=NOW + 9_000, cooldownReason="rate-limit"))
    fresh = refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    assert (fresh["coolingDownUntil"], fresh["cooldownReason"]) == (NOW + 9_000, "rate-limit")
    assert store.read_pool(path)["accounts"][0]["cooldownReason"] == "rate-limit"


def test_a_stale_snapshot_uses_the_saved_newer_credential(endpoint: FakeTokenEndpoint) -> None:
    path = write_pool(row(refreshToken="rt-2", accessToken=access_token(), expiresAt=FAR))
    fresh = refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    assert fresh["refreshToken"] == "rt-2" and endpoint.count() == 0
    assert store.read_pool(path)["accounts"][0]["refreshToken"] == "rt-2"


def test_a_row_replaced_during_the_refresh_is_not_overwritten(endpoint: FakeTokenEndpoint) -> None:
    path = write_pool(row())
    endpoint.gate = threading.Event()
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW))
        except refresh.RefreshError as error:
            outcome.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    assert endpoint.arrived.wait(10)
    store.transaction(lambda pool: {**pool, "accounts": [row(refreshToken="rt-relogin", expiresAt=FAR)]}, path)
    endpoint.gate.set()
    worker.join(10)
    assert outcome[0]["refreshToken"] == "rt-relogin"
    assert store.read_pool(path)["accounts"][0]["refreshToken"] == "rt-relogin"


def test_disabled_accounts_are_never_refreshed(endpoint: FakeTokenEndpoint) -> None:
    write_pool(row(enabled=False))
    with pytest.raises(refresh.RefreshError, match="disabled") as caught:
        refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    assert not caught.value.invalidated and endpoint.count() == 0


def test_a_row_disabled_mid_refresh_keeps_the_new_token_but_is_not_used(endpoint: FakeTokenEndpoint) -> None:
    path = write_pool(row())
    endpoint.gate = threading.Event()
    errors: list[Exception] = []

    def run() -> None:
        try:
            refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
        except refresh.RefreshError as error:
            errors.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    assert endpoint.arrived.wait(10)
    store.transaction(lambda pool: {**pool, "accounts": [{**pool["accounts"][0], "enabled": False}]}, path)
    endpoint.gate.set()
    worker.join(10)
    assert errors and "disabled" in str(errors[0])
    saved = store.read_pool(path)["accounts"][0]
    assert saved["refreshToken"] == "rt-next" and saved["enabled"] is False


@pytest.mark.parametrize("reply, invalidated, cooldown", [
    (Reply(status=401, body={"error": {"message": "Your authentication token has been invalidated."}}), True, 300_000),
    (Reply(status=400, body={"error": "invalid_grant", "error_description": "Refresh token reused"}), False, 30_000),
    (Reply(status=500, body="upstream exploded"), False, 30_000),
    (Reply(close=True), False, 30_000),
    (Reply(body="{not json"), False, 30_000),
    (Reply(body={"access_token": "at"}), False, 30_000),
])
def test_failures_cool_down_and_only_revocations_invalidate(endpoint: FakeTokenEndpoint, reply: Reply,
                                                            invalidated: bool, cooldown: int) -> None:
    endpoint.replies["rt-1"] = reply
    path = write_pool(row(), row(refreshToken="rt-2", accountId="acct-2", email="two@example.test"))
    with pytest.raises(refresh.RefreshError) as caught:
        refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    assert caught.value.invalidated is invalidated
    assert "rt-1" not in str(caught.value) and "{" not in str(caught.value)
    saved = store.read_pool(path)["accounts"]
    expected = {**row(), "coolingDownUntil": NOW + cooldown, "cooldownReason": "auth-failure"}
    if invalidated:
        expected.update(authInvalidatedAt=NOW, authInvalidationErrorCode="token_invalidated")
    assert saved[0] == expected and saved[1] == row(refreshToken="rt-2", accountId="acct-2", email="two@example.test")


def test_auth_cooldowns_only_extend(endpoint: FakeTokenEndpoint) -> None:
    endpoint.replies["rt-1"] = Reply(status=400, body={"error": "invalid_grant"})
    path = write_pool(row(coolingDownUntil=NOW + 120_000, cooldownReason="network-error"))
    with pytest.raises(refresh.RefreshError):
        refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    assert store.read_pool(path)["accounts"][0]["cooldownReason"] == "network-error"


def test_a_blocked_lease_writes_nothing(endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_AUTH_REFRESH_LEASE_WAIT_MS", "0")
    path = write_pool(row())
    before = Path(path).read_text()
    lease_dir().mkdir(parents=True)
    (lease_dir() / f"{sha('rt-1')}.lock").write_text("{}")
    with pytest.raises(refresh.RefreshError, match="Another process") as caught:
        refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    assert not caught.value.invalidated and Path(path).read_text() == before and endpoint.count() == 0


# --- ensure_fresh: a pool that cannot take the write --------------------------------------

def test_a_locked_pool_journals_the_rotation(endpoint: FakeTokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refresh, "_LOCK_TIMEOUT_S", 0.3)
    endpoint.replies["rt-1"] = Reply(body=token_body(access_token(), "rt-2"))
    legacy = row()
    path = write_pool(legacy)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with lock.file_lock(path):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    try:
        fresh = refresh.ensure_fresh(row(), auth_base=endpoint.base, now_ms=NOW)
    finally:
        release.set()
        holder.join(5)
    assert fresh["refreshToken"] == "rt-2"
    journal = json.loads(Path(store.pending_auth_path(path)).read_text())
    assert journal == {"version": 1, "entries": [{
        "prior": sha("rt-1"), "recordId": derive_record_id(legacy), "refreshToken": "rt-2",
        "accessToken": access_token(), "expiresAt": NOW + 3_600_000, "at": NOW}]}
    assert store.read_pool(path)["accounts"][0]["refreshToken"] == "rt-2"  # Every load applies it.


def test_an_unreadable_pool_journals_the_rotation(endpoint: FakeTokenEndpoint) -> None:
    path = write_pool(row())
    endpoint.replies["rt-1"] = Reply(body=token_body(access_token(), "rt-2"))
    account = store.read_pool(path)["accounts"][0]
    Path(path).write_text("{torn")
    assert refresh.ensure_fresh(account, auth_base=endpoint.base, now_ms=NOW)["refreshToken"] == "rt-2"
    assert json.loads(Path(store.pending_auth_path(path)).read_text())["entries"][0]["refreshToken"] == "rt-2"
    assert Path(path).read_text() == "{torn"


def pending_auth(prior: str = "rt-1", new: str = "rt-2", at: int = NOW, record_id: str | None = "record:x") -> dict:
    return {"prior_refresh_token": prior, "refresh_token": new, "access_token": f"at-{new}", "expires_at": FAR,
            "at": at, "record_id": record_id}


def test_pending_auth_chains_and_replaces(temp_home: Path) -> None:
    path = paths.pool_path()
    refresh.record_pending_auth(path, **pending_auth("rt-1", "rt-2", record_id=None))
    refresh.record_pending_auth(path, **pending_auth("rt-2", "rt-3", at=NOW + 1, record_id="record:y"))
    entries = json.loads(Path(store.pending_auth_path(path)).read_text())["entries"]
    assert entries == [
        {"prior": sha("rt-1"), "refreshToken": "rt-3", "accessToken": "at-rt-3", "expiresAt": FAR, "at": NOW + 1,
         "recordId": "record:y"},
        {"prior": sha("rt-2"), "recordId": "record:y", "refreshToken": "rt-3", "accessToken": "at-rt-3",
         "expiresAt": FAR, "at": NOW + 1}]
    assert list(entries[0]) == ["prior", "refreshToken", "accessToken", "expiresAt", "at", "recordId"]


def test_pending_auth_is_capped_without_dropping_the_new_entry(temp_home: Path) -> None:
    path = paths.pool_path()
    old = [{"prior": sha(f"old-{i}"), "refreshToken": f"n-{i}", "accessToken": "a", "expiresAt": 1, "at": 1000 - i}
           for i in range(1000)]
    Path(store.pending_auth_path(path)).write_text(json.dumps({"version": 1, "entries": old}))
    refresh.record_pending_auth(path, **pending_auth(at=0))
    entries = json.loads(Path(store.pending_auth_path(path)).read_text())["entries"]
    assert len(entries) == 1000 and entries[-1]["prior"] == sha("rt-1")
    assert {e["refreshToken"] for e in entries[:-1]} == {f"n-{i}" for i in range(999)}  # oldest `at` dropped


@pytest.mark.parametrize("content", ["{torn", '{"version":2,"entries":[]}', '{"version":1,"entries":[{"prior":"x"}]}',
                                     '{"version":true,"entries":[]}'])
def test_pending_auth_never_replaces_an_unreadable_journal(temp_home: Path, content: str) -> None:
    path = paths.pool_path()
    Path(store.pending_auth_path(path)).write_text(content)
    with pytest.raises(ValueError):
        refresh.record_pending_auth(path, **pending_auth())
    assert Path(store.pending_auth_path(path)).read_text() == content


def test_pending_auth_is_refused_after_a_reset(temp_home: Path) -> None:
    path = paths.pool_path()
    Path(store.reset_marker_path(path)).write_text("")
    with pytest.raises(ValueError, match="reset"):
        refresh.record_pending_auth(path, **pending_auth())
    assert not os.path.exists(store.pending_auth_path(path))


# --- Native login sync --------------------------------------------------------------------

def native_access(iat: int, account_id: str = "acct-1", email: str = "one@example.test", exp: int = FAR // 1000) -> str:
    return access_token(account_id, email, iat=iat, exp=exp)


def write_auth_json(access: str, refresh_token: str = "rt-native", id_token: str | None = None) -> Path:
    tokens: dict[str, Any] = {"access_token": access, "refresh_token": refresh_token}
    if id_token:
        tokens["id_token"] = id_token
    target = Path(paths.codex_home()) / "auth.json"
    target.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": tokens}))
    return target


def test_native_sync_adopts_a_newer_login_once(temp_home: Path) -> None:
    path = write_pool(row(accessToken=native_access(100), cooldownReason="auth-failure", coolingDownUntil=FAR,
                          authInvalidatedAt=5, authInvalidationErrorCode="token_invalidated"))
    write_auth_json(native_access(200))
    assert refresh.sync_native_login() is True
    saved = store.read_pool(path)["accounts"][0]
    assert (saved["accessToken"], saved["refreshToken"], saved["expiresAt"]) == (native_access(200), "rt-native", FAR)
    assert not {"cooldownReason", "coolingDownUntil", "authInvalidatedAt"} & set(saved)
    assert refresh.sync_native_login() is False


def test_native_sync_is_cached_until_a_file_changes(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_pool(row(accessToken=native_access(300)))
    write_auth_json(native_access(200))
    assert refresh.sync_native_login() is False
    reads: list[str] = []
    real = refresh._adopt_native
    monkeypatch.setattr(refresh, "_adopt_native", lambda *a: reads.append("read") or real(*a))
    assert refresh.sync_native_login() is False and reads == []
    store.transaction(lambda pool: {**pool, "accounts": [row(accessToken=native_access(100))]}, path)
    assert refresh.sync_native_login() is True and reads == ["read"]


def test_native_sync_honors_an_explicit_codex_home_and_auth_path(temp_home: Path, monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    path = write_pool(row(accessToken=native_access(100)))
    other = tmp_path / "other-codex"
    other.mkdir()
    (other / "auth.json").write_text(json.dumps({"tokens": {"access_token": native_access(200), "refresh_token": "rt-o"}}))
    assert refresh.sync_native_login(codex_home=str(other)) is True
    monkeypatch.setenv("CODEX_CLI_AUTH_PATH", str(other / "auth.json"))
    assert refresh._auth_json_path(None) == str(other / "auth.json")
    assert store.read_pool(path)["accounts"][0]["refreshToken"] == "rt-o"
