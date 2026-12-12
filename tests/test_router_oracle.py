"""What each router does when the backend revokes a login, against codex-multi-auth's real router
(docs/ARCHITECTURE.md, "What Codex is told"; docs/PYTHON-PORT.md, "Dead logins").

Both routers run on the same fixture pool in automatic mode, each in front of a fake upstream on
127.0.0.1 that answers a revoked login's 401 (driver.mjs `router_session` with `rejections`), and the
helpers of tests/test_session_pin.py compare which accounts each request reached and what was saved.
"""
from __future__ import annotations

import json
from pathlib import Path

import oracle
from codex_swap.proxy import policy
from test_session_pin import account, disk, home, our_router, upstream_router, write  # noqa: F401

pytestmark = oracle.requires_oracle

INVALIDATED = {"status": 401, "body": {"error": {"message": "Your authentication token has been invalidated.",
                                                 "code": "token_invalidated"}}}


def test_an_invalidation_401_ends_the_request_in_both_routers_and_the_next_one_skips_the_login(home: Path) -> None:
    """Both accounts revoked. Each router presents one account's token per request, never a second one in
    the same request (upstream's guard against a cascade of invalidations), marks that login, and sends
    the next request to the other account. The answer is the one difference: upstream's 401, Codex Swap's
    400, since Codex answers a 401 by refreshing its own login and retrying."""
    rows = [account("a"), account("b")]
    rejections = {row["accessToken"]: INVALIDATED for row in rows}
    write(rows)
    theirs = upstream_router(home, forced=None, kinds=("responses", "responses"), rejections=rejections)
    marked_theirs = [(row.get("authInvalidatedAt") is not None, row.get("authInvalidationErrorCode"))
                     for row in disk()["accounts"]]
    write(rows)
    ours = our_router(home, None, kinds=("responses", "responses"), rejections=rejections)
    marked_ours = [(row.get("authInvalidatedAt") is not None, row.get("authInvalidationErrorCode"))
                   for row in disk()["accounts"]]
    for results in (theirs, ours):
        assert [len(r["served"]) for r in results] == [1, 1], "one account's token per request"
        assert sorted(r["served"][0] for r in results) == ["a", "b"], "the next request skips the marked login"
    assert marked_theirs == marked_ours == [(True, "token_invalidated")] * 2
    assert [r["status"] for r in theirs] == [401, 401]
    assert [json.loads(r["body"])["error"]["code"] for r in theirs] == ["token_invalidated"] * 2
    assert [r["status"] for r in ours] == [400, 400]
    assert [json.loads(r["body"])["error"] for r in ours] == [
        {"message": "Account 1 (fixture-a@example.test) needs sign-in — run coswap add 1. Your next request uses "
                    "another account.", "code": "codex_account_needs_sign_in", "accountIndex": 0,
         "reason": policy.AUTH_INVALIDATION_MARKER, "account_skip_reasons": {"0": policy.AUTH_INVALIDATION_MARKER}},
        {"message": "Account 2 (fixture-b@example.test) needs sign-in — run coswap add 2",
         "code": "codex_account_needs_sign_in", "accountIndex": 1, "reason": policy.AUTH_INVALIDATION_MARKER,
         "account_skip_reasons": {"0": policy.AUTH_INVALIDATION_MARKER, "1": policy.AUTH_INVALIDATION_MARKER}}]
