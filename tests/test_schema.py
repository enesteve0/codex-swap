"""Pool normalize and serialize must match codex-multi-auth's reads and writes exactly."""
from __future__ import annotations

import json
import math
import random
from pathlib import Path
from typing import Any, Callable

import pytest

import oracle
from codex_swap.pool import paths
from codex_swap.pool.schema import MODEL_FAMILIES, clamp_index, normalize, serialize

FAMILIES = list(MODEL_FAMILIES)
FUTURE = 4102444800000  # 2100-01-01: always ahead of Date.now() in V1 migration
PAST = 1000
# Row keys upstream's V3 zod schema keeps (schemas.js:156-185); load strips the rest from valid files.
V3_ROW_KEYS = {
    "recordId", "accountId", "accountIdSource", "accountLabel", "email", "refreshToken", "accessToken", "expiresAt",
    "enabled", "addedAt", "lastUsed", "lastSwitchReason", "rateLimitResetTimes", "coolingDownUntil", "cooldownReason",
    "authInvalidatedAt", "authInvalidationErrorCode", "workspaces", "currentWorkspaceIndex", "codexCliMirror",
}


def row(token: object, **fields: object) -> dict:
    return {"refreshToken": token, **fields}


def pool(*rows: object, version: object = 3, **top: object) -> dict:
    return {"version": version, "accounts": list(rows), **top}


def tokens(result: dict) -> list:
    return [account["refreshToken"] for account in result["accounts"]]


def run(data: object) -> dict:
    """Python's answer in the oracle's shape: {"result": ...} or {"error": ...}."""
    try:
        return {"result": normalize(data)}
    except TypeError:
        return {"error": "TypeError"}


def run_parsed(data: object) -> dict:
    """run() on what JSON.parse yields: no container shared between rows, unlike generated pools."""
    return run(json.loads(json.dumps(data)))


