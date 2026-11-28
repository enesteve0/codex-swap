"""Sign-in end to end against a fake OAuth server and a fake browser (no real network or browser)."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import pytest

from codex_swap import model
from codex_swap.auth import sign_in
from codex_swap.auth import oauth
from codex_swap.backend import BackendError
from codex_swap.model import AccountRef
from codex_swap.pool import paths, store
from codex_swap.pool.record_id import derive_record_id
from codex_swap.pool.schema import MODEL_FAMILIES

CLAIM = "https://api.openai.com/auth"


@pytest.fixture(autouse=True)
def no_ambient_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_AUTH_ACCOUNT_ID", raising=False)


def jwt(payload: dict) -> str:
    return "eyJhbGciOiJub25lIn0." + base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode() + ".sig"


def token_body(account_id: str, email: str, refresh: str = "rt-new", orgs: list | None = None) -> dict:
    auth = {"chatgpt_account_id": account_id, **({"organizations": orgs} if orgs else {})}
    return {"access_token": jwt({CLAIM: auth}), "refresh_token": refresh, "expires_in": 3600,
            "id_token": jwt({"email": email}), "token_type": "Bearer"}


class FakeOpenAI:
    """The token endpoint and /wham/accounts/check on 127.0.0.1, recording each request and
    whether the pool lock could be taken while it was being answered."""

    def __init__(self) -> None:
        self.token = (200, token_body("acct-n", "N@Example.test"))
        self.accounts: tuple[int, Any] = (200, {"accounts": [{"id": "acct-n"}]})
        self.requests: list[dict] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self, status: int, body: Any) -> None:
                lock_free = True
                try:
                    store.transaction(lambda pool: None, timeout=1)
                except Exception:
                    lock_free = False
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                fake.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                      "body": data, "lock_free": lock_free})
                payload = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:  # noqa: N802
                self._answer(*fake.token) if self.path == "/oauth/token" else self._answer(404, "{}")

            def do_GET(self) -> None:  # noqa: N802
                self._answer(*fake.accounts) if self.path == "/backend-api/wham/accounts/check" else self._answer(404, "{}")

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def of(self, path: str) -> list[dict]:
        return [r for r in self.requests if r["path"] == path]


@pytest.fixture
def fake() -> Any:
    server = FakeOpenAI()
    yield server
    server.server.shutdown()
    server.server.server_close()


def query(url: str) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


def get(url: str) -> tuple[int, dict, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


class Browser:
    """Records the authorize URL and, if asked, follows the redirect to the callback with each state."""

    def __init__(self, states: tuple[str, ...] = ("right",), code: str = "ac_browser", opens: bool = True) -> None:
        self.states, self.code, self.opens = states, code, opens
        self.urls: list[str] = []
        self.statuses: list[int] = []

    def __call__(self, url: str) -> bool:
        self.urls.append(url)
        params = query(url)
        port = urllib.parse.urlsplit(params["redirect_uri"]).port
        for which in self.states:
            state = params["state"] if which == "right" else "not-this-attempt"
            self.statuses.append(get(f"http://127.0.0.1:{port}/auth/callback?code={self.code}&state={state}")[0])
        return self.opens

    def redirect(self, code: str = "ac_pasted") -> str:
        params = query(self.urls[-1])
        return f"{params['redirect_uri']}?code={code}&state={params['state']}"


class Terminal:
    """Scripted answers for `prompt` (strings, callables of the prompt text, or exceptions) and the emitted lines."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.lines: list[str] = []

    def prompt(self, text: str) -> str:
        self.prompts.append(text)
        assert self.answers, f"unexpected prompt: {text}"
        answer = self.answers.pop(0)
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer
        return answer(self) if callable(answer) else answer

    def emit(self, line: str) -> None:
        self.lines.append(line)

    def link(self) -> str:
        return next(line for line in reversed(self.lines) if line.startswith("http"))


def pasted(code: str = "ac_pasted", state: str | None = None) -> Callable[[Terminal], str]:
    def answer(terminal: Terminal) -> str:
        params = query(terminal.link())
        return f"{params['redirect_uri']}?code={code}&state={state or params['state']}"
    return answer


def run(fake: FakeOpenAI, terminal: Terminal, browser: Callable[[str], bool] | None = None, **options: Any) -> str:
    options = {"callback_port": 0, "timeout_s": 10, **options}
    return sign_in(prompt=terminal.prompt, emit=terminal.emit, open_browser=browser or Browser(), auth_base=fake.base,
                   chatgpt_base=fake.base + "/backend-api", **options)


