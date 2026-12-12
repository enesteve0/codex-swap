"""A `coswap run` session's account against codex-multi-auth's real router (docs/ARCHITECTURE.md,
"Launcher and router").

Upstream's runtime router has an ephemeral per-invocation pin, `forcedAccountIndex` (issue #623): it
takes precedence over the stored `switch` pin for that router, picks deterministically, never moves a
cursor and fails with `codex_pinned_account_unavailable`. Codex Swap's router ports it as
`start_proxy(session_account=<identity>)`. Each case runs upstream's router (driver.mjs
`router_session`, started with `forcedAccountIndex`) and Codex Swap's on the same fixture pool, each in
front of a fake upstream on 127.0.0.1, and compares which account served, the failure body and what
reached the disk. Upstream answers an unavailable pin with 503; Codex Swap answers 429 by design
(Codex retries a 503 about 30 times), so the status is compared as that known difference.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

import oracle
from codex_swap import model
from codex_swap.pool import paths, store
from codex_swap.proxy import start_proxy
from test_proxy import FakeUpstream, call, turn
from test_proxy import reply as fake_reply

pytestmark = oracle.requires_oracle

QUOTA_KEY = '["workspace","fixture-{}","gpt-5.2"]'


def now_ms() -> int:
    return int(time.time() * 1000)


def account(name: str, **extra: Any) -> dict[str, Any]:
    return {"accountId": f"fixture-{name}", "recordId": f"fixture-{name}", "email": f"fixture-{name}@example.test",
            "refreshToken": f"refresh-fixture-{name}", "accessToken": f"access-fixture-{name}",
            "expiresAt": now_ms() + 3_600_000, "lastUsed": 0, "addedAt": 100, "enabled": True, **extra}


def write(accounts: list[dict], **selection: Any) -> None:
    path = Path(paths.pool_path())
    path.write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0, "affinityGeneration": 5,
                                **selection}), encoding="utf-8")


def selection(pool: dict) -> dict:
    """The selection a forced pin must leave alone, plus the marks a cursor move stamps."""
    return {"pinnedAccountIndex": pool.get("pinnedAccountIndex"), "activeIndex": pool.get("activeIndex"),
            "activeIndexByFamily": pool.get("activeIndexByFamily"), "affinityGeneration": pool.get("affinityGeneration"),
            "rows": [(row.get("lastSwitchReason"), row.get("lastUsed")) for row in pool["accounts"]]}


def disk() -> dict:
    pool = store.read_pool()
    assert pool
    return pool


def name_of(token: str) -> str:
    return token.removeprefix("access-fixture-")


@pytest.fixture
def home(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    # Both routers run on the fixture pool only.
    assert Path(paths.pool_path()).resolve().is_relative_to(temp_home.resolve())
    return temp_home


def upstream_router(home: Path, forced: int | None, kinds: tuple[str, ...] = ("responses",),
                    rejections: dict[str, dict] | None = None) -> list[dict]:
    """codex-multi-auth's router with `forcedAccountIndex`: each request's status, body and the
    accounts it reached, after its saves have settled. `rejections` maps an access token to the
    {status, body} the fake upstream answers it with."""
    results = []
    with oracle.session("router_session", home, forcedAccountIndex=forced, rejections=rejections or {}) as router:
        assert router.read()["event"] == "ready"
        for number, kind in enumerate(kinds):
            done = router.send(cmd="request", id=f"r{number}", kind=kind)
            assert router.send(cmd="settle")["settled"]
            results.append({"status": done["status"], "body": done["body"],
                            "served": [name_of(entry["token"]) for entry in done["upstream"]]})
        router.close()
    return results


def our_router(home: Path, forced: dict | str | None, kinds: tuple[str, ...] = ("responses",),
               rejections: dict[str, dict] | None = None) -> list[dict]:
    """Codex Swap's router with `session_account` (an identity, or a row's identity), and the same
    `rejections` as upstream_router's."""
    fake = FakeUpstream()
    for token, rejection in (rejections or {}).items():
        fake.behaviors[token] = fake_reply(rejection["status"], rejection["body"])
    fake.start()
    identity = model.identity(forced) if isinstance(forced, dict) else forced
    handle = start_proxy(upstream_base=fake.base_url, pool_path=paths.pool_path(), codex_home=str(home / ".codex"),
                         session_account=identity)
    results = []
    try:
        for kind in kinds:
            before = len(fake.requests)
            reply = turn(handle, "turn") if kind == "responses" else call(handle, "/models", method="GET")
            results.append({"status": reply.status, "body": reply.body.decode(),
                            "served": [name_of(r["token"]) for r in fake.requests[before:]]})
    finally:
        handle.stop()
        fake.stop()
    return results


