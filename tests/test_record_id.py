"""recordId derivation must equal codex-multi-auth's, byte for byte."""
from __future__ import annotations

import pytest

import oracle
from codex_swap.pool.record_id import derive_record_id, resolve_record_id

CASES = [
    {"addedAt": 1700000000000, "accountId": "acct-1", "email": "A@Example.test", "refreshToken": "rt-1"},
    {"addedAt": 1.5, "accountId": " acct-2\ufeff", "email": " MiXeD@Case.test\u00a0", "refreshToken": "\trt-2\n"},
    {"addedAt": 1e21, "refreshToken": "rt-3"},
    {"addedAt": 1e-7, "email": "x\x1c@example.test", "refreshToken": "rt-4\x85"},
    {"addedAt": None, "accountId": None, "email": None, "refreshToken": "rt-5"},
    {"addedAt": 0, "accountId": "İstanbul", "email": "ÜBER@example.test", "refreshToken": "rt-6"},
    {"addedAt": 1700000000000.0, "refreshToken": "rt-7", "recordId": "  stored-id  "},
    {"addedAt": 5, "refreshToken": "rt-8", "recordId": "   "},
    {"addedAt": 1e-5, "refreshToken": "rt-9"},
    {"addedAt": 1.2345678901234567e19, "refreshToken": "rt-10"},
    {"addedAt": 2**60, "refreshToken": "rt-11"},
    {"addedAt": -0.0000015, "refreshToken": "rt-12"},
]


@oracle.requires_oracle
@pytest.mark.parametrize("account", CASES, ids=range(len(CASES)))
def test_matches_upstream(account: dict, temp_home) -> None:
    expected = oracle.call("record_id", temp_home, account={k: v for k, v in account.items() if v is not None})
    assert derive_record_id(account) == expected["derived"]
    assert resolve_record_id(account) == expected["resolved"]


def test_stored_id_wins_and_blank_falls_back() -> None:
    assert resolve_record_id({"recordId": " keep ", "refreshToken": "x", "addedAt": 1}) == "keep"
    assert resolve_record_id({"recordId": " ", "refreshToken": "x", "addedAt": 1}).startswith("record:")