def account(token: str, account_id: str, email: str, **fields: Any) -> dict:
    return {"accountId": account_id, "accountIdSource": "token", "email": email, "refreshToken": token,
            "accessToken": "old-" + token, "expiresAt": 1, "addedAt": 100, "lastUsed": 200, **fields}


def save(pool: dict) -> bytes:
    store.transaction(lambda _: pool)
    return Path(paths.pool_path()).read_bytes()


def pool_bytes() -> bytes | None:
    path = Path(paths.pool_path())
    return path.read_bytes() if path.exists() else None


SELECTION = {"activeIndex": 1, "activeIndexByFamily": {family: index % 2 for index, family in enumerate(MODEL_FAMILIES)},
             "pinnedAccountIndex": 1, "affinityGeneration": 9}


def two_accounts(**b_fields: Any) -> dict:
    return {"version": 3, "accounts": [account("rt-a", "acct-a", "a@example.test"),
                                       account("rt-b", "acct-b", "b@example.test", **b_fields)], **SELECTION}


# --- Adding an account ---------------------------------------------------------------------

def test_browser_sign_in_adds_an_account_without_holding_the_lock(fake: FakeOpenAI, temp_home: Path) -> None:
    browser = Browser(states=("wrong", "right"))
    terminal = Terminal("1")
    assert run(fake, terminal, browser) == "Account added."
    assert browser.statuses == [400, 200]
    params = query(browser.urls[0])
    assert "prompt" not in params  # An empty pool needs no forced login screen.
    assert params["code_challenge_method"] == "S256" and params["redirect_uri"].startswith("http://localhost:")
    [exchange] = fake.of("/oauth/token")
    form = dict(urllib.parse.parse_qsl(exchange["body"]))
    assert form["grant_type"] == "authorization_code" and form["code"] == "ac_browser"
    assert form["client_id"] == params["client_id"] == oauth.CLIENT_ID and form["redirect_uri"] == params["redirect_uri"]
    digest = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert digest == params["code_challenge"]
    [check] = fake.of("/backend-api/wham/accounts/check")
    assert check["headers"]["authorization"] == "Bearer " + jwt({CLAIM: {"chatgpt_account_id": "acct-n"}})
    assert all(r["lock_free"] for r in fake.requests)  # The pool lock is never held across network calls.
    written = store.read_pool()
    [row] = written["accounts"]
    assert (row["accountId"], row["email"], row["refreshToken"], row["enabled"]) == ("acct-n", "n@example.test", "rt-new", True)
    assert row["recordId"] == derive_record_id(row) and row["addedAt"] == row["lastUsed"]
    assert written["activeIndex"] == 0 and set(written["activeIndexByFamily"].values()) == {0}
    assert "affinityGeneration" not in written and "pinnedAccountIndex" not in written
    assert not (temp_home / ".codex" / "auth.json").exists()


def test_adding_and_updating_keep_the_routers_selection(fake: FakeOpenAI) -> None:
    save(two_accounts())
    browser = Browser()
    assert run(fake, Terminal("1"), browser) == "Account added."
    assert query(browser.urls[0])["prompt"] == "login"
    written = store.read_pool()
    assert [a["accountId"] for a in written["accounts"]] == ["acct-a", "acct-b", "acct-n"]
    assert {k: written[k] for k in SELECTION} == SELECTION  # The generation is not bumped either.
    fake.token = (200, token_body("acct-a", "a@example.test", refresh="rt-a2"))
    assert run(fake, Terminal("")) == "Existing saved login updated."
    written = store.read_pool()
    assert written["accounts"][0]["refreshToken"] == "rt-a2" and len(written["accounts"]) == 3
    assert {k: written[k] for k in SELECTION} == SELECTION


def test_manual_paste_accepts_the_redirect_url_or_code_and_state(fake: FakeOpenAI) -> None:
    assert run(fake, Terminal("2", pasted("ac_manual"))) == "Account added."
    assert dict(urllib.parse.parse_qsl(fake.of("/oauth/token")[-1]["body"]))["code"] == "ac_manual"
    fake.token = (200, token_body("acct-q", "q@example.test", refresh="rt-q"))
    assert run(fake, Terminal("2", lambda t: f"ac_short#{query(t.link())['state']}")) == "Account added."
    assert dict(urllib.parse.parse_qsl(fake.of("/oauth/token")[-1]["body"]))["code"] == "ac_short"


@pytest.mark.parametrize(("answer", "message"), [
    (pasted(state="from-another-attempt"), "different sign-in attempt"),
    ("ac_code_without_state", "missing the code or state"),
])
def test_a_paste_that_does_not_belong_to_this_attempt_saves_nothing(fake: FakeOpenAI, answer: Any, message: str) -> None:
    before = save(two_accounts())
    with pytest.raises(BackendError, match=message):
        run(fake, Terminal("2", answer))
    assert fake.requests == [] and pool_bytes() == before


