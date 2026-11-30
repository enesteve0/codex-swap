"""Pool reorders while routers run on the pool (model.swap and model.move; docs/ARCHITECTURE.md,
"Pool reorders").

The gate tests run codex-multi-auth's real router (driver.mjs `router_session`) on the fixture
pool in front of a fake upstream. One request is held at the upstream, so the router's account
manager from before the write is still serving it; the reorder is written through the pool
transaction; then the held request finishes, so that pre-write manager saves. Every gate test
first checks the router's save log for that save: a manager holding the old order, merging with
the new order under the lock, after the write. A run in which the stale save never fired fails.

The held request finishes before the router's next request, as it does when one Codex session
streams a long turn while the user reorders. If the router serves another request first, it
rebuilds its manager and redirects the in-flight request's saves to the new one, so in a pinned
pool no stale save happens (test_a_rebuilt_router_takes_over_the_in_flight_save). In automatic
mode the in-flight request still saves its cursor through the old manager, by identity.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

import oracle
from codex_swap import model
from codex_swap.auth.claims import CLAIM_PATH
from codex_swap.auth.login import Selection, apply_login
from codex_swap.auth.oauth import Tokens
from codex_swap.backend import BackendError
from codex_swap.local import LocalBackend
from codex_swap.pool import store
from codex_swap.pool.record_id import resolve_record_id
from codex_swap.pool.schema import MODEL_FAMILIES

Edit = Callable[[dict], dict]


def now_ms() -> int:
    return int(time.time() * 1000)


def account(name: str) -> dict[str, Any]:
    return {"accountId": f"fixture-{name}", "recordId": f"fixture-{name}", "email": f"fixture-{name}@example.test",
            "refreshToken": f"refresh-fixture-{name}", "accessToken": f"access-fixture-{name}",
            "expiresAt": now_ms() + 3_600_000, "lastUsed": 0, "addedAt": 100, "enabled": True}


A, B, C = account("a"), account("b"), account("c")


def jwt(payload: dict) -> str:
    return "eyJhbGciOiJub25lIn0." + base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode() + ".sig"


def sign_in_d(pool: dict) -> dict:
    """The login write for a new account (what `add` saves): appended, selection untouched."""
    tokens = Tokens(access=jwt({CLAIM_PATH: {"chatgpt_account_id": "fixture-d"}}), refresh="refresh-fixture-d",
                    expires=now_ms() + 3_600_000, id_token=jwt({"email": "fixture-d@example.test"}))
    revised, outcome, _ = apply_login(pool, tokens, Selection(), now_ms())
    assert outcome == "inserted"
    return revised


def ref_named(pool: dict, name: str) -> model.AccountRef:
    return model.ref(next(row for row in pool["accounts"] if row["accountId"] == f"fixture-{name}"))


def bumped(edit: Edit) -> Edit:
    """`edit` plus the generation bump a reorder must not make (the control)."""
    return lambda pool: {**edit(pool), "affinityGeneration": pool.get("affinityGeneration", 0) + 1}


def write_pool(**selection: Any) -> None:
    store.transaction(lambda _: {"version": 3, "accounts": [dict(A), dict(B), dict(C)], "activeIndex": 0,
                                 "affinityGeneration": 5, **selection})


def names(pool: dict) -> str:
    return "".join(row["accountId"].removeprefix("fixture-") for row in pool["accounts"])


def named(pool: dict, slot: object) -> str | None:
    return pool["accounts"][slot]["accountId"].removeprefix("fixture-") if isinstance(slot, int) else None


def record_ids(pool: dict) -> list[str]:
    return [resolve_record_id(row) for row in pool["accounts"]]


def name_of(token: str, pool: dict) -> str:
    return next(named(pool, i) for i, row in enumerate(pool["accounts"]) if row["accessToken"] == token) or ""


# The reorders of [a, b, c]: the pinned account each is tested with, its pool writes (the last
# one is where the control adds the bump), the order it leaves, and where the stale save of a
# pre-write manager puts the pin when the reorder bumps the generation.
SCENARIOS: dict[str, tuple[str, list[Edit], str, str | None]] = {
    "swap": ("a", [lambda pool: model.swap(pool, model.ref(A), model.ref(C))], "cba", "c"),
    "move": ("a", [lambda pool: model.move(pool, model.ref(A), 3)], "bca", "c"),
    # `add --slot 2`: the login write appends, then a move inserts. A pin on the last row.
    "insert": ("c", [sign_in_d, lambda pool: model.move(pool, ref_named(pool, "d"), 2)], "adbc", None),
    # Removing a row above the pin. Since this gate, `remove` leaves the generation alone here.
    "remove": ("c", [lambda pool: model.mutate(pool, "remove", model.ref(A), now_ms())], "bc", "b"),
}


@dataclass
class Run:
    held: str  # the account the held request reached
    before: dict  # the pool the router loaded
    written: dict  # the pool after the reorder
    settled: dict  # the save log once the held request's saves finished
    next: str  # the account the next Responses request reached
    models: str | None  # the account the next codex-family request (/models) reached, if it reached one
    final: dict
    affinity: list[dict]  # every change the router made to its session affinity
    held_saves: int = 0  # how many saves the router had made when the held request reached the upstream
    next_token: str = ""  # the access token the next Responses request reached the upstream with


def run_router(home: Path, edits: list[Edit], *, reply: str, release_first: bool = True, native: bool = False,
               session: str | None = None, write: Callable[[], None] | None = None) -> Run:
    """Hold a request, write `edits` (or run `write`, such as a command that writes the pool), let the
    held request finish, then send two more.

    `native` runs the router in the app router's mode; `session` sends the held and the next
    Responses request as one session."""
    with oracle.session("router_session", home, nativeOpenai=native) as router:
        assert router.read()["event"] == "ready"
        held = router.send(cmd="request", id="held", kind="responses", hold=True, session=session)
        before = store.read_pool()
        if write is not None:
            write()
        for edit in edits:
            store.transaction(edit)
        written = store.read_pool()
        if release_first:
            router.send(cmd="release", id="held", reply=reply)
            settled = router.send(cmd="settle", after=held["saveCount"])
            following = router.send(cmd="request", id="next", kind="responses", session=session)
        else:
            following = router.send(cmd="request", id="next", kind="responses", session=session)
            router.send(cmd="release", id="held", reply=reply)
            settled = router.send(cmd="settle", after=held["saveCount"])
        models = router.send(cmd="request", id="models", kind="models")
        result = router.close()
    final = store.read_pool()
    assert before and written and final
    assert following["status"] == models["status"] == 200, (following, models)
    [served] = [hit["token"] for hit in following["upstream"] if hit["input"] == "next"]
    listed = [hit["token"] for hit in models["upstream"]]  # native mode may answer from its catalog
    return Run(name_of(held["token"], before), before, written, settled, name_of(served, final),
               name_of(listed[-1], final) if listed else None, final, result["affinity"], held["saveCount"], served)


def stale_save(run: Run) -> dict:
    """The one save by a router manager that loaded the pool before the write and merged with
    the write under the lock, which must have succeeded and kept the written order."""
    assert run.settled["settled"], "the router's saves did not finish"
    old, new = record_ids(run.before), record_ids(run.written)
    found = [save for save in run.settled["saves"]
             if save["proposed"]["order"] == old and save["disk"] and save["disk"]["order"] == new]
    assert len(found) == 1, f"no pre-write manager saved after the write: {run.settled['saves']}"
    assert found[0]["persisted"] and found[0]["saved"]["order"] == new
    return found[0]


def saved_name(save: dict, field: str, family: str | None = None) -> str | None:
    """Which account (by name) a save wrote into a pointer field."""
    saved = save["saved"]
    slot = saved[field][family] if family else saved[field]
    return saved["order"][slot].removeprefix("fixture-") if isinstance(slot, int) else None


# The gate: codex-multi-auth's router (oracle)

# scripts/codex.js runs the router as Codex's model provider; the app router may run it in
# native OpenAI mode, where /models is answered from the account catalog rather than the pin.
MODES = pytest.mark.parametrize("native", [False, True], ids=["provider", "native"])


@oracle.requires_oracle
@MODES
@pytest.mark.parametrize("name", SCENARIOS)
def test_a_reorder_survives_the_save_of_a_router_loaded_before_it(temp_home: Path, name: str, native: bool) -> None:
    pinned, edits, order, _ = SCENARIOS[name]
    write_pool(pinnedAccountIndex="abc".index(pinned), activeIndexByFamily={family: 0 for family in MODEL_FAMILIES})
    run = run_router(temp_home, edits, reply="break", native=native)
    assert run.held == pinned
    save = stale_save(run)
    assert saved_name(save, "pinnedAccountIndex") == pinned
    # The active index and every family cursor name the same accounts as the write did, which
    # (apart from a removal's cursors on the removed row) are the accounts they named before it.
    cursors = {family: named(run.written, run.written["activeIndexByFamily"][family]) for family in MODEL_FAMILIES}
    if name != "remove":
        assert cursors == {family: named(run.before, run.before["activeIndexByFamily"][family]) for family in MODEL_FAMILIES}
    assert {family: saved_name(save, "activeIndexByFamily", family) for family in MODEL_FAMILIES} == cursors
    assert {family: named(run.final, run.final["activeIndexByFamily"][family]) for family in MODEL_FAMILIES} == cursors
    assert saved_name(save, "activeIndex") == named(run.final, run.final["activeIndex"]) == named(run.written, run.written["activeIndex"])
    assert names(run.final) == order
    assert named(run.final, run.final["pinnedAccountIndex"]) == pinned
    assert run.final["affinityGeneration"] == 5
    assert run.next == pinned
    if not native:
        assert run.models == pinned


@oracle.requires_oracle
@MODES
@pytest.mark.parametrize("name", SCENARIOS)
def test_a_generation_bump_lets_that_save_re_point_the_pin(temp_home: Path, name: str, native: bool) -> None:
    """The control: the same run with the bump shows the hazard, proving the stale save is staged."""
    pinned, edits, order, hazard = SCENARIOS[name]
    write_pool(pinnedAccountIndex="abc".index(pinned), activeIndexByFamily={family: 0 for family in MODEL_FAMILIES})
    run = run_router(temp_home, [*edits[:-1], bumped(edits[-1])], reply="break", native=native)
    assert named(run.written, run.written["pinnedAccountIndex"]) == pinned
    save = stale_save(run)
    assert saved_name(save, "pinnedAccountIndex") == hazard
    assert names(run.final) == order
    assert named(run.final, run.final.get("pinnedAccountIndex")) == hazard
    if hazard:
        assert run.next == hazard
        if not native:
            assert run.models == hazard


@oracle.requires_oracle
@pytest.mark.parametrize("bump", [False, True], ids=["no-bump", "bump"])
def test_family_cursors_keep_their_accounts_through_that_save(temp_home: Path, bump: bool) -> None:
    """Without a pin the generation makes no difference: the stale save only writes cursors,
    which merge by identity. The move gives every account a new index, so a cursor written by
    slot would name another account. Automatic mode's own pick varies (pid offset, hybrid
    scores) and follows slot order after a reorder, so each cursor is checked against the
    account that served its family."""
    write_pool(activeIndex=1, activeIndexByFamily={family: 1 for family in MODEL_FAMILIES} | {"gpt-5.2": 2})
    rotate: Edit = lambda pool: model.move(pool, model.ref(A), 3)  # noqa: E731
    run = run_router(temp_home, [bumped(rotate) if bump else rotate], reply="ok")
    assert names(run.written) == "bca"
    assert named(run.written, run.written["activeIndexByFamily"]["gpt-5.2"]) == "c"
    assert named(run.written, run.written["activeIndexByFamily"]["codex"]) == "b"
    save = stale_save(run)
    # It wrote what the held request did: gpt-5.2 moved to the account that served it, codex untouched.
    assert saved_name(save, "activeIndexByFamily", "gpt-5.2") == run.held
    assert saved_name(save, "activeIndexByFamily", "codex") == "b"
    assert names(run.final) == "bca"
    assert named(run.final, run.final["activeIndexByFamily"]["gpt-5.2"]) == run.next
    assert named(run.final, run.final["activeIndexByFamily"]["codex"]) == run.models
    assert "pinnedAccountIndex" not in run.final


@oracle.requires_oracle
@pytest.mark.parametrize("bump", [False, True], ids=["no-bump", "bump"])
def test_a_reorder_drops_session_affinity_without_a_bump(temp_home: Path, bump: bool) -> None:
    """Session affinity remembers an account index per session. codex-multi-auth's own delete
    bumps the generation to clear it, but its router also clears it whenever the account list
    changes (runtime-rotation-proxy.js, "Reorders change index-based pins/affinity"). The slot
    the held request remembered is dropped before the session's next request either way."""
    write_pool(activeIndexByFamily={family: 0 for family in MODEL_FAMILIES})
    rotate: Edit = lambda pool: model.move(pool, model.ref(A), 3)  # noqa: E731  every index changes
    run = run_router(temp_home, [bumped(rotate) if bump else rotate], reply="ok", session="thread")
    stale_save(run)
    stale = {"op": "remember", "session": "thread", "index": names(run.before).index(run.held)}
    fresh = {"op": "remember", "session": "thread", "index": names(run.final).index(run.next)}
    assert stale in run.affinity and fresh in run.affinity
    start, end = run.affinity.index(stale), len(run.affinity) - 1 - run.affinity[::-1].index(fresh)
    assert start < end and {"op": "clear"} in run.affinity[start:end], run.affinity


