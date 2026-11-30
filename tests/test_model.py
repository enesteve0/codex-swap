"""Pure selection and edit rules (ported from the TypeScript model tests, plus Python-only checks)."""
from __future__ import annotations

import pytest

import dataclasses

from codex_swap.auth.claims import account_id_candidates
from codex_swap.model import (AmbiguousSelection, PinMoved, SelectionError, Window, clean, move, mutate, place_windows,
                              ref, replace, rows, select_row, selected_index, swap, unroutable, workspace_tag)
from codex_swap.proxy import policy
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


@pytest.mark.parametrize(("label", "tag"), [
    ("Business", "[Business]"),
    ("Token account [id:9d9b5f]", "[Token account · id:9d9b5f]"),
    ("ID token account [id:cc22dd]", "[ID token account · id:cc22dd]"),
    ("Engineering (team, role:owner, personal) [id:aa11bb]", "[Engineering (team, role:owner, personal) · id:aa11bb]"),
    ("Workspace …12345678", "[Workspace …12345678]"),
    ("Team [blue]", "[Team [blue]]"),  # Only a trailing id is folded in.
    ("[id:abc]", "[[id:abc]]"),  # No name before it: shown as it is.
])
def test_the_workspace_tag_folds_a_trailing_id_into_one_bracket(label: str, tag: str) -> None:
    assert workspace_tag(label) == tag


def test_every_label_the_claims_build_gets_an_unnested_tag() -> None:
    """auth.claims builds "Token account [id:…]", "ID token account [id:…]" and "<name><meta> [id:…]"."""
    import base64
    import json

    def jwt(payload: dict) -> str:
        return "e30." + base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode() + ".sig"

    claim = "https://api.openai.com/auth"
    access = jwt({claim: {"chatgpt_account_id": "acct-token-111111", "organizations": [
        {"id": "org-named-222222", "title": "Research", "role": "owner", "is_default": True}]}})
    identity = jwt({claim: {"chatgpt_account_id": "acct-idtok-333333"}})
    labels = [candidate.label for candidate in account_id_candidates(access, identity)]
    assert len(labels) >= 3 and all(label.endswith("]") for label in labels), labels
    for label in labels:
        tag = workspace_tag(label)
        assert tag.count("[") == 1 and tag.count("]") == 1 and " · id:" in tag, (label, tag)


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


def test_an_engine_pin_keeps_the_markers_needs_a_routable_target_and_records_best() -> None:
    """The auto-switch engine's pin (mutate "autoswitch"): like a manual switch it pins the target and
    points every cursor at it with a generation bump, but it keeps the router's rate-limit markers,
    so it must refuse a target the router would skip, and it records why it chose the account."""
    later = NOW + 60_000
    responses_marker = {policy.workspace_quota_key("gpt-5.2", "Client"): later}  # what a Responses 429 writes
    limited = pool([A, {**B, "rateLimitResetTimes": {"codex": 1}}, {**C, "rateLimitResetTimes": responses_marker}])
    pinned = mutate(limited, "autoswitch", ref(B), NOW)
    assert (pinned["pinnedAccountIndex"], pinned["activeIndex"], pinned["activeIndexByFamily"]) == (1, 1, {"codex": 1})
    assert pinned["accounts"][1]["rateLimitResetTimes"] == {"codex": 1}, "an expired marker is the router's to drop"
    assert pinned["accounts"][1]["lastSwitchReason"] == "best"
    assert pinned["affinityGeneration"] == 8
    assert "lastSwitchReason" not in limited["accounts"][1], "the input pool is not modified"
    assert unroutable(limited["accounts"][2], NOW) == "rate-limited"
    with pytest.raises(SelectionError, match="rate-limited or cooling down"):
        mutate(limited, "autoswitch", ref(C), NOW)
    codex_marker = pool([A, {**B, "rateLimitResetTimes": {"codex": later}}])
    with pytest.raises(SelectionError, match="rate-limited or cooling down"):
        mutate(codex_marker, "autoswitch", ref(B), NOW)
    # A network-error cooldown lets the router retry a pin, but the account is not Ready.
    cooling = pool([A, {**B, "coolingDownUntil": NOW + 1, "cooldownReason": "network-error"}])
    assert unroutable(cooling["accounts"][1], NOW) == "Cooling down"
    with pytest.raises(SelectionError, match="unavailable"):
        mutate(cooling, "autoswitch", ref(B), NOW)
    with pytest.raises(SelectionError, match="unavailable"):
        mutate(pool([A, {**B, "authInvalidatedAt": 5}]), "autoswitch", ref(B), NOW)


def test_an_engine_restore_needs_its_own_pin_and_resumes_automatic_selection_at_its_account() -> None:
    engine_pin = {**pool(), "pinnedAccountIndex": 2, "activeIndex": 2, "activeIndexByFamily": {"codex": 2, "gpt-5.2": 0}}
    restored = mutate(engine_pin, "restore-auto", ref(C), NOW)
    assert "pinnedAccountIndex" not in restored
    assert (restored["activeIndex"], restored["activeIndexByFamily"]) == (2, {"codex": 2, "gpt-5.2": 2})
    assert restored["affinityGeneration"] == 8
    assert engine_pin["pinnedAccountIndex"] == 2, "the input pool is not modified"
    with pytest.raises(PinMoved):  # the user pinned another account meanwhile
        mutate(engine_pin, "restore-auto", ref(B), NOW)
    with pytest.raises(PinMoved):  # automatic selection is already on
        mutate(pool(), "restore-auto", ref(C), NOW)
    with pytest.raises(SelectionError, match="changed"):  # the account is gone
        mutate(engine_pin, "restore-auto", ref({**C, "recordId": "fixture-gone"}), NOW)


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
