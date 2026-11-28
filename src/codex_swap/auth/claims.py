"""Identity claims in ChatGPT OAuth tokens (codex-multi-auth auth/token-utils.js, auth/auth.js decodeJWT).

The rules follow upstream's JavaScript exactly, including which values are trimmed, because
the saved account id and email decide which pool row a sign-in writes.
"""
from __future__ import annotations

import base64
import dataclasses
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from ..pool._js import JS_WHITESPACE, js_trim

CLAIM_PATH = "https://api.openai.com/auth"  # constants.js:54
_BASE64 = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
_LIST_KEYS = ("organizations", "orgs", "accounts", "workspaces", "teams")
_NESTED_KEYS = ("data", "items", "accounts", "organizations", "workspaces", "teams")
# /^Personal(?:\s*\(|\s*\[|$)/i: JS \s, ASCII-only case folding, and $ only at the very end.
_WS = "[" + re.escape(JS_WHITESPACE) + "]*"
_PERSONAL = re.compile(rf"Personal(?:{_WS}\(|{_WS}\[|\Z)", re.IGNORECASE | re.ASCII)


@dataclass
class Candidate:
    """A workspace the token names (token-utils.js AccountIdCandidate)."""
    account_id: str
    label: str
    source: str  # "token", "id_token" or "org"
    is_default: bool | None = None
    is_personal: bool | None = None


def _parse_json(text: str) -> Any:
    def reject(literal: str) -> Any:
        raise ValueError(f"invalid JSON literal {literal}")
    return json.loads(text, parse_constant=reject)


def decode_jwt(token: str) -> Any:
    """The payload as parsed JSON, or None (auth.js decodeJWT).

    Node's base64 decoder skips characters outside the alphabet and stops at the first "=".
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    digits: list[str] = []
    for char in parts[1].replace("-", "+").replace("_", "/"):
        if char == "=":
            break
        if char in _BASE64:
            digits.append(char)
    if len(digits) % 4 == 1:
        digits.pop()
    text = "".join(digits)
    try:
        return _parse_json(base64.b64decode(text + "=" * (-len(text) % 4)).decode("utf-8", "replace"))
    except ValueError:
        return None


def _record(value: Any) -> Mapping[str, Any]:
    """Property reads on a parsed JSON value: only objects have any."""
    return value if isinstance(value, dict) else {}


def _string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return js_trim(value) or None


def _first_string(record: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    return next((text for text in (_string(record.get(key)) for key in keys) if text), None)


def _coalesce(record: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """a ?? b ?? c: the first value that is present and not null."""
    return next((record[key] for key in keys if record.get(key) is not None), None)


def _boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return {"true": True, "false": False}.get(js_trim(value).lower())
    return None


def _suffix(account_id: str) -> str:
    """The last six UTF-16 code units, as JS slice(-6) counts them."""
    units = account_id.encode("utf-16-le", "surrogatepass")
    return units[-12:].decode("utf-16-le", "surrogatepass") if len(units) > 12 else account_id


def _candidate_from_record(record: Mapping[str, Any], source: str) -> Candidate | None:
    account_id = _first_string(record, ("account_id", "accountId", "chatgpt_account_id", "organization_id", "org_id",
                                        "workspace_id", "team_id", "id"))
    if not account_id:
        return None
    name = _first_string(record, ("name", "display_name", "title", "organization_name", "workspace_name", "team_name",
                                  "slug"))
    kind = _first_string(record, ("type", "plan_type", "kind", "account_type"))
    role = _first_string(record, ("role", "membership_role", "user_role"))
    is_default = _boolean(_coalesce(record, ("is_default", "isDefault", "default", "primary", "is_active", "isActive",
                                             "current")))
    is_personal = _boolean(_coalesce(record, ("is_personal", "isPersonal", "personal")))
    parts = []
    if kind and (not name or name.lower() != kind.lower()):
        parts.append(kind)
    if role:
        parts.append(f"role:{role}")
    if is_personal:
        parts.append("personal")
    base = name or kind or "Workspace"
    meta = f" ({', '.join(parts)})" if parts else ""
    return Candidate(account_id, f"{base}{meta} [id:{_suffix(account_id)}]", source, is_default, is_personal)


def _candidates_from_list(value: Any) -> list[Candidate]:
    if isinstance(value, dict):
        value = _coalesce(value, _NESTED_KEYS)
    if not isinstance(value, list):
        return []
    found = (_candidate_from_record(item, "org") for item in value if isinstance(item, dict))
    return [candidate for candidate in found if candidate]


def _candidates_from_payload(payload: Any) -> list[Candidate]:
    if not isinstance(payload, dict):
        return []
    candidates = [c for key in _LIST_KEYS if key in payload for c in _candidates_from_list(payload[key])]
    auth = payload.get(CLAIM_PATH)
    if isinstance(auth, dict):
        candidates += [c for key in _LIST_KEYS if key in auth for c in _candidates_from_list(auth[key])]
    return candidates


def is_personal(candidate: Candidate) -> bool:
    """Explicit metadata wins over the conventional Personal display name."""
    return candidate.is_personal is True or (candidate.is_personal is not False
                                             and _PERSONAL.match(js_trim(candidate.label)) is not None)


def _unique(candidates: list[Candidate]) -> list[Candidate]:
    kept: dict[str, Candidate] = {}
    for candidate in candidates:
        first = kept.get(candidate.account_id)
        if first is None:
            kept[candidate.account_id] = dataclasses.replace(candidate)
            continue
        was_personal = is_personal(first)
        if first.is_personal is None and candidate.is_personal is not None:
            first.is_personal = candidate.is_personal
        if not was_personal and is_personal(candidate) and first.is_personal is not False:
            first.label = candidate.label
    return list(kept.values())


def select_best(candidates: list[Candidate]) -> Candidate | None:
    """selectBestAccountCandidate: a unique Personal workspace, else upstream's fallback order."""
    if not candidates:
        return None
    personal = [c for c in candidates if is_personal(c)]
    if len(personal) == 1:
        return personal[0]
    rules = (lambda c: c.source == "org" and c.is_default is True and c.is_personal is not True,
             lambda c: c.source == "org" and c.is_default is True,
             lambda c: c.source == "id_token",
             lambda c: c.source == "org" and c.is_personal is not True,
             lambda c: c.source == "token")
    for rule in rules:
        found = next((c for c in candidates if rule(c)), None)
        if found:
            return found
    return candidates[0]