@oracle.requires_oracle
def test_a_rebuilt_router_takes_over_the_in_flight_save(temp_home: Path) -> None:
    """In a pinned pool, if the router serves another request after the write first, it rebuilds
    its manager and sends the held request's saves to the new one (runtime-rotation-proxy.js
    responseStateTarget; a pinned success saves nothing): no pre-write manager saves, so even a
    bumped reorder keeps its pin here."""
    write_pool(pinnedAccountIndex=0, activeIndexByFamily={family: 0 for family in MODEL_FAMILIES})
    run = run_router(temp_home, [bumped(SCENARIOS["swap"][1][0])], reply="break", release_first=False)
    old = record_ids(run.before)
    assert run.settled["settled"]
    assert [save for save in run.settled["saves"] if save["proposed"]["order"] == old] == []
    assert named(run.final, run.final["pinnedAccountIndex"]) == "a"
    assert (run.next, run.models) == ("a", "a")


@oracle.requires_oracle
@pytest.mark.parametrize("name", SCENARIOS)
def test_a_reordered_pool_loads_in_codex_multi_auth_with_the_same_identities(temp_home: Path, name: str) -> None:
    pinned, edits, order, _ = SCENARIOS[name]
    write_pool(pinnedAccountIndex="abc".index(pinned),
               activeIndexByFamily={family: 0 for family in MODEL_FAMILIES} | {"codex": 1, "gpt-5.2": 2})
    for edit in edits:
        store.transaction(edit)
    ours = store.read_pool()
    loaded = oracle.call("load", temp_home)["result"]
    assert loaded == oracle.call("normalize", temp_home, data=ours)["result"]
    assert names(loaded) == order and record_ids(loaded) == record_ids(ours)
    for field in ("pinnedAccountIndex", "activeIndex", "activeIndexByFamily", "affinityGeneration"):
        assert loaded.get(field) == ours.get(field), field
    assert named(loaded, loaded["pinnedAccountIndex"]) == pinned


