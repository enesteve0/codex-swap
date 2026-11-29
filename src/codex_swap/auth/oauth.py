"""ChatGPT OAuth with PKCE: authorize URL, redirect capture, code exchange, account check.

Ports codex-multi-auth auth/auth.js, auth/server.js, codex-manager/manual-callback.js and
auth/account-access.js. Network calls use the stdlib with the OS trust store when available.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import http.client
import http.server
import ipaddress
import json
import os
import re
import secrets
import socket
import socketserver
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from ..pool._js import MAX_SAFE_INTEGER, is_number, is_safe_integer, js_trim

AUTH_BASE = "https://auth.openai.com"
CHATGPT_BASE = "https://chatgpt.com/backend-api"  # constants.js CODEX_BASE_URL
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
SCOPE = "openid profile email offline_access"
CALLBACK_PORT = 1455
CALLBACK_PATH = "/auth/callback"
ACCOUNTS_CHECK_TIMEOUT_S = 10.0
EXCHANGE_TIMEOUT_S = 30.0
_CANCEL_WORDS = frozenset({"", "q", "quit", "cancel", "back"})
_SUCCESS_PAGE = (b"<!doctype html><meta charset=utf-8><title>Signed in</title>"
                 b"<p>Sign-in complete. You can close this window and return to the terminal.</p>")
_SUCCESS_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; font-src 'self' "
                               "data:; script-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


@dataclass(frozen=True)
class Tokens:
    """A successful code exchange (auth.js TokenResult)."""
    access: str
    refresh: str
    expires: int | float
    id_token: str | None = None


@dataclass(frozen=True)
class Authorized:
    """The accounts these credentials may act as (account-access.js parseAuthorizedAccounts)."""
    account_ids: tuple[str, ...]
    default_account_id: str | None = None


# --- PKCE and the authorize URL -------------------------------------------------------------

def new_verifier() -> str:
    return secrets.token_urlsafe(64)  # randomBytes(64).toString("base64url")


def new_state() -> str:
    return secrets.token_hex(16)


def challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")


def redirect_uri(port: int = CALLBACK_PORT) -> str:
    return f"http://localhost:{port}{CALLBACK_PATH}"


def form_encode(pairs: list[tuple[str, str]]) -> str:
    """application/x-www-form-urlencoded as URLSearchParams serializes it."""
    def encode(text: str) -> str:
        return urllib.parse.quote_plus(text, safe="*").replace("~", "%7E")
    return "&".join(f"{encode(key)}={encode(value)}" for key, value in pairs)


def authorize_url(code_challenge: str, state: str, *, force_new_login: bool, redirect: str = redirect_uri(),
                  auth_base: str = AUTH_BASE) -> str:
    """createAuthorizationFlow's URL; a non-empty pool forces a fresh login screen."""
    params = [("response_type", "code"), ("client_id", CLIENT_ID), ("redirect_uri", redirect), ("scope", SCOPE),
              ("code_challenge", code_challenge), ("code_challenge_method", "S256"), ("state", state),
              ("id_token_add_organizations", "true"), ("codex_cli_simplified_flow", "true"),
              ("originator", "codex_cli_rs")]
    if force_new_login:
        params.append(("prompt", "login"))
    return f"{auth_base.rstrip('/')}/oauth/authorize?{form_encode(params)}"


# --- What the user pastes ------------------------------------------------------------------

def _search_params(text: str) -> list[tuple[str, str]]:
    """URLSearchParams(text): a leading "?" is dropped, "+" is a space, %XX is UTF-8."""
    text = text[1:] if text.startswith("?") else text
    pairs = []
    for item in text.split("&"):
        if item:
            key, _, value = item.partition("=")
            pairs.append((urllib.parse.unquote_plus(key, errors="replace"), urllib.parse.unquote_plus(value, errors="replace")))
    return pairs


def _get(pairs: list[tuple[str, str]], key: str) -> str | None:
    return next((value for name, value in pairs if name == key), None)


_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
_SPECIAL = frozenset({"http", "https", "ws", "wss", "ftp", "file"})
_FORBIDDEN_HOST = frozenset("\x00\t\n\r #/:<>?@[\\]^|")
_FORBIDDEN_DOMAIN = _FORBIDDEN_HOST | frozenset(map(chr, range(0x20))) | {"%", "\x7f"}
_IPV4_PART = re.compile(r"0[xX][0-9a-fA-F]*|0[0-7]*|[1-9][0-9]*")


def _labels(host: str) -> list[str]:
    labels = host.split(".")
    if labels[-1] == "" and len(labels) > 1:
        labels.pop()
    return labels


def _ipv4_ok(host: str) -> bool:
    """WHATWG's IPv4 parser, for a host whose last label is numeric."""
    parts = _labels(host)
    if len(parts) > 4 or not all(_IPV4_PART.fullmatch(part) for part in parts):
        return False
    numbers = [int(p[2:] or "0", 16) if p[:2].lower() == "0x" else int(p, 8) if p.startswith("0") else int(p) for p in parts]
    return all(n <= 255 for n in numbers[:-1]) and numbers[-1] < 256 ** (5 - len(numbers))