def test_a_busy_callback_port_falls_back_to_paste(fake: FakeOpenAI) -> None:
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        browser = Browser(states=())
        terminal = Terminal("1", lambda _: browser.redirect())
        assert run(fake, terminal, browser, callback_port=port) == "Account added."
    assert any("unavailable" in line for line in terminal.lines)
    assert query(browser.urls[0])["redirect_uri"] == f"http://localhost:{port}/auth/callback"


def test_no_callback_before_the_timeout_falls_back_to_paste(fake: FakeOpenAI) -> None:
    browser = Browser(states=())
    terminal = Terminal("1", lambda _: browser.redirect("ac_late"))
    assert run(fake, terminal, browser, timeout_s=0.2) == "Account added."
    assert "No callback received." in terminal.lines


def test_a_browser_that_cannot_open_shows_the_link(fake: FakeOpenAI) -> None:
    browser = Browser(opens=False)
    terminal = Terminal("1")
    assert run(fake, terminal, browser) == "Account added."
    assert terminal.link() == browser.urls[0]


PICKER = token_body("acct-m", "m@example.test", orgs=[{"id": "ws-1", "name": "Alpha"}, {"id": "ws-2", "name": "Beta"}])


@pytest.mark.parametrize("answers", [
    ("3",), ("q",), (EOFError,), (KeyboardInterrupt,), ("\x1b",), ("2", "q"), ("2", EOFError), ("2", ""),
    ("2", pasted(), "q"), ("2", pasted(), EOFError),
], ids=["back", "q", "eof", "ctrl-c", "esc", "paste-q", "paste-eof", "paste-empty", "picker-q", "picker-eof"])
def test_cancelling_leaves_the_pool_untouched(fake: FakeOpenAI, answers: tuple) -> None:
    fake.token = (200, PICKER)
    before = save(two_accounts())
    terminal = Terminal(*answers)
    assert run(fake, terminal) == "Sign-in cancelled."
    assert pool_bytes() == before and not terminal.answers
    assert len(fake.of("/oauth/token")) == (1 if len(answers) == 3 else 0)


def test_the_workspace_picker_binds_the_chosen_workspace(fake: FakeOpenAI) -> None:
    fake.token = (200, PICKER)
    fake.accounts = (200, {"accounts": [{"id": "ws-2"}]})
    terminal = Terminal("2", pasted(), "7", "3")
    assert run(fake, terminal) == "Account added."
    assert "  3. Beta [id:ws-2]" in terminal.lines and "Enter a number from 1 to 3." in terminal.lines
    [row] = store.read_pool()["accounts"]
    assert (row["accountId"], row["accountIdSource"], row["accountLabel"]) == ("ws-2", "manual", "Beta [id:ws-2]")


# --- Signing in again to one saved entry ---------------------------------------------------

def test_targeted_relogin_refreshes_only_that_entry_and_keeps_it_disabled(fake: FakeOpenAI) -> None:
    save(two_accounts(enabled=False, authInvalidatedAt=5, authInvalidationErrorCode="token_invalidated",
                      coolingDownUntil=9e12, cooldownReason="auth-failure"))
    before = store.read_pool()
    target = model.ref(before["accounts"][1])
    fake.token = (200, token_body("acct-b", "B@example.test", refresh="rt-b2"))
    terminal = Terminal("1")
    assert sign_in(target, prompt=terminal.prompt, emit=terminal.emit, open_browser=Browser(), auth_base=fake.base,
                   chatgpt_base=fake.base + "/backend-api", callback_port=0) == "Saved login refreshed."
    after = store.read_pool()
    entry = after["accounts"][1]
    assert entry["refreshToken"] == "rt-b2" and entry["enabled"] is False and entry["coolingDownUntil"] == 9e12
    assert "authInvalidatedAt" not in entry and "authInvalidationErrorCode" not in entry
    assert after["accounts"][0] == before["accounts"][0]
    assert {k: after[k] for k in SELECTION} == SELECTION
    assert fake.of("/backend-api/wham/accounts/check") == []  # A targeted re-login is identity-checked instead.
    assert all(r["lock_free"] for r in fake.requests)
    assert any("still disabled" in line for line in terminal.lines)


