"""Pure selection and edit rules (ported from the TypeScript model tests, plus Python-only checks)."""
from __future__ import annotations

import pytest

import dataclasses

from codex_swap.model import (AmbiguousSelection, SelectionError, Window, clean, move, mutate, place_windows, ref,
                              replace, rows, select_row, selected_index, swap)
from codex_swap.pool.record_id import derive_record_id

NOW = 1_800_000_000_000


def account(record_id: str | None, workspace: str, email: str = "same@example.test") -> dict:
    entry = {"email": email, "accountId": workspace, "workspaces": [{"id": workspace, "name": workspace, "enabled": True}],
             "refreshToken": "fixture-" + workspace, "addedAt": 10, "lastUsed": 0}
    if record_id:
        entry["recordId"] = record_id
    return entry


A, B, C = account("fixture-a", "Personal"), account("fixture-b", "Business"), account("fixture-c", "Client", "other@example.test")


def pool(accounts=None) -> dict:
    return {"version": 3, "accounts": [dict(x) for x in (accounts or [A, B, C])], "activeIndex": 0,
            "activeIndexByFamily": {"codex": 0}, "affinityGeneration": 7}


def test_duplicate_email_requires_a_slot_and_reordered_accounts_still_target_the_record() -> None:
    with pytest.raises(AmbiguousSelection) as ambiguous:
        select_row(rows([A, B], NOW), A["email"].upper())
    assert str(ambiguous.value) == ("Email 'SAME@EXAMPLE.TEST' is ambiguous — matches accounts: 1 [Personal], "
                                    "2 [Business]. Use account number instead (e.g., coswap switch 1).")
    assert [row.slot for row in ambiguous.value.rows] == [1, 2]
    selection = select_row(rows([A, B], NOW), "2")
    updated = mutate(pool([C, B, A]), "switch", selection.ref, NOW)
    assert updated["pinnedAccountIndex"] == 1
    assert updated["accounts"][1]["recordId"] == B["recordId"]
    assert updated["affinityGeneration"] == 8
    assert updated["activeIndexByFamily"] == {"codex": 1}


def test_a_target_is_a_slot_then_an_alias_then_an_email() -> None:
    """Claude Swap's resolution order and messages; an alias matches without regard to case."""
    items = [dataclasses.replace(row, alias=alias) for row, alias in zip(rows([A, B, C], NOW), ["", "dev", "ops"])]
    assert select_row(items, "3").slot == 3 and select_row(items, "03").slot == 3
    assert select_row(items, "DEV").slot == 2
    assert select_row(items, " other@example.test ").slot == 3
    with pytest.raises(SelectionError, match="^Account-4 does not exist$"):
        select_row(items, "4")
    with pytest.raises(SelectionError, match="^No account found with identifier: nobody$"):
        select_row(items, "nobody")


def test_a_stale_workspace_or_removed_record_cannot_be_touched() -> None:
    with pytest.raises(SelectionError, match="changed"):
        mutate(pool([A, C]), "remove", ref(B), NOW)
    moved = {**B, "workspaces": [{"id": "Changed", "enabled": True}]}
    with pytest.raises(SelectionError, match="changed"):
        mutate(pool([A, moved]), "disable", ref(B), NOW)


def test_disable_a_pinned_account_and_return_it_to_the_pool() -> None:
    pinned = mutate(pool(), "switch", ref(B), NOW)
    disabled = mutate(pinned, "disable", ref(B), NOW)
    assert disabled["accounts"][1]["enabled"] is False
    assert "pinnedAccountIndex" not in disabled
    with pytest.raises(SelectionError, match="unavailable"):
        mutate(disabled, "switch", ref(B), NOW)
    enabled = mutate(disabled, "enable", ref(B), NOW)
    assert enabled["accounts"][1]["enabled"] is True
    assert "enabled" not in enabled["accounts"][0]


def test_remove_a_different_account_without_assigning_its_slot_to_the_pin() -> None:
    pinned = mutate(pool(), "switch", ref(B), NOW)
    after = mutate(pinned, "remove", ref(A), NOW)
    assert after["pinnedAccountIndex"] == 0
    assert after["accounts"][0]["recordId"] == B["recordId"]
    assert "pinnedAccountIndex" not in mutate(after, "auto", None, NOW)
    assert "pinnedAccountIndex" not in mutate(after, "remove", ref(B), NOW)