def _authority_ok(authority: str, special: bool) -> bool:
    host_port = authority.rpartition("@")[2]
    if host_port.startswith("["):
        host, bracket, port = host_port[1:].partition("]")
        if not bracket or (port and not port.startswith(":")) or "%" in host:
            return False
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        port = port[1:]
    else:
        host, _, port = host_port.partition(":")
        if special:
            host = urllib.parse.unquote(host, errors="replace").lower()
            numeric = re.fullmatch(r"[0-9]+|0[xX][0-9a-fA-F]*", _labels(host)[-1])
            if not host or _FORBIDDEN_DOMAIN & set(host) or (numeric and not _ipv4_ok(host)):
                return False
        elif _FORBIDDEN_HOST & set(host):
            return False
    return not port or (port.isascii() and port.isdigit() and int(port) <= 65535)


def _url_query_and_fragment(value: str) -> tuple[str, str | None] | None:
    """The query and fragment when `new URL(value)` succeeds, else None.

    Covers the scheme, host and port rules; file: URLs and internationalized or punycode
    hosts are accepted without the full host checks.
    """
    text = re.sub("[\t\n\r]", "", value.strip("".join(map(chr, range(0x21)))))
    match = _SCHEME.match(text)
    if not match:
        return None
    scheme, rest = match[0][:-1].lower(), text[match.end():]
    if scheme in _SPECIAL and scheme != "file":
        if not _authority_ok(re.split(r"[/\\?#]", rest.lstrip("/\\"), maxsplit=1)[0], True):
            return None
    elif rest.startswith("//") and not _authority_ok(re.split(r"[/?#]", rest[2:], maxsplit=1)[0], False):
        return None
    before, hash_sign, fragment = text.partition("#")
    return before.partition("?")[2], fragment if hash_sign else None


def parse_authorization_input(text: str | None) -> tuple[str | None, str | None]:
    """(code, state) from a redirect URL, `code#state`, a query string, or a bare code."""
    value = js_trim(text or "")
    if not value:
        return None, None
    parts = _url_query_and_fragment(value)
    if parts is not None:
        query, fragment = parts
        params = _search_params(query)
        code, state = _get(params, "code"), _get(params, "state")
        if fragment and (not code or not state):
            from_hash = _search_params(fragment)
            code = code if code is not None else _get(from_hash, "code")
            state = state if state is not None else _get(from_hash, "state")
        if code or state:
            return code, state
    if "#" in value:
        code, state = value.split("#")[:2]
        return code, state
    if "code=" in value:
        params = _search_params(value)
        return _get(params, "code"), _get(params, "state")
    return value, None


def classify_manual_input(answer: str | None, expected_state: str) -> tuple[str, str | None]:
    """("cancelled" | "invalid" | "state-mismatch" | "code", code). None means the input closed."""
    if answer is None or "\x1b" in answer or js_trim(answer).lower() in _CANCEL_WORDS:
        return "cancelled", None
    code, state = parse_authorization_input(answer)
    if not code or not state:
        return "invalid", None
    if state != expected_state:
        return "state-mismatch", None
    return "code", code


# --- The local redirect listener -----------------------------------------------------------

class _Listener(socketserver.ThreadingTCPServer):
    daemon_threads = True
    # Windows' SO_REUSEADDR lets a second listener share a busy port, hiding the conflict.
    allow_reuse_address = os.name != "nt"


class _Listener6(_Listener):
    address_family = socket.AF_INET6