@pytest.mark.parametrize("signed_in_as", [("acct-z", "b@example.test"), ("acct-a", "a@example.test")])
def test_targeted_relogin_as_someone_else_saves_nothing(fake: FakeOpenAI, signed_in_as: tuple[str, str]) -> None:
    before = save(two_accounts())
    target = model.ref(store.read_pool()["accounts"][1])
    fake.token = (200, token_body(*signed_in_as))
    with pytest.raises(BackendError, match="does not match the selected saved entry"):
        sign_in(target, prompt=Terminal("1").prompt, emit=lambda _: None, open_browser=Browser(), auth_base=fake.base,
                chatgpt_base=fake.base + "/backend-api", callback_port=0)
    assert pool_bytes() == before


def test_a_target_that_changed_is_refused_before_sign_in(fake: FakeOpenAI) -> None:
    save(two_accounts())
    terminal = Terminal()
    for stale in (AccountRef("record:gone", "acct-a"), model.ref({**store.read_pool()["accounts"][0], "accountId": "acct-x"})):
        with pytest.raises(BackendError, match="changed"):
            sign_in(stale, prompt=terminal.prompt, emit=terminal.emit, open_browser=Browser(), auth_base=fake.base)
    assert terminal.prompts == [] and fake.requests == []


# --- Failures ------------------------------------------------------------------------------

@pytest.mark.parametrize("response", [
    (400, '{"error": "invalid_grant", "error_description": "leaked-body-text"}'),
    (200, {"access_token": "at", "expires_in": 3600}),
    (200, "leaked-body-text, not JSON"),
    (500, ""),
])
def test_exchange_failures_save_nothing_and_show_no_server_text(fake: FakeOpenAI, response: tuple) -> None:
    before = save(two_accounts())
    fake.token = response
    with pytest.raises(BackendError) as raised:
        run(fake, Terminal("1"))
    assert str(raised.value) == "Sign-in did not complete."
    assert pool_bytes() == before


def test_an_unreachable_token_endpoint_does_not_complete(fake: FakeOpenAI) -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{closed.getsockname()[1]}"
    with pytest.raises(BackendError, match="^Sign-in did not complete.$"):
        sign_in(prompt=Terminal("1").prompt, emit=lambda _: None, open_browser=Browser(), auth_base=dead, callback_port=0)
    assert pool_bytes() is None


@pytest.mark.parametrize("accounts", [(500, {"accounts": [{"id": "x"}], "default_account_id": "x"}), (200, "not json"),
                                      (200, {"accounts": []})])
def test_a_failed_account_check_is_ignored(fake: FakeOpenAI, accounts: tuple) -> None:
    fake.accounts = accounts
    assert run(fake, Terminal("1")) == "Account added."
    assert store.read_pool()["accounts"][0]["accountId"] == "acct-n"


def test_an_unauthorized_automatic_workspace_is_narrowed_to_the_backend_default(fake: FakeOpenAI) -> None:
    # A unique Personal workspace (ws-a) is chosen automatically, but the backend authorizes only acct-n.
    fake.token = (200, token_body("acct-n", "n@example.test", orgs=[{"id": "ws-a", "name": "Personal", "is_default": True}]))
    fake.accounts = (200, {"accounts": [{"id": "acct-n"}], "default_account_id": "acct-n"})
    terminal = Terminal("1")
    assert run(fake, terminal) == "Account added."
    [row] = store.read_pool()["accounts"]
    assert (row["accountId"], row["accountIdSource"]) == ("acct-n", "token")
    assert [w["id"] for w in row["workspaces"]] == ["acct-n"]
    assert any("not authorized" in line for line in terminal.lines)


# --- The callback listener -----------------------------------------------------------------

def test_the_callback_listener_checks_path_state_and_code_and_keeps_the_first_code() -> None:
    server = oauth.CallbackServer("the-state", 0)
    try:
        assert server.ready and server.port
        base = f"http://127.0.0.1:{server.port}"
        assert get(f"{base}/elsewhere?code=c&state=the-state")[0] == 404
        assert get(f"{base}/auth/callback?code=c&state=other")[:1] == (400,)
        assert get(f"{base}/auth/callback?state=the-state")[2] == b"Missing authorization code"
        status, headers, _ = get(f"{base}/auth/callback?code=first&state=the-state")
        assert status == 200 and headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert get(f"{base}/auth/callback?code=second&state=the-state")[0] == 200
        assert server.wait(1) == "first"
    finally:
        server.close()


def test_the_callback_listener_is_not_ready_when_its_port_is_taken() -> None:
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        server = oauth.CallbackServer("s", holder.getsockname()[1])
        assert not server.ready and server.wait(0) is None
        server.close()


def test_https_uses_the_os_trust_store_without_patching_ssl() -> None:
    truststore = pytest.importorskip("truststore")
    assert isinstance(oauth._ssl_context(), truststore.SSLContext)
    assert ssl.SSLContext is not truststore.SSLContext