def test_removing_an_entry_above_the_pin_keeps_the_generation() -> None:
    """The pinned account stays pinned and only its index shifts. A bump would make running
    codex-multi-auth routers apply the shifted index to the lists they loaded before the write,
    re-pointing the pin to the entry above it (tests/test_reorder.py proves both)."""
    above = mutate(pool_with(pinnedAccountIndex=2), "remove", ref(A), NOW)
    assert (above["pinnedAccountIndex"], above["affinityGeneration"]) == (1, 7)
    assert above["accounts"][1]["recordId"] == C["recordId"]
    below = mutate(pool_with(pinnedAccountIndex=0), "remove", ref(C), NOW)
    assert (below["pinnedAccountIndex"], below["affinityGeneration"]) == (0, 8)
    pinned = mutate(pool_with(pinnedAccountIndex=1), "remove", ref(B), NOW)
    assert ("pinnedAccountIndex" in pinned, pinned["affinityGeneration"]) == (False, 8)
    unpinned = mutate(pool_with(), "remove", ref(A), NOW)
    assert ("pinnedAccountIndex" in unpinned, unpinned["affinityGeneration"]) == (False, 8)
    fresh = mutate({k: v for k, v in pool_with(pinnedAccountIndex=2).items() if k != "affinityGeneration"}, "remove", ref(A), NOW)
    assert "affinityGeneration" not in fresh


def pool_with(**selection) -> dict:
    families = {"codex": 1, "gpt-5.2": 2, "gpt-5.1": 0}
    return {**pool(), "activeIndex": 1, "activeIndexByFamily": families, **selection}


def selection_names(revised: dict) -> dict:
    """Which entry (by record id) each pointer names."""
    name = lambda slot: revised["accounts"][slot]["recordId"]  # noqa: E731
    found = {"active": name(revised["activeIndex"])} | {f: name(s) for f, s in revised["activeIndexByFamily"].items()}
    return found | ({"pin": name(revised["pinnedAccountIndex"])} if "pinnedAccountIndex" in revised else {})


@pytest.mark.parametrize("edit, order", [
    (lambda p: swap(p, ref(A), ref(C)), "cba"),
    (lambda p: swap(p, ref(C), ref(A)), "cba"),
    (lambda p: swap(p, ref(B), ref(B)), "abc"),
    (lambda p: move(p, ref(A), 3), "bca"),
    (lambda p: move(p, ref(C), 1), "cab"),
    (lambda p: move(p, ref(B), 2), "abc"),
])
@pytest.mark.parametrize("pinned", [None, 0, 2])
def test_a_reorder_moves_rows_and_every_pointer_follows_its_entry(edit, order, pinned) -> None:
    limited = {**C, "rateLimitResetTimes": {"codex": NOW + 60_000}, "coolingDownUntil": NOW + 1}
    original = {**pool_with(), "accounts": [dict(A), dict(B), limited]}
    if pinned is not None:
        original["pinnedAccountIndex"] = pinned
    snapshot = repr(original)
    revised = edit(original)
    assert repr(original) == snapshot, "the input pool is not modified"
    assert "".join(row["recordId"][-1] for row in revised["accounts"]) == order
    assert selection_names(revised) == selection_names(original)
    assert revised["affinityGeneration"] == 7, "a reorder never bumps the generation"
    assert sorted(map(repr, revised["accounts"])) == sorted(map(repr, original["accounts"])), "rows move whole, none duplicated"
    assert {k: v for k, v in revised.items() if k not in ("accounts", "activeIndex", "activeIndexByFamily", "pinnedAccountIndex")} \
        == {k: v for k, v in original.items() if k not in ("accounts", "activeIndex", "activeIndexByFamily", "pinnedAccountIndex")}


def test_an_insert_is_an_append_then_a_move() -> None:
    newcomer = account("fixture-d", "Newcomer", "new@example.test")
    appended = {**pool_with(pinnedAccountIndex=2), "accounts": [A, B, C, newcomer]}
    inserted = move(appended, ref(newcomer), 2)
    assert [row["recordId"] for row in inserted["accounts"]] == ["fixture-a", "fixture-d", "fixture-b", "fixture-c"]
    assert selection_names(inserted) == selection_names(appended)
    assert inserted["pinnedAccountIndex"] == 3