class CallbackServer:
    """Captures the first redirect with the expected state on ::1 and 127.0.0.1 (auth/server.js).

    `ready` is False when the port is held on either loopback, or nothing could bind; the
    caller then asks for the redirect URL instead.
    """

    def __init__(self, state: str, port: int = CALLBACK_PORT) -> None:
        self.port = port
        self._code: str | None = None
        self._received = threading.Event()
        self._lock = threading.Lock()
        self._servers: list[_Listener] = []
        handler = self._handler(state)
        errors: list[int | None] = []
        for listener, host in ((_Listener, "127.0.0.1"), (_Listener6, "::1")):
            try:
                server = listener((host, self.port), handler)
            except OSError as error:
                errors.append(error.errno)
                continue
            self.port = server.server_address[1]
            self._servers.append(server)
        self.ready = bool(self._servers) and errno.EADDRINUSE not in errors
        if not self.ready:
            self.close()
            self.port = port
            return
        for server in self._servers:
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def _handler(self, state: str) -> type[http.server.BaseHTTPRequestHandler]:
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (http.server naming)
                url = urllib.parse.urlsplit(self.path)
                params = _search_params(url.query)
                if url.path != CALLBACK_PATH:
                    return self._reply(404, b"Not found")
                if _get(params, "state") != state:
                    return self._reply(400, b"State mismatch")
                code = _get(params, "code")
                if not code:
                    return self._reply(400, b"Missing authorization code")
                self._reply(200, _SUCCESS_PAGE, _SUCCESS_HEADERS)
                with owner._lock:
                    if owner._code is None:
                        owner._code = code
                        owner._received.set()

            def _reply(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for name, value in (headers or {"Content-Type": "text/plain; charset=utf-8"}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass  # The request line carries the code and state.

        return Handler

    def wait(self, timeout: float) -> str | None:
        """The captured code, or None after `timeout` seconds."""
        if not self.ready or not self._received.wait(timeout):
            return None
        return self._code

    def close(self) -> None:
        for server in self._servers:
            if self.ready:
                server.shutdown()
            server.server_close()
        self._servers = []


# --- HTTPS ---------------------------------------------------------------------------------

_context: ssl.SSLContext | None = None


def ssl_context() -> ssl.SSLContext:
    """The OS trust store via truststore when installed, without patching ssl globally."""
    global _context
    if _context is None:
        try:
            import truststore
            _context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except Exception:
            _context = ssl.create_default_context()
    return _context


def _request(url: str, *, headers: dict[str, str], data: bytes | None = None, timeout: float) -> tuple[int, bytes]:
    """(status, body); raises OSError (including URLError and timeouts) when no response arrives."""
    handlers: list[urllib.request.BaseHandler] = [urllib.request.HTTPSHandler(context=ssl_context())]
    if urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "::1", "localhost"):
        handlers.append(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, b""


def parse_response_json(body: bytes) -> Any:
    """response.json(): UTF-8 with the BOM dropped, then JSON.parse (no NaN/Infinity)."""
    def reject(literal: str) -> Any:
        raise ValueError(f"invalid JSON literal {literal}")
    return json.loads(body.decode("utf-8-sig", "replace"), parse_constant=reject)


# --- Code exchange -------------------------------------------------------------------------

def token_request_body(code: str, verifier: str, redirect: str) -> str:
    return form_encode([("grant_type", "authorization_code"), ("client_id", CLIENT_ID), ("code", code),
                  ("code_verifier", verifier), ("redirect_uri", redirect)])


def _optional_string(data: dict, key: str) -> bool:
    return key not in data or isinstance(data[key], str)


def token_result(status: int, body: bytes, now_ms: int) -> Tokens | None:
    """exchangeAuthorizationCode's response handling (zod OAuthTokenResponseSchema); None on failure."""
    if not 200 <= status < 300:
        return None
    try:
        data = parse_response_json(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    access, expires_in = data.get("access_token"), data.get("expires_in")
    if (not isinstance(access, str) or not access or not is_number(expires_in) or not is_safe_integer(expires_in)
            or expires_in <= 0 or not all(_optional_string(data, k) for k in ("refresh_token", "id_token", "token_type", "scope"))):
        return None
    refresh = js_trim(data.get("refresh_token") or "")
    if not refresh:
        return None
    expires = float(now_ms) + float(expires_in) * 1000  # Date.now() + expires_in * 1000, in doubles
    return Tokens(access, refresh, int(expires) if expires <= MAX_SAFE_INTEGER else expires, data.get("id_token"))


def exchange_code(code: str, verifier: str, redirect: str, *, now_ms: int, auth_base: str = AUTH_BASE) -> Tokens | None:
    """Trade the authorization code for tokens; None on any failure. Never reports the body."""
    try:
        status, body = _request(f"{auth_base.rstrip('/')}/oauth/token", timeout=EXCHANGE_TIMEOUT_S,
                                headers={"Content-Type": "application/x-www-form-urlencoded"},
                                data=token_request_body(code, verifier, redirect).encode("ascii"))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return token_result(status, body, now_ms)


# --- Which accounts the credentials may use ------------------------------------------------

def _read_string(value: Any) -> str | None:
    return (js_trim(value) or None) if isinstance(value, str) else None


def parse_authorized_accounts(payload: Any) -> Authorized | None:
    """None means unknown, never "nothing is authorized"."""
    if not isinstance(payload, dict) or not isinstance(payload.get("accounts"), list):
        return None
    ids: list[str] = []
    for entry in payload["accounts"]:
        if isinstance(entry, dict):
            account_id = _read_string(entry.get("id")) or _read_string(entry.get("account_id"))
            if account_id and account_id not in ids:
                ids.append(account_id)
    if not ids:
        return None
    return Authorized(tuple(ids), _read_string(payload.get("default_account_id")))


def fetch_authorized_accounts(access_token: str, *, chatgpt_base: str = CHATGPT_BASE) -> Authorized | None:
    """GET /wham/accounts/check with a 10 s timeout. Fails open: any error is None."""
    token = _read_string(access_token)
    if not token:
        return None
    try:
        status, body = _request(f"{chatgpt_base.rstrip('/')}/wham/accounts/check", timeout=ACCOUNTS_CHECK_TIMEOUT_S,
                                headers={"authorization": f"Bearer {token}", "accept": "application/json"})
        return parse_authorized_accounts(parse_response_json(body)) if 200 <= status < 300 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
