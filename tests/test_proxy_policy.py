"""The router's rules against the pinned codex-multi-auth release, plus pure unit checks.

Both routers share one pool, so a rate-limit marker Python writes must be the key upstream's
router reads, and the other way round (tests/oracle.py runs upstream in a temporary home).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import oracle
from codex_swap import model
from codex_swap.pool import schema
from codex_swap.proxy import policy, wire
from codex_swap.usage import workspace_id

NOW = 1_764_400_000_000
WS = '["workspace","ws-a","gpt-5.2"]'


def saved(**extra: object) -> dict:
    return {"accountId": "ws-a", "email": "a@example.test", "refreshToken": "refresh-a", "accessToken": "access-a",
            "expiresAt": NOW + 3_600_000, "addedAt": 1, "workspaces": [{"id": "ws-a", "enabled": True}],
            "currentWorkspaceIndex": 0, **extra}


RATE_LIMIT_CASES = [
    # A confirmed quota 429: the family key, scoped to the serving workspace.
    {"account": saved(), "model": "gpt-6.2-sol", "retryAfterMs": 60_000},
    {"account": saved(), "model": "gpt-6.2-sol", "retryAfterMs": 60_000, "checkAt": NOW + 60_000},
    {"account": saved(), "model": "gpt-5.6-luna", "retryAfterMs": 5_000_000},  # capped at an hour
    {"account": saved(), "model": "gpt-6.2-sol", "retryAfterMs": 1500.7},
    {"account": saved(), "model": "gpt-6.2-sol", "retryAfterMs": 0},
    {"account": saved(), "model": "not-a-known-model", "retryAfterMs": 1000},
    # Luna Reserve is metered on its own key, and an ordinary limit doesn't block it.
    {"account": saved(), "model": "gpt-reserve", "retryAfterMs": 1000},
    {"account": saved(), "model": "gpt-reserve", "retryAfterMs": 1000, "checkModel": "gpt-6.2-sol"},
    {"account": saved(rateLimitResetTimes={WS: NOW + 5000}), "model": "gpt-reserve", "retryAfterMs": None},
    # Existing markers: legacy unscoped, another workspace, model keys, and max() merging.
    {"account": saved(rateLimitResetTimes={"gpt-5.2": NOW + 1000}), "model": "gpt-6.2-sol", "retryAfterMs": None},
    {"account": saved(rateLimitResetTimes={'["workspace","other","gpt-5.2"]': NOW + 1000}), "model": "gpt-6.2-sol",
     "retryAfterMs": None},
    {"account": saved(rateLimitResetTimes={'["workspace","ws-a","gpt-5.2:gpt-6.2-sol"]': NOW + 1000}),
     "model": "gpt-6.2-sol", "retryAfterMs": None},
    {"account": saved(rateLimitResetTimes={'["workspace","ws-a","gpt-5.2:gpt-6.2-sol"]': NOW + 1000}),
     "model": "gpt-6.2-sol", "retryAfterMs": None, "checkModel": "gpt-5.6-luna"},
    {"account": saved(rateLimitResetTimes={WS: NOW + 1_800_000}), "model": "gpt-6.2-sol", "retryAfterMs": 60_000},
    {"account": saved(rateLimitResetTimes={WS: NOW + 1000}), "model": "gpt-6.2-sol", "retryAfterMs": 60_000},
    # Rows without tracked workspaces, and a second selected workspace.
    {"account": saved(workspaces=None, currentWorkspaceIndex=None), "model": "gpt-6.2-sol", "retryAfterMs": 2000},
    {"account": saved(workspaces=[{"id": "ws-0", "enabled": True}, {"id": "ws-a", "enabled": True}],
                      currentWorkspaceIndex=1), "model": "gpt-6.2-sol", "retryAfterMs": 2000},
    # The other skip reasons, in upstream's order.
    {"account": saved(enabled=False, rateLimitResetTimes={WS: NOW + 1000}), "model": "gpt-6.2-sol", "retryAfterMs": None},
    {"account": saved(authInvalidatedAt=NOW - 1, coolingDownUntil=NOW + 1000), "model": "gpt-6.2-sol",
     "retryAfterMs": None},
    {"account": saved(coolingDownUntil=NOW + 1000, cooldownReason="auth-failure"), "model": "gpt-6.2-sol",
     "retryAfterMs": None},
    {"account": saved(coolingDownUntil=NOW + 1000, cooldownReason="network-error"), "model": "gpt-6.2-sol",
     "retryAfterMs": None},
    {"account": saved(coolingDownUntil=NOW + 1000), "model": "gpt-6.2-sol", "retryAfterMs": None},
    {"account": saved(coolingDownUntil=NOW, cooldownReason="auth-failure"), "model": "gpt-6.2-sol", "retryAfterMs": None},
    {"account": saved(rateLimitResetTimes={WS: NOW + 1000}, coolingDownUntil=NOW + 1000), "model": "gpt-6.2-sol",
     "retryAfterMs": None},
]


def _strip(account: dict) -> dict:
    return {name: value for name, value in account.items() if value is not None}


@oracle.requires_oracle
def test_quota_markers_and_skip_reasons_match_upstream(tmp_path: Path) -> None:
    cases = []
    for case in RATE_LIMIT_CASES:
        account = _strip(case["account"])
        cases.append({"account": account, "model": case["model"], "retryAfterMs": case["retryAfterMs"],
                      "workspaceId": workspace_id(account), "now": NOW, "checkAt": case.get("checkAt", NOW),
                      **({"checkModel": case["checkModel"]} if "checkModel" in case else {})})
    expected = oracle.call("proxy_rate_limits", tmp_path, cases=cases)["results"]
    for case, upstream in zip(cases, expected):
        account = copy.deepcopy(case["account"])
        if case["retryAfterMs"] is not None:
            policy.mark_rate_limited(account, case["retryAfterMs"], upstream["family"], case["model"],
                                     case["workspaceId"], NOW)
        reason = policy.skip_reason(account, upstream["family"], case.get("checkModel", case["model"]), case["checkAt"])
        assert upstream["family"] == policy.model_family(case["model"])
        assert (account.get("rateLimitResetTimes", {}), reason) == (upstream["times"], upstream["reason"]), case


DECISION_CASES = [
    {"headers": {"retry-after-ms": "1500"}, "body": ""},
    {"headers": {"retry-after-ms": "abc", "retry-after": "2"}, "body": ""},
    {"headers": {"retry-after": "60"}, "body": ""},
    {"headers": {"retry-after": " 1.5 "}, "body": ""},
    {"headers": {"retry-after": "0"}, "body": ""},
    {"headers": {"retry-after": "Wed, 21 Oct 2099 07:28:00 GMT"}, "body": ""},
    {"headers": {"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, "body": ""},
    {"headers": {"retry-after": "soon"}, "body": ""},
    {"headers": {}, "body": '{"error":{"retry_after_ms":2500.5}}'},
    {"headers": {}, "body": '{"error":{"retry_after":"3"}}'},
    {"headers": {}, "body": json.dumps({"error": {"type": "usage_limit_reached", "resets_at": NOW // 1000 + 120}})},
    {"headers": {}, "body": json.dumps({"error": {"reset_at": NOW + 5000}})},
    {"headers": {}, "body": '{"error":{"resets_at":1}}'},
    {"headers": {}, "body": '{"error":{"retry_after_ms":NaN}}'},
    {"headers": {}, "body": "not json"},
    {"headers": {}, "body": '{"error":"flat"}'},
    {"headers": {}, "body": "[1]"},
    {"headers": {}, "body": '{"code":" usage_limit_reached "}'},
    {"headers": {}, "body": '{"code":5,"error":{"code":"rate_limit_exceeded"}}'},
    {"headers": {}, "body": '{"error":{"code":"token_invalidated","message":" Your authentication token has been invalidated. "}}'},
    {"headers": {}, "body": '{"message":"Invalidated OAuth token","error":{"message":"nested"}}'},
    {"headers": {}, "body": '{"error":{"message":"  "}}'},
]


@oracle.requires_oracle
def test_rejection_parsing_matches_upstream(tmp_path: Path) -> None:
    """Upstream's token-invalidation body (buildTokenInvalidationBody) is not compared: Codex Swap never
    sends Codex that 401 (docs/PYTHON-PORT.md)."""
    expected = oracle.call("proxy_decisions", tmp_path, cases=DECISION_CASES, now=NOW)["results"]
    for case, upstream in zip(DECISION_CASES, expected):
        ours = {"headerMs": policy.retry_after_header_ms(case["headers"], NOW),
                "bodyMs": policy.retry_after_body_ms(case["body"], NOW),
                "code": policy.error_code(case["body"]), "invalidation": policy.is_token_invalidation(case["body"])}
        assert ours == {key: upstream[key] for key in ours}, case


@pytest.mark.parametrize("body, quota", [
    ('{"error":{"type":"usage_limit_reached","message":"Fixture is at quota"}}', True),
    ('{"error":{"code":"usage_limit_reached"}}', True),
    ('{"error":{"code":"insufficient_quota"}}', True),
    ('{"detail":"Your usage limit has been reached"}', False),  # "has been" is not the phrase
    ('{"detail":"Usage limit exceeded for this plan"}', True),
    ('{"detail":"quota_exhausted"}', True),
    ('{"error":{"code":"rate_limit_exceeded","message":"usage limit reached"}}', False),  # a code decides
    ('{"error":{"message":"Model is at capacity"}}', False),
    ("usage-limit-reached", True),
    ("", False),
])
def test_only_quota_429s_count_as_quota(body: str, quota: bool) -> None:
    assert policy.is_quota_429(429, body) is quota
    assert policy.is_quota_429(503, body) is False


def test_selection_starts_at_the_cursor_and_skips_tried_and_blocked_accounts() -> None:
    rows = [saved(accountId=f"ws-{n}", recordId=f"r{n}", workspaces=None) for n in range(4)]
    rows[2]["enabled"] = False
    pool = {"accounts": rows, "activeIndex": 0, "activeIndexByFamily": {"gpt-5.2": 1}}
    skips: dict[str, str] = {}
    assert policy.choose(pool, "gpt-5.2", "m", set(), skips, NOW)[0] == 1
    assert policy.choose(pool, "codex", "m", set(), skips, NOW)[0] == 0  # falls back to activeIndex
    tried = {'["r1", "ws-1"]'}
    assert policy.choose(pool, "gpt-5.2", "m", tried, skips, NOW)[0] == 3
    assert skips == {'["r2", "ws-2"]': "disabled"}  # by account, not by slot
    assert policy.skips_by_slot({"accounts": rows[::-1]}, skips) == {1: "disabled"}
    assert policy.skips_by_slot({"accounts": rows[:2]}, skips) == {}
    assert policy.skips_by_slot(None, skips) == {}
    assert policy.eligible_count(pool, "gpt-5.2", "m", NOW) == 3
    assert policy.choose({**pool, "pinnedAccountIndex": 2}, "gpt-5.2", "m", set(), skips, NOW) is None


def test_a_pin_retries_through_a_network_cooldown_but_not_others() -> None:
    cooling = saved(coolingDownUntil=NOW + 1000, cooldownReason="network-error")
    assert policy.skip_reason(cooling, "codex", None, NOW) == "cooling-down:network-error"
    assert policy.skip_reason(cooling, "codex", None, NOW, pinned=True) is None
    assert policy.skip_reason({**cooling, "cooldownReason": "auth-failure"}, "codex", None, NOW, pinned=True) == \
        "cooling-down:auth-failure"


REQUEST_MODELS = [None, "", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-5.6-luna", "gpt-reserve", "gpt-5-codex",
                  "gpt-5.1-codex-max", "codex-mini-latest", "gpt-5.1", "gpt-5", "not-a-known-model"]


def _cursor_pool(**extra: object) -> dict:
    rows = [saved(accountId=f"ws-{n}", refreshToken=f"refresh-{n}") for n in range(3)]
    return schema.normalize({"version": 3, "accounts": rows, "activeIndex": 0, **extra})  # as read_pool sees it


CURSOR_CASES = [
    {"pool": _cursor_pool(activeIndex=2, activeIndexByFamily={"codex": 0, "gpt-5.2": 1}), "family": "gpt-5.2",
     "servedIndex": 2},
    {"pool": _cursor_pool(activeIndex=1), "family": "gpt-5.2", "servedIndex": 0},
    {"pool": _cursor_pool(activeIndexByFamily={"gpt-5.2": 2, "codex-max": 1}), "family": "codex", "servedIndex": 1},
    {"pool": _cursor_pool(activeIndex=1, activeIndexByFamily={"codex": 2}, affinityGeneration=4), "family": "codex",
     "servedIndex": 0},
]


@oracle.requires_oracle
def test_request_families_and_cursor_fields_match_upstream(tmp_path: Path) -> None:
    upstream = oracle.call("proxy_cursor", tmp_path, models=REQUEST_MODELS, cases=CURSOR_CASES)
    assert [policy.model_family(model) for model in REQUEST_MODELS] == upstream["families"]
    # No model upstream knows, and no fallback, leaves the gpt-5.2 family.
    assert upstream["profileFamilies"] == upstream["mappedFamilies"] == [policy.RESPONSES_FAMILY]
    for case, expected in zip(CURSOR_CASES, upstream["results"]):
        pool = copy.deepcopy(case["pool"])
        assert policy.cursor(pool, case["family"]) == expected["start"]
        assert policy.move_cursor(pool, pool["accounts"][case["servedIndex"]], case["family"], NOW) is True
        assert (pool["activeIndex"], pool["activeIndexByFamily"]) == (expected["activeIndex"], expected["activeIndexByFamily"])
        assert [row.get("lastSwitchReason") for row in pool["accounts"]] == expected["lastSwitchReasons"]
        assert pool.get("affinityGeneration") == case["pool"].get("affinityGeneration")
        assert pool["accounts"][case["servedIndex"]]["lastUsed"] == NOW


def test_the_cursor_is_left_alone_when_it_already_points_there_or_a_pin_is_set() -> None:
    pool = _cursor_pool(activeIndexByFamily={"gpt-5.2": 1})
    assert policy.move_cursor(pool, pool["accounts"][1], "gpt-5.2", NOW) is False
    pinned = _cursor_pool(pinnedAccountIndex=1)
    assert policy.move_cursor(pinned, pinned["accounts"][0], "gpt-5.2", NOW) is False
    assert "lastSwitchReason" not in pinned["accounts"][0]


# A `coswap run` session's account: upstream's forced pin, named by identity (model.identity)


def test_the_effective_pin_is_the_session_account_over_the_stored_pin() -> None:
    pool = _cursor_pool(pinnedAccountIndex=0)
    third = model.identity(pool["accounts"][2])
    assert policy.effective_pin(pool) == policy.Pin(0)
    assert policy.effective_pin(pool, third) == policy.Pin(2, forced=True)
    assert policy.effective_pin(_cursor_pool()) is None
    assert policy.effective_pin(_cursor_pool(), third) == policy.Pin(2, forced=True)
    # A session account that has left the pool is still a pin: no index, never automatic mode.
    gone = '["record:gone", "ws-gone"]'
    assert policy.effective_pin(pool, gone) == policy.Pin(None, forced=True)
    assert policy.effective_pin(None, gone) == policy.Pin(None, forced=True)
    # Found by identity in this read, wherever a reorder put it.
    moved = {**pool, "accounts": pool["accounts"][::-1]}
    assert policy.effective_pin(moved, third) == policy.Pin(0, forced=True)


def test_a_session_account_alone_is_chosen_and_counted_as_a_pin() -> None:
    rows = [saved(accountId=f"ws-{n}", recordId=f"r{n}", workspaces=None) for n in range(3)]
    pool = {"accounts": rows, "activeIndex": 0, "pinnedAccountIndex": 0}
    forced = model.identity(rows[2])
    skips: dict[str, str] = {}
    assert policy.choose(pool, "gpt-5.2", "m", set(), skips, NOW, forced) == (2, rows[2])
    assert policy.eligible_count(pool, "gpt-5.2", "m", NOW, forced) == 1
    # Tried once: nothing else is offered, the stored pin included.
    assert policy.choose(pool, "gpt-5.2", "m", {forced}, skips, NOW, forced) is None
    # As a pin, it rides out its own network-error cooldown on an automatic pool.
    rows[2].update(coolingDownUntil=NOW + 1000, cooldownReason="network-error")
    automatic = {"accounts": rows, "activeIndex": 0}
    assert policy.choose(automatic, "gpt-5.2", "m", set(), skips, NOW, forced) == (2, rows[2])
    assert policy.eligible_count(automatic, "gpt-5.2", "m", NOW, forced) == 1
    # Gone: nothing at all, never another account.
    assert policy.choose(automatic, "gpt-5.2", "m", set(), skips, NOW, '["gone", ""]') is None
    assert policy.eligible_count(automatic, "gpt-5.2", "m", NOW, '["gone", ""]') == 0


def test_a_session_account_never_moves_the_cursor() -> None:
    pool = _cursor_pool(activeIndexByFamily={"gpt-5.2": 0, "codex": 0})
    before = copy.deepcopy(pool)
    served = pool["accounts"][2]
    assert policy.move_cursor(pool, served, "gpt-5.2", NOW, model.identity(served)) is False
    assert pool == before
    assert policy.move_cursor(pool, served, "gpt-5.2", NOW) is True  # the control: automatic mode moves it


def test_a_forced_pin_keeps_upstreams_remedy_and_pin_source() -> None:
    disabled = policy.pinned_unavailable(1, {1: "disabled"}, None, NOW, forced=True)["error"]
    assert disabled == {
        "message": "Pinned account 2 is currently unavailable (disabled); the pin was set by this session's launcher, "
                   "so relaunch to select a different account.",
        "code": "codex_pinned_account_unavailable", "pinnedAccountIndex": 1, "reason": "disabled",
        "pin_source": "forced", "reset_at": None, "retry_after_ms": None, "account_skip_reasons": {"1": "disabled"}}
    gone = policy.pinned_unavailable(None, {0: "rate-limited"}, NOW + 5000, NOW, forced=True)["error"]
    assert gone["message"] == ("The pinned account is currently unavailable (missing); the pin was set by this "
                               "session's launcher, so relaunch to select a different account.")
    assert (gone["pinnedAccountIndex"], gone["reason"], gone["reset_at"], gone["retry_after_ms"]) == (
        None, "missing", None, None)
    assert policy.pinned_unavailable(0, {0: "disabled"}, None, NOW)["error"]["pin_source"] == "manual"


def test_cooldowns_follow_upstream() -> None:
    account = saved(coolingDownUntil=NOW + 600_000, cooldownReason="network-error")
    policy.mark_auth_cooldown(account, policy.AUTH_FAILURE_COOLDOWN_MS, NOW)  # never shortens
    assert (account["coolingDownUntil"], account["cooldownReason"]) == (NOW + 600_000, "network-error")
    policy.mark_network_cooldown(account, NOW)  # markAccountCoolingDown overwrites
    assert (account["coolingDownUntil"], account["cooldownReason"]) == (NOW + 6000, "network-error")
    policy.mark_invalidated(account, "token_invalidated", NOW)
    assert (account["authInvalidatedAt"], account["coolingDownUntil"], account["cooldownReason"]) == (
        NOW, NOW + 300_000, "auth-failure")


def test_a_pin_that_needs_sign_in_names_the_account_and_the_remedy() -> None:
    body = policy.needs_sign_in(2, saved(email=" a@example.test "), {2: policy.AUTH_INVALIDATION_MARKER, 0: "disabled"})
    assert body == {"error": {
        "message": "Account 3 (a@example.test) needs sign-in — run coswap add 3", "code": "codex_pinned_account_unavailable",
        "pinnedAccountIndex": 2, "reason": policy.AUTH_INVALIDATION_MARKER, "pin_source": "manual", "reset_at": None,
        "retry_after_ms": None, "account_skip_reasons": {"0": "disabled", "2": policy.AUTH_INVALIDATION_MARKER}}}
    forced = policy.needs_sign_in(0, saved(email="evil\x1b[2J@example.test"), {}, forced=True)["error"]
    assert (forced["message"], forced["pin_source"]) == (
        "Account 1 (evil [2J@example.test) needs sign-in — run coswap add 1", "forced"), "terminal controls stripped"
    for email in (None, "  "):
        assert policy.needs_sign_in(0, saved(email=email), {})["error"]["message"] == (
            "Account 1 needs sign-in — run coswap add 1")


def test_a_login_a_401_invalidated_in_automatic_mode_says_what_the_next_request_does() -> None:
    skips = {1: policy.AUTH_INVALIDATION_MARKER}
    assert policy.signed_out(1, saved(), skips, moves_on=True) == {"error": {
        "message": "Account 2 (a@example.test) needs sign-in — run coswap add 2. Your next request uses another account.",
        "code": "codex_account_needs_sign_in", "accountIndex": 1, "reason": policy.AUTH_INVALIDATION_MARKER,
        "account_skip_reasons": {"1": policy.AUTH_INVALIDATION_MARKER}}}
    assert policy.signed_out(1, saved(email=None), skips, moves_on=False)["error"]["message"] == (
        "Account 2 needs sign-in — run coswap add 2")


def test_a_pin_that_is_also_codexs_own_login_names_the_remedy() -> None:
    body = policy.codex_own_login(0, saved(email="evil\x1b[2J@example.test"), {0: policy.CODEX_LOGIN}, forced=True)
    assert body == {"error": {
        "message": "Account 1 (evil [2J@example.test) is also Codex's own sign-in, which Codex refreshes itself; sign it "
                   "in again with coswap add 1 to give the pool its own login.",
        "code": "codex_pinned_account_unavailable", "pinnedAccountIndex": 0, "reason": policy.CODEX_LOGIN,
        "pin_source": "forced", "reset_at": None, "retry_after_ms": None,
        "account_skip_reasons": {"0": policy.CODEX_LOGIN}}}


def test_error_bodies_say_what_to_do() -> None:
    pinned = policy.pinned_unavailable(1, {1: "rate-limited"}, NOW + 90_000, NOW)["error"]
    assert pinned["message"] == ("Pinned account 2 is currently unavailable (rate-limited); the cached rate limit will be "
                                 "rechecked at 2025-11-29T07:08:10.000Z; switch to another account or return to "
                                 "automatic mode in Codex Swap.")
    assert (pinned["retry_after_ms"], pinned["account_skip_reasons"]) == (90_000, {"1": "rate-limited"})
    disabled = policy.pinned_unavailable(0, {0: "disabled"}, NOW + 1, NOW)["error"]
    assert (disabled["reset_at"], disabled["retry_after_ms"]) == (None, None)
    exhausted = policy.pool_exhausted("rate-limit", 5000, {1: "rate-limited", 0: "disabled"})["error"]
    assert (exhausted["code"], list(exhausted["account_skip_reasons"])) == ("codex_runtime_rotation_pool_exhausted", ["0", "1"])


def test_the_terminal_scanner_reads_events_across_chunks() -> None:
    def complete(*chunks: bytes) -> bool:
        scanner = wire.TerminalScanner()
        for chunk in chunks:
            scanner.push(chunk)
        return scanner.complete()

    done = b'data: {"type":"response.completed","response":{}}\n\n'
    assert complete(done[:9], done[9:30], done[30:])
    assert complete(done.replace(b"\n", b"\r\n"))
    assert complete(b'data: {"type":\ndata: "response.failed"}\n\n')  # one event, two data lines
    assert complete(b'data: {"type":"response.done","response":{"status":"incomplete"}}')  # no trailing blank line
    assert complete(b'data: {"type":"error","error":{"code":"x"}}\n\n')
    assert not complete(b'data: {"type":"response.output_text.delta","delta":"response.completed"}\n\n')
    assert not complete(b'data: {"type":"response.done","response":{"status":"in_progress"}}\n\n')
    assert not complete(b"data: [DONE]\n\n", b": keep-alive\n\n")
    assert not complete(b"")


def test_request_and_response_headers_are_filtered() -> None:
    sent = wire.outbound_headers({"Host": "127.0.0.1", "Content-Encoding": "zstd", "Content-Length": "9", "TE": "trailers",
                                  "Authorization": "Bearer local", "Accept": "text/event-stream"}, "tok", "ws")
    assert dict(sent) == {"Accept": "text/event-stream", "authorization": "Bearer tok", "chatgpt-account-id": "ws",
                          "OpenAI-Beta": "responses=experimental", "originator": "codex_cli_rs"}
    back = wire.client_headers({"Content-Encoding": "br", "Transfer-Encoding": "chunked", "X-Request-Id": "1",
                                "x-codex-multi-auth-account-email": "a@example.test"})
    assert dict(back) == {"X-Request-Id": "1"}