# `add --slot N` over another account (model.replace): the occupant's removal and the move, in one
# transaction. The pinned account, the writes, the order left, the pin after a pre-write manager's
# stale save, and the generation left: unchanged whenever the pin survives, like a reorder.
REPLACE_SCENARIOS: dict[str, tuple[str, list[Edit], str, str, int]] = {
    # A new account over the occupant of slot 1, above the pin: no bump, and the pin keeps c.
    "above-the-pin": ("c", [sign_in_d, lambda pool: model.replace(pool, ref_named(pool, "a"), ref_named(pool, "d"), 1,
                                                                  now_ms())], "dbc", "c", 5),
    # A new account over slot 2, below the pin: the pin survives, so no bump either.
    "below-the-pin": ("a", [sign_in_d, lambda pool: model.replace(pool, ref_named(pool, "b"), ref_named(pool, "d"), 2,
                                                                  now_ms())], "adc", "a", 5),
}


@oracle.requires_oracle
@MODES
@pytest.mark.parametrize("name", REPLACE_SCENARIOS)
def test_an_add_slot_overwrite_survives_the_save_of_a_router_loaded_before_it(temp_home: Path, name: str,
                                                                              native: bool) -> None:
    pinned, edits, order, kept, generation = REPLACE_SCENARIOS[name]
    write_pool(pinnedAccountIndex="abc".index(pinned), activeIndexByFamily={family: 0 for family in MODEL_FAMILIES})
    run = run_router(temp_home, edits, reply="break", native=native)
    save = stale_save(run)
    assert saved_name(save, "pinnedAccountIndex") == kept == pinned
    assert names(run.final) == order and named(run.final, run.final["pinnedAccountIndex"]) == pinned
    assert run.final["affinityGeneration"] == generation
    assert run.next == pinned