def drop_none(value: Any) -> Any:
    """What serialize keeps: None-valued keys are omitted at every depth."""
    if isinstance(value, dict):
        return {key: drop_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [drop_none(item) for item in value]
    return value


def assert_same(python: dict, upstream: dict) -> None:
    upstream = {key: value for key, value in upstream.items() if key != "message"}
    assert python == upstream
    if python.get("result") is not None:
        # == ignores key order and 1 == 1.0 == True; the written text does not.
        assert serialize(python["result"]) == serialize(upstream["result"])


def strip_restore(result: dict | None) -> dict | None:
    return None if result is None else {key: value for key, value in result.items() if not key.startswith("restore")}


def is_none(result: object) -> bool:
    return result is None


Check = Callable[[Any], bool]
CASES: dict[str, tuple[object, Check]] = {
    # Shape and version
    "list": ([pool(row("a"))], is_none),
    "string": ("pool", is_none),
    "null": (None, is_none),
    "version_2": (pool(row("a"), version=2), is_none),
    "version_string": (pool(row("a"), version="3"), is_none),
    "version_true": (pool(row("a"), version=True), is_none),
    "version_float": (pool(row("a"), version=3.0), lambda r: r["version"] == 3 and tokens(r) == ["a"]),
    "accounts_object": ({"version": 3, "accounts": {"0": row("a")}}, is_none),
    "accounts_missing": ({"version": 3}, is_none),
    "empty": (pool(), lambda r: r == {"version": 3, "accounts": [], "activeIndex": 0,
                                      "activeIndexByFamily": dict.fromkeys(FAMILIES, 0)}),
    # V1 migration
    "v1_future_reset": (
        pool(row("a", rateLimitResetTime=FUTURE, rateLimitResetTimes={"codex": 5, "bad": "x"}, extra=1), version=1),
        lambda r: r["accounts"] == [{"refreshToken": "a", "extra": 1, "rateLimitResetTimes": {
            "codex": 5, **{family: FUTURE for family in FAMILIES if family != "codex"}}}]
        and list(r["accounts"][0])[-1] == "rateLimitResetTimes"),
    "v1_past_reset": (pool(row("a", rateLimitResetTime=PAST), version=1), lambda r: r["accounts"] == [row("a")]),
    "v1_string_reset": (pool(row("a", rateLimitResetTime=str(FUTURE)), version=1), lambda r: r["accounts"] == [row("a")]),
    "v1_hybrid_top_level": (
        pool(row("a"), row("b"), row("c"), version=1, activeIndex=1, activeIndexByFamily={"codex": 2, "gpt-5.1": "x"},
             pinnedAccountIndex=2, affinityGeneration=7),
        lambda r: r["activeIndexByFamily"] == {**dict.fromkeys(FAMILIES, 1), "codex": 2}
        and r["pinnedAccountIndex"] == 2 and r["affinityGeneration"] == 7),
    "v1_junk_rows": (pool(None, "x", [row("a")], row("b"), version=1, activeIndex=3),
                     lambda r: tokens(r) == ["b"] and r["activeIndex"] == 0),
    "v3_keeps_legacy_reset": (pool(row("a", rateLimitResetTime=FUTURE)), lambda r: r["accounts"] == [row("a", rateLimitResetTime=FUTURE)]),
    # Dedupe tiers
    "tier1_composite": (pool(row("a", accountId="acc", email="A@X.test", lastUsed=1),
                             row("b", accountId=" acc ", email="a@x.test ", lastUsed=2)), lambda r: tokens(r) == ["b"]),
    "tier2_email": (pool(row("a", email="a@x.test", lastUsed=2), row("b", email="A@x.test", accountId="acc", lastUsed=1)),
                    lambda r: tokens(r) == ["a"]),
    "tier2_two_account_ids": (pool(row("a", email="e@x", accountId="one"), row("b", email="e@x", accountId="two")),
                              lambda r: tokens(r) == ["a", "b"]),
    "tier2_blocked_for_third": (pool(row("a", email="e@x", accountId="one"), row("b", email="e@x", accountId="two"),
                                     row("c", email="e@x")), lambda r: tokens(r) == ["a", "b", "c"]),
    "tier3_refresh_token": (pool(row("t", lastUsed=5), row(" t ", email="a@x", lastUsed=1)), lambda r: tokens(r) == ["t"]),
    "tier3_account_conflict": (pool(row("t", accountId="one"), row("t", accountId="two")), lambda r: len(r["accounts"]) == 2),
    "tier3_email_conflict": (pool(row("t", email="a@x"), row("t", email="b@x")), lambda r: len(r["accounts"]) == 2),
    "tier3_token_only_ambiguous": (pool(row("t", accountId="one"), row("t", accountId="two"), row("t")),
                                   lambda r: len(r["accounts"]) == 3),
    "tier3_token_only_single_owner": (pool(row("t", accountId="one", lastUsed=1), row("t", lastUsed=2)),
                                      lambda r: r["accounts"] == [row("t", lastUsed=2)]),
    "tier4_unique_account_id": (pool(row("a", accountId="acc", lastUsed=1), row("b", accountId="acc", email="e@x", lastUsed=2)),
                                lambda r: tokens(r) == ["b"]),
    "tier4_email_conflict": (pool(row("a", accountId="acc", email="one@x"), row("b", accountId="acc", email="two@x")),
                             lambda r: tokens(r) == ["a", "b"]),
    "tier4_needs_candidate_email": (pool(row("a", accountId="acc", email="e@x"), row("b", accountId="acc")),
                                    lambda r: tokens(r) == ["a", "b"]),
    "tier4_not_unique": (pool(row("a", accountId="acc"), row("b", accountId="acc"), row("c", accountId="acc", email="e@x")),
                         lambda r: tokens(r) == ["a", "b", "c"]),
    "second_pass_merge": (pool(row("T", accountId="A"), row("U", email="e@x"), row("T", accountId="A", email="e@x", lastUsed=9)),
                          lambda r: r["accounts"] == [row("T", accountId="A", email="e@x", lastUsed=9)]),
    # Winner: higher lastUsed, then higher addedAt, then the later row; it takes the first slot
    "winner_last_used": (pool(row("a", email="e", lastUsed=2, addedAt=1), row("b", email="e", lastUsed=1, addedAt=9)),
                         lambda r: tokens(r) == ["a"]),
    "winner_added_at": (pool(row("a", email="e", lastUsed=1, addedAt=2), row("b", email="e", lastUsed=1, addedAt=1)),
                        lambda r: tokens(r) == ["a"]),
    "winner_later_on_tie": (pool(row("a", email="e", lastUsed=1, addedAt=1), row("b", email="e", lastUsed=1, addedAt=1)),
                            lambda r: tokens(r) == ["b"]),
    "winner_missing_is_zero": (pool(row("a", email="e", lastUsed=0, addedAt=1), row("b", email="e")), lambda r: tokens(r) == ["a"]),
    "winner_takes_first_slot": (pool(row("a", email="e", lastUsed=1), row("b"), row("a2", email="e", lastUsed=2)),
                                lambda r: tokens(r) == ["a2", "b"]),
    "junk_last_used_strings": (pool(row("a", email="e", lastUsed="9"), row("b", email="e", lastUsed="10")),
                               lambda r: tokens(r) == ["a"]),
    "junk_last_used_nan": (pool(row("a", email="e", lastUsed="abc"), row("b", email="e", lastUsed=5)), lambda r: tokens(r) == ["b"]),
    "junk_heap": (pool(row("a", email="e", lastUsed=[3]), row("b", email="e", lastUsed="x", addedAt=True),
                       row("c", email="e", lastUsed={}), row("d", email="e", lastUsed=" 3 ")), lambda r: len(r["accounts"]) == 1),
    # Selection follows the selected row by identity
    "active_after_dedupe": (pool(row("a", email="e", lastUsed=1), row("a2", email="e", lastUsed=2), row("b", email="f"), activeIndex=2),
                            lambda r: r["activeIndex"] == 1),
    "active_follows_merged_loser": (pool(row("a2", email="e", lastUsed=2), row("b", email="f"), row("a", email="E", lastUsed=1), activeIndex=2),
                                    lambda r: r["activeIndex"] == 0),
    "active_dropped_row": (pool(row("a"), row("b"), row(""), activeIndex=2), lambda r: r["activeIndex"] == 1),
    "active_account_id_without_email": (pool(row("a", accountId="acc"), row("b", accountId="other"), row(" ", accountId="acc"), activeIndex=2),
                                        lambda r: r["activeIndex"] == 0),
    "active_token_ambiguous": (pool(row("t", accountId="one"), row("t", accountId="two"), row("t"), activeIndex=2),
                               lambda r: r["activeIndex"] == 2),
    "active_float": (pool(row("a"), row("b"), row("c"), activeIndex=1.9), lambda r: r["activeIndex"] == 1),
    "active_negative": (pool(row("a"), row("b"), activeIndex=-3), lambda r: r["activeIndex"] == 0),
    "active_string": (pool(row("a"), row("b"), activeIndex="1"), lambda r: r["activeIndex"] == 0),
    "active_bool": (pool(row("a"), row("b"), activeIndex=True), lambda r: r["activeIndex"] == 0),
    "active_huge": (pool(row("a"), row("b"), row("c"), activeIndex=1e300), lambda r: r["activeIndex"] == 2),
    "family_indices": (
        pool(row("a", email="e", lastUsed=1), row("b"), row("a2", email="e", lastUsed=2), row("c"), activeIndex=3,
             activeIndexByFamily={"codex": 2, "gpt-5.1": 1.5, "gpt-5.2": "1", "codex-max": 99, "other": 0}),
        lambda r: r["activeIndexByFamily"] == {"gpt-5-codex": 2, "codex-max": 2, "codex": 0, "gpt-5.2": 2, "gpt-5.1": 1}),
    "family_points_past_kept_rows": (pool(row("a"), row("b"), row(" "), activeIndexByFamily={"codex": 50}),
                                     lambda r: r["activeIndexByFamily"]["codex"] == 1),
    "family_not_object": (pool(row("a"), row("b"), activeIndex=1, activeIndexByFamily=[0, 0]),
                          lambda r: r["activeIndexByFamily"] == dict.fromkeys(FAMILIES, 1)),
    # The pin is range-checked only
    "pin_kept": (pool(row("a"), row("b"), pinnedAccountIndex=1), lambda r: r["pinnedAccountIndex"] == 1),
    "pin_out_of_range": (pool(row("a"), row("b"), pinnedAccountIndex=2), lambda r: "pinnedAccountIndex" not in r),
    "pin_negative": (pool(row("a"), pinnedAccountIndex=-1), lambda r: "pinnedAccountIndex" not in r),
    "pin_negative_fraction": (pool(row("a"), pinnedAccountIndex=-0.5), lambda r: r["pinnedAccountIndex"] == 0),
    "pin_float": (pool(row("a"), row("b"), pinnedAccountIndex=1.9), lambda r: r["pinnedAccountIndex"] == 1),
    "pin_string": (pool(row("a"), row("b"), pinnedAccountIndex="1"), lambda r: "pinnedAccountIndex" not in r),
    "pin_bool": (pool(row("a"), row("b"), pinnedAccountIndex=True), lambda r: "pinnedAccountIndex" not in r),
    "pin_empty_pool": (pool(pinnedAccountIndex=0), lambda r: "pinnedAccountIndex" not in r),
    "pin_past_end_after_dedupe": (pool(row("a", email="e", lastUsed=1), row("a2", email="e", lastUsed=2), row("b"), pinnedAccountIndex=2),
                                  lambda r: "pinnedAccountIndex" not in r),
    "pin_is_a_position": (pool(row("a", email="e", lastUsed=1), row("a2", email="e", lastUsed=2), row("b"), pinnedAccountIndex=1),
                          lambda r: r["pinnedAccountIndex"] == 1 and tokens(r)[1] == "b"),
    # affinityGeneration: a safe integer >= 0, else dropped
    "generation_kept": (pool(row("a"), affinityGeneration=7), lambda r: r["affinityGeneration"] == 7),
    "generation_zero": (pool(row("a"), affinityGeneration=0), lambda r: r["affinityGeneration"] == 0),
    "generation_integral_float": (pool(row("a"), affinityGeneration=4.0), lambda r: type(r["affinityGeneration"]) is int),
    "generation_max_safe": (pool(row("a"), affinityGeneration=2**53 - 1), lambda r: r["affinityGeneration"] == 2**53 - 1),
    **{f"generation_{name}": (pool(row("a"), affinityGeneration=value), lambda r: "affinityGeneration" not in r)
       for name, value in [("negative", -1), ("fraction", 2.5), ("unsafe", 2**53), ("string", "4"), ("bool", True), ("null", None)]},
    # Rows without a usable refresh token are dropped (JS trim keeps U+0085)
    "blank_refresh_tokens": (pool(row(""), row("   "), row("\ufeff"), row(None), row(5), {"email": "x"}, row("\x85"), row("\u00a0ok")),
                             lambda r: tokens(r) == ["\x85", "\u00a0ok"]),
    # authInvalidatedAt survives only as a finite number above 0, and takes its error code with it
    "invalidation": (
        pool(row("a", authInvalidatedAt=5, authInvalidationErrorCode="x"), row("b", authInvalidatedAt=1.5),
             *(row(token, authInvalidatedAt=value, authInvalidationErrorCode="x")
               for token, value in [("c", 0), ("d", -1), ("e", "5"), ("f", None), ("g", True)]),
             row("h", authInvalidationErrorCode="orphan")),
        lambda r: r["accounts"][:2] == [row("a", authInvalidatedAt=5, authInvalidationErrorCode="x"), row("b", authInvalidatedAt=1.5)]
        and all(set(account) == {"refreshToken"} for account in r["accounts"][2:])),
    # Unknown keys: kept on rows, dropped at the top level
    "unknown_keys": (
        {"version": 3, "accounts": [row("a", workspaces=[{"id": "w", "enabled": True, "x": 1}], custom={"n": [1, None]},
                                        **{"10": 1, "2": 2})],
         "activeIndex": 0, "extra": True, "restoreEligible": True},
        lambda r: set(r) == {"version", "accounts", "activeIndex", "activeIndexByFamily"}
        and r["accounts"][0]["custom"] == {"n": [1, None]} and r["accounts"][0]["10"] == 1),
    # Upstream calls .trim() on a truthy accountId or email, so other types throw; falsy ones don't
    **{f"throws_{name}": (pool(row("a", **{field: value})), lambda r: r == "TypeError")
       for name, field, value in [("account_id_number", "accountId", 5), ("account_id_true", "accountId", True),
                                  ("account_id_list", "accountId", []), ("account_id_dict", "accountId", {}),
                                  ("email_number", "email", 7)]},
    "falsy_ids_and_dropped_rows_dont_throw": (pool(row("a", accountId=0, email=False), row("b", accountId=None, email=""),
                                                   row(" ", accountId=5)), lambda r: tokens(r) == ["a", "b"]),
}


@pytest.fixture(scope="module")
def oracle_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    home = tmp_path_factory.mktemp("oracle") / "home"
    (home / ".codex" / "multi-auth").mkdir(parents=True)
    return home


def oracle_normalize(home: Path, items: list) -> list[dict]:
    return json.loads(oracle.call("normalize_many", home, items=items)["json"])


@pytest.fixture(scope="module")
def case_results(oracle_home: Path) -> dict[str, dict]:
    return dict(zip(CASES, oracle_normalize(oracle_home, [data for data, _ in CASES.values()])))


@pytest.mark.parametrize("name", CASES)
def test_rule(name: str) -> None:
    data, check = CASES[name]
    outcome = run(data)
    assert check(outcome.get("result", outcome.get("error")))


@oracle.requires_oracle
@pytest.mark.parametrize("name", CASES)
def test_case_matches_upstream(name: str, case_results: dict[str, dict]) -> None:
    assert_same(run_parsed(CASES[name][0]), case_results[name])


def test_values_json_cannot_carry() -> None:
    """NaN, Infinity and ints past the float range (JSON.parse reads those as Infinity)."""
    rows = [row("a"), row("b")]
    for value in (math.nan, math.inf, 10**400):
        result = normalize(pool(*rows, activeIndex=value, activeIndexByFamily={"codex": value},
                                pinnedAccountIndex=value, affinityGeneration=value))
        assert result["activeIndex"] == 0 and result["activeIndexByFamily"]["codex"] == 0
        assert "pinnedAccountIndex" not in result and "affinityGeneration" not in result
        assert normalize(pool(row("a", authInvalidatedAt=value)))["accounts"] == [row("a")]
    assert normalize(pool(*rows, activeIndex=-math.inf))["activeIndex"] == 0
    assert [clamp_index(value, 3) for value in (math.nan, math.inf, -math.inf, 2.9, -0.5)] == [0, 2, 0, 2, 0]
    assert clamp_index(5, 0) == 0


# Randomized differential test: colliding identities, random indices and junk values.
ACCOUNT_IDS = ["acc-1", "acc-2", " acc-1 ", "ACC-1", "", "acc-3"]
EMAILS = ["a@x.test", "A@X.test ", "b@x.test", "\ufeffa@x.test", "", "\x85a@x.test", "İ@x.test", "i\u0307@x.test"]
TOKENS = ["rt-1", "rt-2", " rt-1", "rt-3", "", "  ", "rt-1\x85"]
TIMES = [0, 1, 2, 2, 5, 1000, 1.5, FUTURE]
JUNK_TIMES = ["9", "10", "abc", "", " 7 ", "0x10", "1e1", True, [], [3], [1, 2], {}, "\uffff", "\U0001f600", None]
JUNK = [None, True, False, 0, -1, 1.5, "", "x", "5", [], [3], {}, {"a": 1}]
INDICES = [0, 1, 2, 3, 7, -1, 1.9, -0.5, 1e300, "1", None, True, [], 2**53]


def pick(rng: random.Random, values: list[str], valid: bool) -> str:
    # Valid pools come back through the oracle's `load`, whose stdout tests/oracle.py splits with
    # str.splitlines (which also breaks at U+0085) and decodes with the locale encoding (not
    # UTF-8 on Windows), so they stay ASCII.
    return rng.choice([value for value in values if value.isascii()] if valid else values)


def random_row(rng: random.Random, version: object, valid: bool = False) -> object:
    """A pool row; `valid` rows pass upstream's V3 schema, apart from unknown keys."""
    if not valid and rng.random() < 0.05:
        return rng.choice([None, "row", 7, [], ["rt-1"]])
    account: dict[str, object] = {}
    if valid or rng.random() < 0.9:
        account["refreshToken"] = pick(rng, TOKENS, valid) if valid or rng.random() < 0.95 else rng.choice(JUNK)
    for key, choices in (("accountId", ACCOUNT_IDS), ("email", EMAILS)):
        if rng.random() < 0.6:
            account[key] = pick(rng, choices, valid)
    if not valid and rng.random() < 0.01:
        account["accountId"] = rng.choice([5, True, [], {}])
    for key in ("lastUsed", "addedAt"):
        roll = rng.random()
        if valid or roll < 0.75:
            account[key] = rng.choice(TIMES)
        elif roll < 0.9:
            account[key] = rng.choice(JUNK_TIMES)
    if rng.random() < 0.2:
        account["authInvalidatedAt"] = rng.choice([5, 1.5, 0, -1] if valid else [5, 1.5, 0, -1, "5", None, True])
    if rng.random() < 0.2:
        account["authInvalidationErrorCode"] = "invalid_grant"
    if version == 1 and rng.random() < 0.5:
        account["rateLimitResetTime"] = rng.choice([FUTURE, PAST, "x", None])
    if rng.random() < 0.3:
        account["rateLimitResetTimes"] = {"codex": rng.choice([FUTURE, PAST] if valid else [FUTURE, PAST, "x"]), "custom": 3}
    if rng.random() < 0.1:
        account["workspaces"] = [{"id": "w1", "enabled": True, "name": "Team"}]
    if rng.random() < 0.2:
        account["extra"] = rng.choice(JUNK)
    if not valid and rng.random() < 0.05:
        account["7"] = 1
    return dict(rng.sample(list(account.items()), len(account)))


def random_pool(rng: random.Random, valid: bool = False) -> object:
    roll = rng.random()
    if not valid and roll < 0.02:
        return rng.choice([None, [], "pool", 3])
    version = 3 if valid or roll < 0.65 else 1 if roll < 0.9 else rng.choice([3.0, 1.0, 2, "3", True, None])
    data: dict[str, object] = {"version": version, "accounts": [random_row(rng, version, valid) for _ in range(rng.randint(0, 8))]}
    if not valid and rng.random() < 0.03:
        data["accounts"] = {"0": data["accounts"]}
    if rng.random() < 0.85:
        data["activeIndex"] = rng.choice(INDICES)
    if rng.random() < 0.5:
        data["activeIndexByFamily"] = ({family: rng.choice(INDICES) for family in rng.sample([*FAMILIES, "other"], rng.randint(0, 6))}
                                       if rng.random() < 0.9 else rng.choice(JUNK))
    if rng.random() < 0.5:
        data["pinnedAccountIndex"] = rng.choice(INDICES)
    if rng.random() < 0.5:
        data["affinityGeneration"] = rng.choice([0, 3, 3.0, 2.5, -1, 2**53, 2**53 - 1, "4", None, True])
    if rng.random() < 0.2:
        data["extra"] = rng.choice(JUNK)
    return data


def crowded_pool(rng: random.Random) -> dict:
    """Many rows on few identities, so the newest-survivor heaps grow, go stale and sift."""
    rows = []
    for _ in range(rng.randint(8, 24)):
        account: dict[str, object] = {"refreshToken": rng.choice(["t1", "t2", "t3"])}
        for key, choices in (("accountId", ["a", "b"]), ("email", ["e@x", "E@x ", "f@x"])):
            if rng.random() < 0.5:
                account[key] = rng.choice(choices)
        for key in ("lastUsed", "addedAt"):
            account[key] = rng.choice([*TIMES, *JUNK_TIMES])
        rows.append(account)
    return pool(*rows, activeIndex=rng.randrange(len(rows)), pinnedAccountIndex=rng.randrange(len(rows)),
                activeIndexByFamily={family: rng.randrange(len(rows)) for family in FAMILIES})


RANDOM_POOLS = [*(random_pool(random.Random(f"pool-{seed}")) for seed in range(300)),
                *(crowded_pool(random.Random(f"crowded-{seed}")) for seed in range(100))]


@pytest.fixture(scope="module")
def random_results(oracle_home: Path) -> list[dict]:
    return oracle_normalize(oracle_home, RANDOM_POOLS)


@oracle.requires_oracle
def test_random_pools_match_upstream(random_results: list[dict]) -> None:
    outcomes = [run_parsed(data) for data in RANDOM_POOLS]
    for index, (python, upstream) in enumerate(zip(outcomes, random_results)):
        try:
            assert_same(python, upstream)
        except AssertionError as error:
            raise AssertionError(f"pool {index}: {json.dumps(RANDOM_POOLS[index])}") from error
    # The generator must actually reach the interesting paths.
    results = [outcome["result"] for outcome in outcomes if outcome.get("result")]
    assert sum("error" in outcome for outcome in outcomes) >= 3
    assert sum(outcome.get("result") is None and "error" not in outcome for outcome in outcomes) >= 10
    assert sum(len(result["accounts"]) >= 3 for result in results) >= 50
    assert sum("pinnedAccountIndex" in result for result in results) >= 20


@oracle.requires_oracle
def test_written_random_pools_keep_their_meaning(oracle_home: Path, random_results: list[dict]) -> None:
    """Upstream normalizes what serialize writes to the same pool, minus the omitted None keys."""
    written = [(index, json.loads(serialize(outcome["result"]))) for index, outcome in enumerate(map(run_parsed, RANDOM_POOLS))
               if outcome.get("result") is not None]
    reread = oracle_normalize(oracle_home, [data for _, data in written])
    for (index, _), upstream in zip(written, reread):
        assert upstream["result"] == drop_none(random_results[index]["result"]), f"pool {index}"


# Serialization: byte-identical to upstream's write, and read back by upstream's load.
SPECIAL = pool(
    row("rt\u2028\U0001f600\ufeff\x01\x1f\x7f\"\\/", email="é@x.test", lastUsed=1.5, addedAt=1e21, expiresAt=1e-7,
        a=1e-5, b=1.2345678901234567e19, c=5.0, d=-0.0, e=1.5e300, f=[], g={}, h=[[], [{}], [1, [2]]], i=True, j=False,
        k="\ud800", m="\ud83d\ude00", n=12345678901234567890, **{"10": 1, "2": 2, "01": 3, "4294967295": 4, "4294967294": 5}),
    activeIndex=0, affinityGeneration=2**53 - 1,
)


SAVED = {"special": SPECIAL, **{name: drop_none(run(data)["result"]) for name, (data, _) in CASES.items()
                                 if isinstance(run(data).get("result"), dict)}}


@oracle.requires_oracle
@pytest.mark.parametrize("name", SAVED)
def test_serialize_is_what_upstream_writes(name: str, temp_home: Path) -> None:
    storage = SAVED[name]
    oracle.call("save", temp_home, data=storage)
    assert Path(paths.pool_path()).read_bytes() == serialize(storage).encode("utf-8")


def test_serialize_rules() -> None:
    text = serialize({"version": 3, "a": None, "accounts": [{"refreshToken": "t", "email": None, "list": [None, 1]}]})
    assert text == '{\n  "version": 3,\n  "accounts": [\n    {\n      "refreshToken": "t",\n      "list": [\n        null,\n        1\n      ]\n    }\n  ]\n}'
    assert serialize({"n": 3.0, "m": -0.0}) == '{\n  "n": 3,\n  "m": 0\n}'
    for bad in (math.nan, math.inf, -math.inf, 10**400):
        with pytest.raises(ValueError):
            serialize({"x": [bad]})
    for bad_type in ({"x": (1, 2)}, {"x": {1: "a"}}):
        with pytest.raises(TypeError):
            serialize(bad_type)


VALID_POOLS = [random_pool(random.Random(f"valid-{seed}"), valid=True) for seed in range(25)]
JUNK_POOL = pool(row("a", email="e", lastUsed="9", extra=1), row("b", email="e", lastUsed="10"), row("c", accountId="x", lastUsed=[2]),
                 activeIndex=2, pinnedAccountIndex=1)


def v3_schema_view(storage: dict) -> dict:
    """What upstream's load keeps of a schema-valid pool: zod strips unknown row keys."""
    return {**storage, "accounts": [{key: value for key, value in account.items() if key in V3_ROW_KEYS}
                                    for account in storage["accounts"]]}


@oracle.requires_oracle
def test_upstream_loads_what_python_writes(temp_home: Path) -> None:
    expected = oracle_normalize(temp_home, [*VALID_POOLS, JUNK_POOL])
    target = Path(paths.pool_path())
    for data, upstream in zip(VALID_POOLS, expected):
        target.write_bytes(serialize(normalize(data)).encode("utf-8"))
        loaded = strip_restore(oracle.call("load", temp_home)["result"])
        assert loaded == v3_schema_view(drop_none(upstream["result"])), json.dumps(data)
    # A pool the schema rejects (string lastUsed) is normalized raw, so unknown keys survive.
    target.write_bytes(serialize(normalize(JUNK_POOL)).encode("utf-8"))
    loaded = strip_restore(oracle.call("load", temp_home)["result"])
    assert loaded == drop_none(expected[-1]["result"]) and loaded["accounts"][0]["extra"] == 1
    assert sum(len(normalize(data)["accounts"]) >= 2 for data in VALID_POOLS) >= 10
    assert any(set(account) - V3_ROW_KEYS for data in VALID_POOLS for account in normalize(data)["accounts"])
