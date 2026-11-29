"""Sign-in must derive and write exactly what codex-multi-auth's own login does (compat/ oracle)."""
from __future__ import annotations

import base64
import itertools
import json
import os
from pathlib import Path
from typing import Any

import pytest

import oracle
from codex_swap import model
from codex_swap.auth import claims, login, oauth
from codex_swap.backend import BackendError
from codex_swap.pool import paths, store
from codex_swap.pool._js import js_number
from codex_swap.pool.record_id import resolve_record_id
from codex_swap.pool.schema import serialize

pytestmark = oracle.requires_oracle
CLAIM = claims.CLAIM_PATH
NOW = 1_800_000_000_000
EXPIRES = NOW + 3_600_000


@pytest.fixture(autouse=True)
def no_ambient_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_AUTH_ACCOUNT_ID", raising=False)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(payload: Any) -> str:
    return f"eyJhbGciOiJub25lIn0.{b64(json.dumps(payload).encode())}.sig"


def defined(value: Any) -> Any:
    """Python results as upstream's JSON shows them: None means undefined, so the key is absent."""
    if isinstance(value, dict):
        return {k: defined(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [defined(v) for v in value]
    return value


def candidate_json(candidate: claims.Candidate | None) -> dict | None:
    if candidate is None:
        return None
    return defined({"accountId": candidate.account_id, "label": candidate.label, "source": candidate.source,
                    "isDefault": candidate.is_default, "isPersonal": candidate.is_personal})


# --- Authorize URL -------------------------------------------------------------------------

@pytest.mark.parametrize("force", [True, False])
def test_authorize_url_matches_upstream(force: bool, temp_home: Path) -> None:
    flow = oracle.call("auth_authorize", temp_home, forceNewLogin=force)
    assert oauth.challenge(flow["verifier"]) == flow["challenge"]
    assert oauth.authorize_url(flow["challenge"], flow["state"], force_new_login=force) == flow["url"]
    verifier, state = oauth.new_verifier(), oauth.new_state()
    assert len(verifier) == len(flow["verifier"]) == 86 and set(verifier) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert len(state) == len(flow["state"]) == 32 and set(state) <= set("0123456789abcdef")


# --- What the user pastes ------------------------------------------------------------------

STATE = "s0123456789abcdef"
URL = "http://localhost:1455/auth/callback"
INPUTS = [
    None, "", "   ", "q", " Quit ", "CANCEL", "back", "\x1b", "abc\x1b[A",
    f"{URL}?code=ac_123&state={STATE}", f"  {URL}?code=ac_123&state={STATE}\n", f"{URL}?state={STATE}&code=ac_123",
    f"{URL}?code=ac_123&state=other", f"{URL}?code=ac_123", f"{URL}?state={STATE}", URL, f"{URL}?",
    f"{URL}#code=ac_h&state={STATE}", f"{URL}?code=ac_q#state={STATE}", f"{URL}?code=&state={STATE}#code=ac_h",
    f"{URL}?code=ac_q&state=#state={STATE}", f"{URL}#?code=ac_h&state={STATE}", f"{URL}#", f"{URL}?code=a+b%20c&state={STATE}",
    f"{URL}?code=%E2%9C%93&state={STATE}", f"{URL}?code=%ZZ&state={STATE}", f"{URL}?code=1&code=2&state={STATE}",
    f"{URL}?code&state={STATE}", f"{URL}?code=a\tb&state={STATE}", f"{URL}?code=a=b&state={STATE}",
    f"https://example.test/cb?code=ac_1&state={STATE}", f"HTTP://LOCALHOST:1455/auth/callback?code=ac_1&state={STATE}",
    f"http:localhost/?code=ac_1&state={STATE}", f"http://[::1]:1455/auth/callback?code=ac_1&state={STATE}",
    f"http://127.0.0.1:1455/auth/callback?code=ac_1&state={STATE}", f"http://user:pw@localhost/?code=ac_1&state={STATE}",
    f"localhost:1455/auth/callback?code=ac_1&state={STATE}", f"foo:bar?code=ac_1&state={STATE}",
    f"file:///cb?code=ac_1&state={STATE}", f"http://exa mple/?code=ac_1&state={STATE}",
    f"http://host:99999/?code=ac_1&state={STATE}", f"http://host:12a/?code=ac_1&state={STATE}", f"http://?code=1&state={STATE}",
    f"http://1.2.3.256/?code=ac_1&state={STATE}", f"http://1.2.3/?code=ac_1&state={STATE}", f"http://0x7f.1/?code=a&state={STATE}",
    f"http://09/?code=ac_1&state={STATE}", f"http://a.b.c.1/?code=ac_1&state={STATE}", f"http://a.1../?code=a&state={STATE}",
    f"http://[zz]/?code=ac_1&state={STATE}", f"http://exa%20mple/?code=a&state={STATE}", f"http://ex%41mple/?code=a&state={STATE}",
    f"http://a<b/?code=ac_1&state={STATE}", f"foo://a b/?code=ac_1&state={STATE}", f"foo://a:b/?code=ac_1&state={STATE}",
    f'"{URL}?code=ac_1&state={STATE}"', f"<{URL}?code=ac_1&state={STATE}>",
    f"ac_123#{STATE}", f"ac_123#{STATE}#extra", f"#{STATE}", "ac_123#", f"code=ac_123&state={STATE}",
    f"?code=ac_123&state={STATE}", f"state={STATE}&code=ac_123", "code=ac_123", f"xcode=1&state={STATE}",
    "ac_123", "  ac_123  ", "a.b:c", "code:abc",
]


def test_manual_input_parsing_matches_upstream(temp_home: Path) -> None:
    results = oracle.call("auth_parse_inputs", temp_home, inputs=INPUTS, expectedState=STATE)["results"]
    for text, upstream in zip(INPUTS, results, strict=True):
        code, state = oauth.parse_authorization_input(text)
        kind, pasted = oauth.classify_manual_input(text, STATE)
        assert defined({"code": code, "state": state}) == upstream["parsed"], text
        assert defined({"type": kind, "code": pasted}) == upstream["classified"], text


# --- Token claims --------------------------------------------------------------------------

def org(**fields: Any) -> dict:
    return fields


ORGS = [org(id="org-abc", title="Personal", is_default=True), org(id="ws-team", name="Team", role="owner")]
PAYLOADS: list[Any] = [
    {CLAIM: {"chatgpt_account_id": "acct-1"}, "email": "no-at-sign"},
    {CLAIM: {"chatgpt_account_id": "  acct-ws  ", "email": " Mixed@Example.TEST "}},
    {CLAIM: {"chatgpt_account_id": "   "}, "preferred_username": "pref@example.test"},
    {CLAIM: {"chatgpt_account_id": 5, "email": None, "chatgpt_user_email": "user@example.test"}},
    {CLAIM: {"email": 5, "chatgpt_user_email": "skipped@example.test"}, "email": "top@example.test"},
    {CLAIM: "not an object", "email": "top@example.test"},
    {CLAIM: {"chatgpt_account_id": "acct-1", "organizations": ORGS}},
    *({key: [org(id=f"ws-{key}", name=key.title())], CLAIM: {"chatgpt_account_id": "acct-k"}} for key in claims._LIST_KEYS),
    *({CLAIM: {key: [org(account_id=f"ws-nested-{key}", display_name="Nested")]}} for key in claims._LIST_KEYS),
    {"organizations": {"data": [org(id="ws-data")]}, "orgs": {"items": [org(id="ws-items")]},
     "accounts": {"accounts": [org(id="ws-acc")]}, "workspaces": {"data": None, "items": [org(id="ws-null-skip")]},
     "teams": {"data": {}, "items": [org(id="ws-never")]}},
    {"organizations": [org(id="p1", name="Personal"), org(id="p2", name="personal (x)"), org(id="p3", name="PERSONAL [y]"),
                       org(id="p4", name="Personal workspace"), org(id="p5", name="Personal\n"), org(id="p6", is_personal="true"),
                       org(id="p7", isPersonal=False, name="Personal"), org(id="p8", personal=True, type="team"),
                       org(id="p9", type="team"), org(id="p10", plan_type="plus", name="Plus"),
                       org(id="p11", kind="k", membership_role="admin"), org(id="p12", user_role="member", slug="slug"),
                       org(id="p13", name="ſpersonal"), org(id="p14", name="Personal\u00a0("), org(id="p15", name="Personal\u0085(")]},
    {"organizations": [org(id="d1", is_default="TRUE"), org(id="d2", primary=True), org(id="d3", is_active="false"),
                       org(id="d4", current=1), org(id="d5", is_default=None, default=True), org(id="d6", is_default="yes", isDefault=True)]},
    {"organizations": [org(account_id="k1"), org(accountId="k2"), org(chatgpt_account_id="k3"), org(organization_id="k4"),
                       org(org_id="k5"), org(workspace_id="k6"), org(team_id="k7"), org(id="k8"), org(account_id="  ", id="k9"),
                       org(account_id=5, id="k10"), org(name="no id"), "not a record", None]},
    {"organizations": [org(id="acct-\U0001F600\U0001F600\U0001F600"), org(id="abcdef"), org(id="abcdefg"), org(id="x")]},
    {"organizations": [org(id="dup", name="First"), org(id="dup", name="Personal", is_personal=None),
                       org(id="dup2", name="Personal"), org(id="dup2", name="Other", isPersonal=False),
                       org(id="dup3", name="A", isPersonal=False), org(id="dup3", name="Personal")]},
    [1, 2], "a string", None, 42,
]
RAW_TOKENS = ["", "not-a-jwt", "a.b", "a.b.c.d", "a.!!!.c", "a." + b64(b'{"email":"x@y"}')[:5] + "=" + "abc.c",
              "a." + b64(b'{"email": NaN}') + ".c", "a." + b64(b'{"email":"\xff@example.test"}') + ".c",
              "a." + "e yJ*lbWFpbCI6InNwYWNlZEB4In0" + ".c", "a." + b64(b"\xef\xbb\xbf{}") + ".c",
              "a." + base64.b64encode(b'{"email":"std>>@x"}').decode() + ".c", "a." + b64(b'{"email":"x@y"}') + "Y.c"]


def _claim_pairs() -> list[dict]:
    tokens = [jwt(p) for p in PAYLOADS] + RAW_TOKENS
    pairs = [{"access": t, "idToken": None} for t in tokens]
    pairs += [{"access": "", "idToken": t} for t in tokens]
    access_ws = jwt({CLAIM: {"chatgpt_account_id": "acct-1", "organizations": [org(id="ws-a", name="Alpha", is_default=True),
                                                                               org(id="ws-b", name="Beta")]}})
    id_tokens = [jwt({"email": "Id@Example.test", CLAIM: {"chatgpt_account_id": "ws-id"}}),
                 jwt({"chatgpt_account_id": "acct-1", "organizations": [org(id="ws-b", name="Personal")]}),
                 jwt({"account_id": " ws-direct ", "orgs": [org(id="ws-a", name="Renamed", isPersonal=True)]}),
                 jwt({"accountId": "ws-id2", "email": "bad"}), "garbage"]
    pairs += [{"access": access_ws, "idToken": t} for t in id_tokens]
    for target in ("acct-1", "ws-a", "ws-id", "missing", None):
        for org_override in (None, "ws-b", "  ws-b  ", "unknown", "   "):
            pairs.append({"access": access_ws, "idToken": id_tokens[0], "target": target, "org": org_override})
    pairs.append({"access": jwt({CLAIM: {"chatgpt_account_id": "acct-o", "organizations": [org(id="org-xyz", title="Personal"),
                                                                                           org(id="org-2")]}}), "idToken": None})
    return pairs


def test_claims_and_selection_match_upstream(temp_home: Path) -> None:
    pairs = _claim_pairs()
    results = oracle.call("auth_claims", temp_home, pairs=pairs)["results"]
    for pair, upstream in zip(pairs, results, strict=True):
        access, id_token = pair["access"], pair["idToken"]
        assert (claims.decode_jwt(access) if access else None) == upstream["decodedAccess"], pair
        assert (claims.decode_jwt(id_token) if id_token else None) == upstream["decodedId"], pair
        assert claims.extract_account_id(access) == upstream["accountId"], pair
        assert claims.extract_email(access, id_token) == upstream["email"], pair
        candidates = claims.account_id_candidates(access, id_token)
        assert [candidate_json(c) for c in candidates] == upstream["candidates"], pair
        assert candidate_json(claims.select_best(candidates)) == upstream["best"], pair
        assert [claims.is_personal(c) for c in candidates] == upstream["personal"], pair
        offered = login.workspace_choices(candidates)
        assert (None if offered is None else [c.account_id for c in offered]) == upstream["offered"], pair
        selection = login.resolve_account_selection(oauth.Tokens(access, "r", 1, id_token), pair.get("org"), pair.get("target"))
        assert defined({"accountIdOverride": selection.account_id, "accountIdSource": selection.source,
                        "accountLabel": selection.label, "workspaces": selection.workspaces}) == upstream["selection"], pair


# --- Code exchange -------------------------------------------------------------------------

GOOD = {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "id_token": "it", "token_type": "Bearer", "scope": "s"}
EXCHANGES = [
    (200, json.dumps(GOOD)), (201, json.dumps(GOOD)), (200, json.dumps({**GOOD, "refresh_token": "  rt  ", "extra": 1})),
    (200, json.dumps({k: v for k, v in GOOD.items() if k != "id_token"})), (200, json.dumps({**GOOD, "id_token": None})),
    (200, json.dumps({**GOOD, "id_token": ""})), (200, json.dumps({k: v for k, v in GOOD.items() if k != "refresh_token"})),
    (200, json.dumps({**GOOD, "refresh_token": "   "})), (200, json.dumps({**GOOD, "refresh_token": None})),
    (200, json.dumps({**GOOD, "expires_in": 0})), (200, json.dumps({**GOOD, "expires_in": -1})),
    (200, json.dumps({**GOOD, "expires_in": 1.5})), (200, json.dumps(GOOD).replace("3600", "3600.0")),
    (200, json.dumps(GOOD).replace("3600", "1e400")), (200, json.dumps({**GOOD, "expires_in": "3600"})),
    (200, json.dumps({**GOOD, "expires_in": True})), (200, json.dumps({**GOOD, "expires_in": 9007199254740991})),
    (200, json.dumps({**GOOD, "expires_in": 9007199254740992})), (200, json.dumps({**GOOD, "access_token": ""})),
    (200, json.dumps({**GOOD, "access_token": 5})), (200, json.dumps({k: v for k, v in GOOD.items() if k != "access_token"})),
    (200, json.dumps({**GOOD, "token_type": 5})), (200, json.dumps({**GOOD, "scope": None})), (200, "not json"),
    (200, "[]"), (200, "null"), (200, "\ufeff" + json.dumps(GOOD)), (200, json.dumps(GOOD) + "\n "),
    (400, json.dumps(GOOD)), (401, '{"error":"invalid_grant"}'), (500, ""), (200, json.dumps({**GOOD, "expires_in": 1e3})),
]


def test_token_exchange_matches_upstream(temp_home: Path) -> None:
    responses = [{"status": status, "body": body} for status, body in EXCHANGES]
    results = oracle.call("auth_exchange", temp_home, responses=responses, now=NOW)["results"]
    for (status, body), upstream in zip(EXCHANGES, results, strict=True):
        request = upstream["request"]
        assert request["url"] == "https://auth.openai.com/oauth/token" and request["method"] == "POST"
        assert request["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
        assert request["body"] == oauth.token_request_body("the code", "the-verifier", oauth.redirect_uri())
        tokens = oauth.token_result(status, body.encode(), NOW)
        result = upstream.get("result") or {}
        if result.get("type") != "success":
            assert tokens is None, body
            continue
        assert tokens is not None, body
        assert (tokens.access, tokens.refresh, tokens.id_token) == (result["access"], result["refresh"], result.get("idToken")), body
        assert js_number(tokens.expires) == js_number(result["expires"]), body


# --- Account check -------------------------------------------------------------------------

CHECKS: list[Any] = [
    {"accounts": [{"id": "a"}, {"account_id": "b"}, {"id": " a "}, {"id": ""}, {"id": 5, "account_id": "c"}, None, "x"],
     "default_account_id": " b "},
    {"accounts": [{"id": "a"}]}, {"accounts": [{"id": "a"}], "default_account_id": ""}, {"accounts": [{"id": "a"}], "default_account_id": 3},
    {"accounts": []}, {"accounts": [{}]}, {"accounts": "x"}, {"default_account_id": "a"}, [], None, "x",
]


def test_accounts_check_parsing_matches_upstream(temp_home: Path) -> None:
    results = oracle.call("auth_accounts_check", temp_home, payloads=CHECKS)["results"]
    for payload, upstream in zip(CHECKS, results, strict=True):
        parsed = oauth.parse_authorized_accounts(payload)
        assert (None if parsed is None else defined({"accountIds": list(parsed.account_ids),
                                                     "defaultAccountId": parsed.default_account_id})) == upstream, payload


# --- The pool write ------------------------------------------------------------------------

# Upstream's load runs its zod schema, which lists row keys in schema order (schemas.js:156-182);
# fixtures use that order so the text comparison below checks the write's own key order.
SCHEMA_ORDER = ("recordId", "accountId", "accountIdSource", "accountLabel", "email", "refreshToken", "accessToken",
                "expiresAt", "enabled", "addedAt", "lastUsed", "lastSwitchReason", "rateLimitResetTimes", "coolingDownUntil",
                "cooldownReason", "authInvalidatedAt", "authInvalidationErrorCode", "workspaces", "currentWorkspaceIndex",
                "codexCliMirror")


def row(token: str, **fields: Any) -> dict:
    fields = {"refreshToken": token, "accessToken": f"old-{token}", "expiresAt": 1, "addedAt": 100, "lastUsed": 200, **fields}
    return {key: fields[key] for key in SCHEMA_ORDER if key in fields}


ROW_A = row("rt-a", accountId="acct-a", accountIdSource="token", email="a@example.test", enabled=True)
ROW_B = row("rt-b", accountId="acct-b", email="b@example.test", enabled=False, authInvalidatedAt=5,
            authInvalidationErrorCode="token_invalidated", coolingDownUntil=9e12, cooldownReason="auth-failure",
            rateLimitResetTimes={"codex": 5})
ROW_WS = row("rt-w", accountId="ws-team", accountIdSource="org", accountLabel="Team (saved)", email="w@example.test",
             workspaces=[{"id": "ws-old", "name": "Old", "enabled": False, "disabledAt": 7},
                         {"id": "ws-team", "name": "Team", "enabled": True, "isDefault": True}],
             currentWorkspaceIndex=1, codexCliMirror={"forAccountId": "ws-team", "accountId": "acct-w"},
             recordId="record:stored-w", addedAt=50, lastUsed=60)
ROW_LEGACY = row("rt-l", email="Legacy@Example.test", addedAt=10, lastUsed=0)
ROW_S1 = row("rt-s1", accountId="ws-1", email="same@example.test")
ROW_S2 = row("rt-s2", accountId="ws-2", email="same@example.test", enabled=False, workspaces=[{"id": "ws-2", "name": "Two"}])
ROW_AW = row("rt-aw", accountId="acct-a", accountIdSource="token", email="a@example.test", currentWorkspaceIndex=0,
             workspaces=[{"id": "ws-gone", "name": "Gone", "enabled": True},
                         {"id": "acct-a", "name": "A", "enabled": False, "disabledAt": 3}])
ROW_X = row("rt-x", accountId="ws-x", email="x@example.test", currentWorkspaceIndex=1.5,
            workspaces=[{"id": "ws-x", "name": "X", "enabled": True}])
POOLS: dict[str, dict | None] = {
    "none": None,
    "empty": {"version": 3, "accounts": [], "activeIndex": 0},
    "two": {"version": 3, "accounts": [ROW_A, ROW_B], "activeIndex": 1, "activeIndexByFamily": {"codex": 0, "gpt-5.1": 1},
            "pinnedAccountIndex": 1, "affinityGeneration": 7},
    "mixed": {"version": 3, "accounts": [ROW_WS, ROW_LEGACY, ROW_A], "activeIndex": 2, "affinityGeneration": 3},
    "same_email": {"version": 3, "accounts": [ROW_S1, ROW_S2], "activeIndex": 0, "pinnedAccountIndex": 0},
    "workspaced": {"version": 3, "accounts": [ROW_AW, ROW_X], "activeIndex": 0, "activeIndexByFamily": {"codex": 1},
                   "pinnedAccountIndex": 1},
    "v1": {"version": 1, "accounts": [ROW_A], "activeIndex": 0},
    # Rows in their own key order: upstream's load reorders them, so this pool is compared as data.
    "unordered": {"version": 3, "accounts": [dict(reversed(ROW_WS.items())), dict(reversed(ROW_A.items())),
                                             dict(reversed(ROW_LEGACY.items()))], "activeIndex": 1},
}


def tokens(access: dict, id_payload: dict | None = None, refresh: str = "rt-new") -> dict:
    return {"access": jwt(access), "refresh": refresh, "expires": EXPIRES, "idToken": jwt(id_payload) if id_payload else None}


def acct(account_id: str | None = None, **auth: Any) -> dict:
    return {CLAIM: {**({"chatgpt_account_id": account_id} if account_id else {}), **auth}}


TOKENS = {
    "a": tokens(acct("acct-a"), {"email": "A@example.test"}, "rt-a2"),
    "a_refresh_only": tokens({}, None, "rt-a"),
    "b": tokens(acct("acct-b"), {"email": "b@example.test"}),
    "new": tokens(acct("acct-n"), {"email": "n@example.test"}),
    "picker": tokens(acct("acct-m", organizations=[org(id="ws-m1", name="Alpha", is_default=True), org(id="ws-m2", name="Beta")]),
                     {"email": "m@example.test"}),
    "personal": tokens(acct("acct-p", organizations=[org(id="acct-p", name="Personal"), org(id="ws-p2", name="Team")]),
                       {"email": "p@example.test"}),
    "team": tokens(acct("acct-w", organizations=[org(id="ws-team", name="Team"), org(id="ws-new", name="New")]),
                   {"email": "W@example.test"}),
    "id_token": tokens(acct("acct-i"), {"email": "i@example.test", CLAIM: {"chatgpt_account_id": "ws-id"}}),
    "legacy": tokens({}, {"email": "legacy@example.test"}),
    "legacy_id": tokens(acct("acct-l"), {"email": "legacy@example.test"}),
    "same1": tokens(acct("ws-1"), {"email": "same@example.test"}),
    "same3": tokens(acct("ws-3"), {"email": "same@example.test"}),
    "anonymous": tokens({}, None, "rt-zz"),
    "org_alias": tokens(acct("acct-o", organizations=[org(id="org-xyz", title="Personal")]), {"email": "o@example.test"}),
    "a_more": tokens(acct("acct-a", organizations=[org(id="ws-extra", name="Extra")]), {"email": "a@example.test"}, "rt-a3"),
    "x": tokens(acct("ws-x"), {"email": "x@example.test"}),
}
# The workspace picker's answers for tokens that offer one (None cancels).
CHOICES = {"picker": ["acct-m", "ws-m1", "ws-m2", None], "team": ["acct-w", "ws-team", "ws-new", None],
           "a_more": ["acct-a", "ws-extra", None]}
ALL_IDS = ["acct-a", "acct-b", "acct-n", "acct-m", "ws-m1", "ws-m2", "acct-p", "ws-p2", "acct-w", "ws-team", "ws-new",
           "acct-i", "ws-id", "acct-l", "ws-1", "ws-3", "acct-o", "org-xyz", "ws-extra", "ws-x"]
AUTHORIZED: dict[str, Any] = {
    "failed": None,
    "all": {"accounts": [{"id": i} for i in ALL_IDS]},
    "narrow": {"accounts": [{"id": "acct-default"}], "default_account_id": "acct-default"},
    "narrow_to_listed": {"accounts": [{"id": "ws-m2"}, {"id": "ws-new"}], "default_account_id": "ws-m2"},
    "no_default": {"accounts": [{"id": "zzz"}]},
    "unparseable": {"accounts": []},
}


def _scenarios() -> list[dict]:
    scenarios = []

    def add(pool: str, token: str, **extra: Any) -> None:
        data = POOLS[pool]
        scenarios.append({"name": f"{pool}/{token}/" + ",".join(f"{k}={v}" for k, v in extra.items()),
                          "poolText": None if data is None else json.dumps(data, indent=2), "tokens": TOKENS[token],
                          "now": NOW, "slot": None, "choice": None, "authorized": None, "envOrg": None, **extra})

    for pool, token, authorized in itertools.product(POOLS, TOKENS, AUTHORIZED):
        for choice in CHOICES.get(token, [None]):
            add(pool, token, authorized=AUTHORIZED[authorized], choice=choice)
    for pool, data in POOLS.items():
        for slot, token in itertools.product(range(1, len(data["accounts"]) + 1) if data else (), TOKENS):
            add(pool, token, slot=slot, authorized=AUTHORIZED["narrow"])
    for env_org, token in itertools.product(("ws-m2", "unknown-ws", " acct-a "), ("picker", "a", "new")):
        add("two", token, envOrg=env_org, authorized=AUTHORIZED["narrow"])
    add("mixed", "legacy", slot=2, envOrg="ws-m2")
    # The pool changes during sign-in: a rotated legacy token, reordered rows, a removed or rebound row.
    # These reach every rung of the target lookup: record id, position hint, identity matcher.
    rotated = {**ROW_LEGACY, "refreshToken": "rt-l-rotated"}
    changes = {
        "rotated": [ROW_WS, rotated, ROW_A], "reordered": [ROW_A, ROW_LEGACY, ROW_WS], "removed": [ROW_WS, ROW_A],
        "rebound": [{**ROW_WS, "accountId": "acct-w", "accountIdSource": "token"}, ROW_LEGACY, ROW_A],
        "lookalike": [ROW_WS, {**ROW_LEGACY, "refreshToken": "rt-other", "addedAt": 11}, rotated],
        "moved_and_rotated": [ROW_A, ROW_WS, rotated],
    }
    for change, accounts in changes.items():
        text = json.dumps({**POOLS["mixed"], "accounts": accounts}, indent=2)
        for slot, token in itertools.product((1, 2, 3), ("team", "legacy", "a")):
            add("mixed", token, slot=slot, poolTextAtWrite=text, change=change)
    return scenarios


def _clear_pool_dir(path: str) -> None:
    directory, name = os.path.split(path)
    for entry in os.listdir(directory):
        if entry.startswith(name):
            os.unlink(os.path.join(directory, entry))


def _python_login(sc: dict, path: str, monkeypatch: pytest.MonkeyPatch) -> dict:
    _clear_pool_dir(path)
    if sc["poolText"] is not None:
        Path(path).write_text(sc["poolText"])
    if sc["envOrg"]:
        monkeypatch.setenv("CODEX_AUTH_ACCOUNT_ID", sc["envOrg"])
    else:
        monkeypatch.delenv("CODEX_AUTH_ACCOUNT_ID", raising=False)
    read = lambda: Path(path).read_text() if os.path.exists(path) else None  # noqa: E731
    snapshot = store.read_pool()
    expected = target = hint = None
    if sc["slot"]:
        hint = sc["slot"] - 1
        expected = snapshot["accounts"][hint]
        target = model.ref(expected)
    t = sc["tokens"]
    result_tokens = oauth.Tokens(t["access"], t["refresh"], t["expires"], t["idToken"])

    def prompt(_: str) -> str:
        offered = login.workspace_choices(claims.account_id_candidates(t["access"], t["idToken"])) or []
        ids = [c.account_id for c in offered]
        return "q" if sc["choice"] is None else str(ids.index(sc["choice"]) + 1)

    authorized = None if sc["authorized"] is None else oauth.parse_authorized_accounts(sc["authorized"])
    try:
        selection = login.resolve_login(result_tokens, expected, prompt=prompt, emit=lambda _: None,
                                        check_accounts=lambda _: authorized)
    except login._Cancelled:
        return {"cancelled": True, "text": read()}
    outcome: dict = {}
    if sc.get("poolTextAtWrite"):
        Path(path).write_text(sc["poolTextAtWrite"])

    def change(pool: dict) -> dict:
        revised, outcome["outcome"], outcome["index"] = login.apply_login(pool, result_tokens, selection, sc["now"],
                                                                         target=target, expected=expected, hint=hint)
        return revised

    try:
        store.transaction(change)
    except BackendError as error:
        return {"error": str(error), "text": read()}
    return {"text": read(), **outcome}


def test_pool_write_matches_upstream(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenarios = _scenarios()
    upstream_results = oracle.call("auth_login_many", temp_home, timeout=300, scenarios=scenarios)["results"]
    path = paths.pool_path()
    counts = {"inserted": 0, "updated": 0, "rebound": 0, "error": 0, "cancelled": 0}
    for sc, upstream in zip(scenarios, upstream_results, strict=True):
        python = _python_login(sc, path, monkeypatch)
        name = sc["name"]
        if "cancelled" in upstream or "error" in upstream:
            kind = "cancelled" if "cancelled" in upstream else "error"
            assert kind in python, (name, upstream, python)
            unchanged = sc.get("poolTextAtWrite") or sc["poolText"]
            assert python["text"] == unchanged, name  # Nothing saved.
            if not name.startswith("v1/"):  # Upstream's own pre-read saves a V1 file's migration.
                assert upstream["text"] == unchanged, name
            counts[kind] += 1
            continue
        assert "outcome" in python, (name, upstream, python)
        assert (python["outcome"], python["index"]) == (upstream["outcome"], upstream["accountIndex"]), name
        written = json.loads(python["text"])
        accounts = written["accounts"]
        assert [resolve_record_id(a) for a in accounts] == upstream["recordIds"], name
        if python["outcome"] == "inserted":
            assert accounts[python["index"]].pop("recordId") == upstream["recordIds"][python["index"]], name
        if name.startswith("unordered/"):
            assert written == json.loads(upstream["text"]), name
        else:
            assert serialize(written) == upstream["text"], name
        counts[python["outcome"]] += 1
    # Every branch is exercised: new rows, refreshes, workspace rebinds, refusals and cancels.
    assert all(counts.values()), counts
    print(f"{len(scenarios)} pool-write scenarios: {counts}")
