"""HTTP details of the router: header filtering, request body decoding, SSE completion.

Ports of runtime-rotation-proxy.js (createOutboundHeaders, decodeRequestBody) and
request/stream-failover-runtime.js (responseHeadersForClient, the missing-terminal event of
request/response-outcome.js).
"""
from __future__ import annotations

import gzip
import json
import zlib
from typing import Any, Mapping

import brotli
from aiohttp import web
from multidict import CIMultiDict

try:  # Python 3.14+
    from compression import zstd
except ImportError:  # pragma: no cover - Python 3.12 and 3.13
    from backports import zstd  # type: ignore[no-redef]

from ..pool._js import js_trim

MAX_BODY_BYTES = 64 * 1024 * 1024
OPENAI_BETA = "responses=experimental"
ORIGINATOR = "codex_cli_rs"

HOP_BY_HOP = frozenset({"connection", "content-length", "expect", "keep-alive", "proxy-authenticate",
                        "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"})
# Local credentials and the local hop never go upstream; the body is sent decoded.
_DROPPED_REQUEST = HOP_BY_HOP | {"host", "x-api-key", "cookie", "x-openai-actor-authorization", "content-encoding"}
# Upstream bodies arrive decoded; account metadata headers never reach Codex.
_DROPPED_RESPONSE = HOP_BY_HOP | {"content-encoding"}
_PRIVATE_RESPONSE_PREFIX = "x-codex-multi-auth-account-"

MISSING_TERMINAL_EVENT = ("data: " + json.dumps(
    {"type": "error", "error": {"code": "upstream_missing_terminal",
                                "message": "Upstream ended before completing the response."}},
    separators=(",", ":")) + "\n\n").encode("utf-8")


class BodyError(Exception):
    """A request body the router refuses; becomes a JSON error response."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def outbound_headers(incoming: Mapping[str, str], token: str, workspace: str) -> CIMultiDict[str]:
    """Codex's headers with the serving account's credentials in place of its own."""
    headers: CIMultiDict[str] = CIMultiDict((name, value) for name, value in incoming.items()
                                            if name.lower() not in _DROPPED_REQUEST)
    headers["authorization"] = f"Bearer {token}"
    headers["chatgpt-account-id"] = workspace
    headers["OpenAI-Beta"] = OPENAI_BETA
    headers["originator"] = ORIGINATOR
    return headers


def client_headers(upstream: Mapping[str, str]) -> CIMultiDict[str]:
    """responseHeadersForClient."""
    return CIMultiDict((name, value) for name, value in upstream.items()
                       if name.lower() not in _DROPPED_RESPONSE and not name.lower().startswith(_PRIVATE_RESPONSE_PREFIX))


def decode_body(body: bytes, encoding: str | None) -> bytes:
    """decodeRequestBody: Codex compresses request bodies (zstd); upstream needs them plain."""
    coding = js_trim(encoding).lower() if encoding else ""
    if coding in ("", "identity"):
        return body
    decoders = {"gzip": gzip.decompress, "deflate": zlib.decompress, "br": brotli.decompress, "zstd": zstd.decompress}
    if coding not in decoders:
        raise BodyError(415, "unsupported_content_encoding", "Unsupported request content encoding.")
    try:
        decoded = decoders[coding](body)
    except (OSError, EOFError, ValueError, zlib.error, brotli.error, zstd.ZstdError):
        raise BodyError(400, "invalid_request_body", "Invalid compressed request body.") from None
    if len(decoded) > MAX_BODY_BYTES:
        raise BodyError(413, "runtime_rotation_proxy_payload_too_large", "Decoded request body is too large.")
    return decoded


def json_response(status: int, payload: Any, headers: Mapping[str, str] | None = None) -> web.Response:
    """writeJson."""
    response = web.Response(status=status, headers=headers,
                            body=(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    response.content_type, response.charset = "application/json", "utf-8"
    return response


def error_response(status: int, code: str, message: str) -> web.Response:
    return json_response(status, {"error": {"message": message, "code": code}})


_TERMINAL_TYPES = frozenset({"response.completed", "response.failed", "error", "response.incomplete",
                             "response.cancelled"})
_TERMINAL_MARKERS = (b"response.completed", b"response.failed", b'"error"', b"response.incomplete",
                     b"response.cancelled", b"response.done")
_MAX_LINE_BYTES = 16 * 1024 * 1024


def _event_type(value: object) -> str | None:
    """ResponseOutcome.observe's view of one event's type."""
    if not isinstance(value, dict):
        return None
    kind = value.get("type")
    if kind is None and value.get("object") == "response" and isinstance(value.get("status"), str):
        kind = f"response.{value['status']}"
    if kind == "response.done":
        status = value["response"].get("status") if isinstance(value.get("response"), dict) else None
        kind = f"response.{status}" if isinstance(status, str) else "response.completed"
    return kind if isinstance(kind, str) else None


class TerminalScanner:
    """Watches a forwarded SSE body, without altering or holding it, for a terminal event."""

    def __init__(self) -> None:
        self._line = bytearray()
        self._data: list[bytes] = []
        self._terminal = False
        self._given_up = False  # a line too long to be SSE; say nothing rather than guess

    def push(self, chunk: bytes) -> None:
        if self._given_up or self._terminal:
            return
        start = len(self._line)
        self._line += chunk
        while (end := self._line.find(b"\n", start)) != -1:
            line = bytes(self._line[:end])
            del self._line[:end + 1]
            start = 0
            self._consume(line)
        if len(self._line) > _MAX_LINE_BYTES:
            self._given_up = True
            self._line.clear()

    def complete(self) -> bool:
        """At the end of the body: True unless it ended without a terminal event."""
        if self._line:
            self._consume(bytes(self._line))
            self._line.clear()
        self._consume(b"")
        return self._terminal or self._given_up

    def _consume(self, line: bytes) -> None:
        line = line[:-1] if line.endswith(b"\r") else line
        if line:
            if line.startswith(b"data:"):
                value = line[5:]
                self._data.append(value[1:] if value.startswith(b" ") else value)
            return
        payload, self._data = b"\n".join(self._data), []
        if payload and any(marker in payload for marker in _TERMINAL_MARKERS):
            try:
                kind = _event_type(json.loads(payload))
            except (ValueError, RecursionError):
                return
            self._terminal = self._terminal or kind in _TERMINAL_TYPES