@oracle.requires_oracle
@MODES
@pytest.mark.parametrize("bump", [False, True], ids=["no-bump", "bump"])
def test_an_add_slot_overwrite_that_moves_an_account_across_the_pin_keeps_it(temp_home: Path, native: bool,
                                                                              bump: bool) -> None:
    """Signing in again to an account above the pin with `--slot` naming an account below it: the
    occupant's removal and the move shift the pin's index, as a reorder does. Without a bump the pin
    keeps its account; the control shows that a bump (the removal's own rule below the pin) would
    let a manager loaded before the write re-apply the new index to its old list."""
    write_pool(pinnedAccountIndex=1, activeIndexByFamily={family: 0 for family in MODEL_FAMILIES})
    edit: Edit = lambda pool: model.replace(pool, model.ref(C), model.ref(A), 3, now_ms())  # noqa: E731
    run = run_router(temp_home, [bumped(edit) if bump else edit], reply="break", native=native)
    assert names(run.written) == "ba" and named(run.written, run.written["pinnedAccountIndex"]) == "b"
    assert run.written["affinityGeneration"] == (6 if bump else 5)
    save = stale_save(run)
    kept = "a" if bump else "b"
    assert saved_name(save, "pinnedAccountIndex") == kept
    assert named(run.final, run.final["pinnedAccountIndex"]) == kept
    assert run.next == kept