def extract_account_id(access_token: str | None) -> str | None:
    """The access token's chatgpt_account_id claim, untrimmed, as upstream returns it."""
    if not access_token:
        return None
    account_id = _record(_record(decode_jwt(access_token)).get(CLAIM_PATH)).get("chatgpt_account_id")
    return account_id if isinstance(account_id, str) and js_trim(account_id) else None


def _account_id_from_payload(payload: Any) -> str | None:
    if not payload or not isinstance(payload, dict):
        return None
    auth = payload.get(CLAIM_PATH)
    if isinstance(auth, dict) and _string(auth.get("chatgpt_account_id")):
        return _string(auth["chatgpt_account_id"])
    return _first_string(payload, ("chatgpt_account_id", "account_id", "accountId"))


def _email_like(value: Any) -> str | None:
    return value if isinstance(value, str) and "@" in value and js_trim(value) else None


def extract_email(access_token: str | None, id_token: str | None) -> str | None:
    """The id token's email first, then the access token's (unsanitized)."""
    if id_token:
        email = _email_like(_record(decode_jwt(id_token)).get("email"))
        if email:
            return email
    if not access_token:
        return None
    decoded = _record(decode_jwt(access_token))
    nested = _record(decoded.get(CLAIM_PATH))
    candidate = next((value for value in (nested.get("email"), nested.get("chatgpt_user_email"), decoded.get("email"),
                                          decoded.get("preferred_username")) if value is not None), None)
    return _email_like(candidate)


def account_id_candidates(access_token: str | None, id_token: str | None) -> list[Candidate]:
    """Every workspace the tokens name (getAccountIdCandidates)."""
    candidates = []
    access_id = extract_account_id(access_token)
    if access_id:
        candidates.append(Candidate(access_id, f"Token account [id:{_suffix(access_id)}]", "token", True))
    if access_token:
        candidates += _candidates_from_payload(decode_jwt(access_token))
    if id_token:
        decoded = decode_jwt(id_token)
        id_account = _account_id_from_payload(decoded)
        if id_account and id_account != access_id:
            candidates.append(Candidate(id_account, f"ID token account [id:{_suffix(id_account)}]", "id_token"))
        candidates += _candidates_from_payload(decoded)
    return _unique(candidates)


def resolve_request_account_id(stored: str | None, source: str | None, token_account_id: str | None) -> str | None:
    """Keep an org/manual binding; token-sourced ids follow the access token."""
    if not stored:
        return token_account_id
    if source and source not in ("token", "id_token"):
        return stored
    return token_account_id if token_account_id is not None else stored


def sanitize_email(email: Any) -> str | None:
    if not email:
        return None
    trimmed = js_trim(email)
    return trimmed.lower() if trimmed and "@" in trimmed else None
