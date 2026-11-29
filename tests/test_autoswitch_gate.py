"""The auto-switch engine's two pool writes against codex-multi-auth's real router (oracle).

`model.mutate("autoswitch")` pins the engine's target and bumps the generation; the
`"restore-auto"` op hands an engine-owned pin back to automatic selection. Both run through the
staged stale save of tests/test_reorder.py: codex-multi-auth's router holds a request at a fake
upstream, the op is written through the pool transaction, then the held request finishes, so the
router's account manager from before the write saves after it. No request reaches the router in
between (`run_router`'s release-first order), so every save after the write comes from a manager
that loaded the pool before it. Each test first finds that save, so a run where it never fired
fails.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import oracle
from codex_swap import model
from codex_swap.pool import store
from codex_swap.pool.schema import MODEL_FAMILIES
from test_reorder import A, B, C, MODES, Run, named, run_router, write_pool

def FAMILIES_AT(slot: int) -> dict[str, int]:  # noqa: N802 - reads as a constant at the call sites
    return {family: slot for family in MODEL_FAMILIES}

EXPIRED_MARKER = {"codex": 1}  # a past deadline: the target is routable, and the op keeps the marker


def accounts_named(name: str) -> dict:
    return {"a": A, "b": B, "c": C}[name]


def autoswitch_to(name: str, *, bump: bool = True):
    def edit(pool: dict) -> dict:
        revised = model.mutate(pool, "autoswitch", model.ref(accounts_named(name)), time.time() * 1000)
        if not bump:
            revised["affinityGeneration"] = pool.get("affinityGeneration", 0)
        return revised
    return edit


def restore_to(name: str, *, bump: bool = True):
    def edit(pool: dict) -> dict:
        revised = model.mutate(pool, "restore-auto", model.ref(accounts_named(name)), time.time() * 1000)
        if not bump:
            revised["affinityGeneration"] = pool.get("affinityGeneration", 0)
        return revised
    return edit


def selection(pool: dict) -> dict:
    """The fields driver.mjs records for every save, read from a pool."""
    return {"order": [row["recordId"] for row in pool["accounts"]], "pinnedAccountIndex": pool.get("pinnedAccountIndex"),
            "activeIndex": pool.get("activeIndex"), "activeIndexByFamily": pool.get("activeIndexByFamily"),
            "affinityGeneration": pool.get("affinityGeneration")}


def stale_save(run: Run) -> dict:
    """The save a pre-write manager made after the op: it merged with the written pool under the
    lock and was persisted. With release-first no request reached the router after the write."""
    assert run.settled["settled"], "the router's saves did not finish"
    found = [save for save in run.settled["saves"]
             if save["seq"] > run.held_saves and save["disk"] == selection(run.written)]
    assert len(found) == 1, f"no pre-write manager saved after the write: {run.settled['saves']}"
    assert found[0]["persisted"]
    return found[0]


def slot_name(save_part: dict, slot: object) -> str | None:
    return save_part["order"][slot].removeprefix("fixture-") if isinstance(slot, int) else None


@oracle.requires_oracle
@MODES
@pytest.mark.parametrize("start", ["automatic", "pinned"])
def test_an_autoswitch_survives_the_save_of_a_router_loaded_before_it(temp_home: Path, native: bool, start: str) -> None:
    """After the pre-write manager's save, the pin names the engine's target, every cursor follows
    it, and the router's next requests go there. A pinned success saves nothing, so the pinned start
    ends its held request in a broken stream."""
    store.transaction(lambda _: {"version": 3, "accounts": [dict(A), dict(B), {**C, "rateLimitResetTimes": EXPIRED_MARKER}],
                                 "activeIndex": 0, "affinityGeneration": 5, "activeIndexByFamily": FAMILIES_AT(0),
                                 **({"pinnedAccountIndex": 0} if start == "pinned" else {})})
    run = run_router(temp_home, [autoswitch_to("c")], reply="ok" if start == "automatic" else "break", native=native)
    # Automatic mode's own pick varies (pid offset, hybrid scores); a pin sends it to a.
    assert run.held == "a" if start == "pinned" else run.held in ("a", "b", "c")
    save = stale_save(run)
    # The manager loaded the pool before the write: its codex cursor, which a Responses request
    # does not move, still names account a.
    assert slot_name(save["proposed"], save["proposed"]["activeIndexByFamily"]["codex"]) == "a"
    assert slot_name(save["saved"], save["saved"]["pinnedAccountIndex"]) == "c"
    # The held request's own rotation, made before the write, merges in by identity: in automatic
    # mode the router may have moved the Responses family's cursor to the account it served, and
    # stamped that account "rotation". The pin decides routing either way.
    rotated = run.held if start == "automatic" else "c"
    saved_cursors = {family: slot_name(save["saved"], slot) for family, slot in save["saved"]["activeIndexByFamily"].items()}
    assert saved_cursors.pop("gpt-5.2") in {"c", rotated}
    assert set(saved_cursors.values()) == {"c"}
    assert named(run.final, run.final["pinnedAccountIndex"]) == "c"
    assert run.final["affinityGeneration"] == 6
    assert run.final["accounts"][2]["lastSwitchReason"] == ("rotation" if rotated == "c" and start == "automatic" else "best")
    assert run.written["accounts"][2]["rateLimitResetTimes"] == EXPIRED_MARKER
    assert run.next == "c"
    if not native:
        assert run.models == "c"


@oracle.requires_oracle
@MODES
@pytest.mark.parametrize("bump", [True, False], ids=["bump", "no-bump-control"])
def test_an_engine_restore_survives_the_save_of_a_router_loaded_before_it(temp_home: Path, native: bool,
                                                                         bump: bool) -> None:
    """The engine pinned c, and the cursors sit elsewhere (a router's stale save can move one, see
    above); the restore clears the pin and points every cursor at c. The pre-write manager's save
    keeps the pin cleared and the cursors on c. The no-bump control proves that save is stale: its
    own proposal still holds the old pin. With the bump the router applies the cleared pin first."""
    write_pool(pinnedAccountIndex=2, activeIndex=0, activeIndexByFamily=FAMILIES_AT(0))
    run = run_router(temp_home, [restore_to("c", bump=bump)], reply="break", native=native)
    assert run.held == "c"
    assert "pinnedAccountIndex" not in run.written
    save = stale_save(run)
    assert slot_name(save["proposed"], save["proposed"]["pinnedAccountIndex"]) == (None if bump else "c")
    assert {slot_name(save["proposed"], slot) for slot in save["proposed"]["activeIndexByFamily"].values()} == {"a"}
    assert save["saved"]["pinnedAccountIndex"] is None
    assert slot_name(save["saved"], save["saved"]["activeIndex"]) == "c"
    assert {slot_name(save["saved"], slot) for slot in save["saved"]["activeIndexByFamily"].values()} == {"c"}
    assert run.final.get("pinnedAccountIndex") is None
    assert run.final["affinityGeneration"] == (6 if bump else 5)


@oracle.requires_oracle
def test_the_engine_ops_load_in_codex_multi_auth() -> None:
    home = Path.home()
    store.transaction(lambda _: {"version": 3, "accounts": [dict(A), dict(B), {**C, "rateLimitResetTimes": EXPIRED_MARKER}],
                                 "activeIndex": 0, "affinityGeneration": 5,
                                 "activeIndexByFamily": FAMILIES_AT(0) | {"codex": 1}})
    for edit, pinned in ((autoswitch_to("c"), "c"), (restore_to("c"), None)):
        store.transaction(edit)
        ours = store.read_pool()
        loaded = oracle.call("load", home)["result"]
        assert loaded == oracle.call("normalize", home, data=ours)["result"]
        for field in ("pinnedAccountIndex", "activeIndex", "activeIndexByFamily", "affinityGeneration"):
            assert loaded.get(field) == ours.get(field), field
        assert named(loaded, loaded.get("pinnedAccountIndex")) == pinned
        assert {named(loaded, slot) for slot in loaded["activeIndexByFamily"].values()} == {"c"}
        assert loaded["accounts"][2]["lastSwitchReason"] == "best"
        assert loaded["accounts"][2]["rateLimitResetTimes"] == EXPIRED_MARKER
    assert ours["affinityGeneration"] == 7