@oracle.requires_oracle
@pytest.mark.parametrize("name", REPLACE_SCENARIOS)
def test_an_add_slot_overwrite_loads_in_codex_multi_auth(temp_home: Path, name: str) -> None:
    pinned, edits, order, _, generation = REPLACE_SCENARIOS[name]
    write_pool(pinnedAccountIndex="abc".index(pinned),
               activeIndexByFamily={family: 0 for family in MODEL_FAMILIES} | {"codex": 2})
    for edit in edits:
        store.transaction(edit)
    ours = store.read_pool()
    loaded = oracle.call("load", temp_home)["result"]
    assert loaded == oracle.call("normalize", temp_home, data=ours)["result"]
    assert names(loaded) == order and record_ids(loaded) == record_ids(ours)
    assert named(loaded, loaded["pinnedAccountIndex"]) == pinned and loaded["affinityGeneration"] == generation


# The backend methods (the dashboard and CLI's entry points)

def test_the_backend_reorders_through_the_transaction_and_re_matches_each_target() -> None:
    write_pool(pinnedAccountIndex=0, activeIndexByFamily={family: 0 for family in MODEL_FAMILIES} | {"gpt-5.2": 1})
    backend = LocalBackend()
    backend.swap(model.ref(A), model.ref(C))
    backend.move(model.ref(B), 1)
    saved = store.read_pool()
    assert names(saved) == "bca"
    assert (named(saved, saved["pinnedAccountIndex"]), named(saved, saved["activeIndexByFamily"]["gpt-5.2"])) == ("a", "b")
    assert saved["affinityGeneration"] == 5
    text = Path(store.paths.pool_path()).read_text(encoding="utf-8")
    stale = {**B, "accountId": "fixture-elsewhere"}
    with pytest.raises(BackendError, match="changed"):
        backend.swap(model.ref(stale), model.ref(A))
    with pytest.raises(BackendError, match="changed"):
        backend.move(model.ref(stale), 2)
    with pytest.raises(BackendError, match="from 1 to 3"):
        backend.move(model.ref(A), 4)
    assert Path(store.paths.pool_path()).read_text(encoding="utf-8") == text, "a refused edit saves nothing"


def test_the_backend_refuses_a_reorder_without_saved_accounts() -> None:
    with pytest.raises(BackendError, match="no saved accounts"):
        LocalBackend().swap(model.ref(A), model.ref(B))