def test_a_session_account_wins_over_the_stored_pin_as_upstreams_forced_pin_does(home: Path) -> None:
    rows = [account("a"), account("b"), account("c")]
    write(rows, pinnedAccountIndex=0)
    before = selection(disk())
    theirs = upstream_router(home, forced=2, kinds=("responses", "models"))
    assert [(r["status"], r["served"]) for r in theirs] == [(200, ["c"]), (200, ["c"])]
    assert selection(disk()) == before

    write(rows, pinnedAccountIndex=0)
    ours = our_router(home, rows[2], kinds=("responses", "models"))
    assert [(r["status"], r["served"]) for r in ours] == [(200, ["c"]), (200, ["c"])]
    assert selection(disk()) == before


def test_a_session_account_on_an_automatic_pool_moves_no_cursor_as_upstreams_does(home: Path) -> None:
    """a, the cursor account, is at its limit, so a request without the forced pin is served by another
    account out of turn, which moves the cursor (the control; upstream's selector and Codex Swap's
    simpler cursor walk may pick different accounts). With the forced pin on c, c serves and nothing
    moves, in both routers."""
    limited = account("a", rateLimitResetTimes={QUOTA_KEY.format("a"): now_ms() + 600_000})
    rows = [limited, account("b"), account("c")]
    families = {"codex": 0, "gpt-5.2": 0}

    write(rows, activeIndexByFamily=families)
    before = selection(disk())
    control = upstream_router(home, forced=None)
    assert control[0]["served"] in (["b"], ["c"])
    assert selection(disk()) != before, "the control: an unforced request out of turn writes the selection"
    write(rows, activeIndexByFamily=families)
    assert our_router(home, None)[0]["served"] == ["b"]
    assert selection(disk()) != before

    write(rows, activeIndexByFamily=families)
    assert [r["served"] for r in upstream_router(home, forced=2, kinds=("responses", "models"))] == [["c"], ["c"]]
    assert selection(disk()) == before
    write(rows, activeIndexByFamily=families)
    assert [r["served"] for r in our_router(home, rows[2], kinds=("responses", "models"))] == [["c"], ["c"]]
    assert selection(disk()) == before


def test_an_unavailable_session_account_fails_closed_with_upstreams_payload(home: Path) -> None:
    rows = [account("a"), account("b", enabled=False), account("c")]
    write(rows)
    before = selection(disk())
    theirs = upstream_router(home, forced=1)[0]
    write(rows)
    ours = our_router(home, rows[1])[0]
    assert (theirs["status"], ours["status"]) == (503, 429), "upstream's 503 is Codex Swap's 429 by design"
    assert theirs["served"] == ours["served"] == [], "never another account"
    assert json.loads(ours["body"]) == json.loads(theirs["body"])
    assert json.loads(ours["body"])["error"]["pin_source"] == "forced"
    assert selection(disk()) == before


def test_a_session_account_that_left_the_pool_fails_closed_as_upstreams_missing_pin_does(home: Path) -> None:
    """Upstream names its forced pin by index, so a pin past the end is "missing" at that index. Codex
    Swap names it by identity, so an account that left has no index: upstream's own "The pinned
    account" sentence, with the same reason, source and remedy."""
    rows = [account("a"), account("b"), account("c")]
    write(rows)
    theirs = json.loads(upstream_router(home, forced=5)[0]["body"])["error"]
    ours = our_router(home, model.identity(account("gone")))[0]
    error = json.loads(ours["body"])["error"]
    assert (ours["status"], ours["served"]) == (429, [])
    same = ("code", "reason", "pin_source", "reset_at", "retry_after_ms")
    assert {k: error[k] for k in same} == {k: theirs[k] for k in same} == {
        "code": "codex_pinned_account_unavailable", "reason": "missing", "pin_source": "forced", "reset_at": None,
        "retry_after_ms": None}
    assert (theirs["pinnedAccountIndex"], error["pinnedAccountIndex"]) == (5, None)
    assert theirs["message"] == ("Pinned account 6 is currently unavailable (missing); the pin was set by this "
                                 "session's launcher, so relaunch to select a different account.")
    assert error["message"] == ("The pinned account is currently unavailable (missing); the pin was set by this "
                                "session's launcher, so relaunch to select a different account.")


@pytest.mark.parametrize("mode", ["pinned", "automatic"])
def test_session_requests_change_no_selection_field_on_disk(home: Path, mode: str) -> None:
    """Several requests on both routes, with the forced account out of turn: pinnedAccountIndex, every
    cursor, activeIndex, affinityGeneration and every row's lastSwitchReason and lastUsed stay as they
    were, in upstream's router and in Codex Swap's."""
    rows = [account("a"), account("b"), account("c")]
    extra: dict[str, Any] = {"activeIndexByFamily": {"codex": 0, "gpt-5.2": 0}, "activeIndex": 0}
    if mode == "pinned":
        extra["pinnedAccountIndex"] = 0
    kinds = ("responses", "models", "responses")
    write(rows, **extra)
    before = selection(disk())
    assert all(r["served"] == ["b"] for r in upstream_router(home, forced=1, kinds=kinds))
    after_theirs = selection(disk())
    write(rows, **extra)
    assert all(r["served"] == ["b"] for r in our_router(home, rows[1], kinds=kinds))
    assert before == after_theirs == selection(disk())