def test_a_reorder_refuses_a_stale_target_a_bad_slot_or_an_empty_pool() -> None:
    gone = {**B, "workspaces": [{"id": "Changed", "enabled": True}]}
    with pytest.raises(SelectionError, match="changed"):
        swap(pool(), ref(A), ref(gone))
    with pytest.raises(SelectionError, match="changed"):
        move(pool(), ref(gone), 1)
    for slot in (0, 4, True, 1.0):
        with pytest.raises(SelectionError, match="from 1 to 3"):
            move(pool(), ref(A), slot)
    with pytest.raises(SelectionError, match="no saved accounts"):
        swap(None, ref(A), ref(B))
    with pytest.raises(SelectionError, match="no saved accounts"):
        move({"version": 3, "accounts": []}, ref(A), 1)


def test_a_manual_pin_clears_only_the_targets_rate_limit_markers() -> None:
    limited = pool([A, {**B, "rateLimitResetTimes": {"codex": NOW + 60_000}}, {**C, "rateLimitResetTimes": {"codex": 1}}])
    pinned = mutate(limited, "switch", ref(B), NOW)
    assert "rateLimitResetTimes" not in pinned["accounts"][1]
    assert pinned["accounts"][2]["rateLimitResetTimes"] == {"codex": 1}
    assert limited["accounts"][1]["rateLimitResetTimes"], "the input pool is not modified"


def test_usage_windows_are_labelled_by_length_not_position() -> None:
    five = {"used_percent": 20, "reset_at_ms": 1, "minutes": 300}
    week = {"used_percent": 70, "reset_at_ms": 2, "minutes": 10080}
    assert place_windows([five, week]) == {"five_hour": Window(20, 1), "weekly": Window(70, 2)}
    assert place_windows([week, five]) == {"five_hour": Window(20, 1), "weekly": Window(70, 2)}
    assert place_windows([week, None]) == {"weekly": Window(70, 2)}
    assert place_windows([{"used_percent": 5}, {"used_percent": 6}]) == {"five_hour": Window(5), "weekly": Window(6)}
    assert place_windows([{"used_percent": 5, "minutes": 1440}, {}]) == {}


def test_selected_prefers_the_pin_then_the_codex_cursor_then_the_active_index() -> None:
    assert selected_index({"pinnedAccountIndex": 2, "activeIndexByFamily": {"codex": 1}, "activeIndex": 0}) == 2
    assert selected_index({"activeIndexByFamily": {"codex": 1}, "activeIndex": 0}) == 1
    assert selected_index({"activeIndex": 0}) == 0
    assert selected_index(None) is None


def test_a_reference_survives_the_router_assigning_a_record_id() -> None:
    legacy = account(None, "Personal")
    assert ref({**legacy, "recordId": derive_record_id(legacy)}) == ref(legacy)


def test_terminal_controls_are_stripped_from_untrusted_labels() -> None:
    assert clean("\x1b\u202ehello\n") == "  hello "


def test_an_overwrite_keeps_the_generation_while_the_pin_survives() -> None:
    """`add --slot` over another account (replace): a surviving pin keeps its account, so, like a
    reorder, the generation stays (tests/test_reorder.py proves why against the real router).
    Overwriting the pinned entry drops the pin and keeps the removal's bump."""
    across = replace(pool_with(pinnedAccountIndex=1), ref(C), ref(A), 3, NOW)  # A to slot 3 over C, pin B
    assert [a["recordId"] for a in across["accounts"]] == [B["recordId"], A["recordId"]]
    assert (across["pinnedAccountIndex"], across["affinityGeneration"]) == (0, 7)
    over_pin = replace(pool_with(pinnedAccountIndex=1), ref(B), ref(C), 2, NOW)
    assert ("pinnedAccountIndex" in over_pin, over_pin["affinityGeneration"]) == (False, 8)
    unpinned = replace(pool_with(), ref(B), ref(C), 2, NOW)
    assert ("pinnedAccountIndex" in unpinned, unpinned["affinityGeneration"]) == (False, 8)
    fresh = replace({k: v for k, v in pool_with(pinnedAccountIndex=0).items() if k != "affinityGeneration"},
                    ref(B), ref(C), 2, NOW)
    assert "affinityGeneration" not in fresh and fresh["pinnedAccountIndex"] == 0
