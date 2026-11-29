"""Pure selection and edit rules (ported from the TypeScript model tests, plus Python-only checks)."""
from __future__ import annotations

import pytest

from codex_swap.model import (SelectionError, Window, clean, mutate, place_windows, ref, rows,
                              select_row, selected_index)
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
    with pytest.raises(SelectionError, match="multiple workspaces"):
        select_row(rows([A, B], NOW), A["email"])
    selection = select_row(rows([A, B], NOW), "2")
    updated = mutate(pool([C, B, A]), "switch", selection.ref, NOW)
    assert updated["pinnedAccountIndex"] == 1
    assert updated["accounts"][1]["recordId"] == B["recordId"]
    assert updated["affinityGeneration"] == 8
    assert updated["activeIndexByFamily"] == {"codex": 1}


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
