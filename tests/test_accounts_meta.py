"""Per-account metadata: Claude Swap's validators, forgiving reads, strict writes, and the backend's
checks against the current pool (accounts_meta.py, local.py)."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

import pytest

from codex_swap import data_paths, settings
from codex_swap.accounts_meta import (ACCOUNT_PRIORITY_MAX, ACCOUNT_THRESHOLD_MAX, ACCOUNT_THRESHOLD_MIN,
                                      AccountMeta, AccountPolicy, AccountsMeta, MetadataError,
                                      normalize_account_priority, normalize_account_threshold, normalize_alias,
                                      org_tag_shown)
from codex_swap.backend import BackendError
from codex_swap.local import LocalBackend
from codex_swap.locking import FileLock
from codex_swap.model import key, ref
from codex_swap.pool import paths


def test_alias_rules_match_claude_swap() -> None:
    assert normalize_alias("  Dev.Box_1-a ") == "dev.box_1-a"
    for bad, reason in (("", "cannot be empty"), ("   ", "cannot be empty"), ("123", "purely numeric"),
                        ("-dev", "cannot start with '-'"), ("dev box", "may only contain"), ("dév", "may only contain")):
        with pytest.raises(ValueError, match=reason):
            normalize_alias(bad)


def test_threshold_validation_names_the_range() -> None:
    assert normalize_account_threshold("85") == 85.0
    assert normalize_account_threshold(99.9) == 99.9 and normalize_account_threshold(50) == 50.0
    for bad in (49.9, 100, "abc", True, math.nan, math.inf, None, "nan"):
        with pytest.raises(ValueError, match="between 50 and 99.9"):
            normalize_account_threshold(bad)
    # The per-account bounds are autoswitch.threshold's, so the two cannot drift apart.
    spec = settings.SETTING_SPECS["autoswitch.threshold"]
    assert (spec.lo, spec.hi) == (ACCOUNT_THRESHOLD_MIN, ACCOUNT_THRESHOLD_MAX)


def test_priority_validation() -> None:
    assert normalize_account_priority("0007") == 7
    assert normalize_account_priority(ACCOUNT_PRIORITY_MAX) == ACCOUNT_PRIORITY_MAX
    for bad in ("-1", "1001", "1.5", "x", True, 1.0, "0" * 5000 + "1001", "٣"):
        with pytest.raises(ValueError, match="between 0 and 1000"):
            normalize_account_priority(bad)


def test_the_workspace_tag_rule() -> None:
    emails = ["a@x.test", "a@x.test", "b@x.test"]
    assert org_tag_shown("auto", "a@x.test", emails) and not org_tag_shown("auto", "b@x.test", emails)
    assert org_tag_shown("on", "b@x.test", emails) and not org_tag_shown("off", "a@x.test", emails)


def test_reads_are_forgiving_and_create_nothing() -> None:
    store = AccountsMeta()
    assert store.load(["k"]) == {"k": AccountMeta()}
    assert not data_paths.data_root().exists()
    data_paths.data_root().mkdir(parents=True)
    for text in ("{broken", "[]", json.dumps({"schemaVersion": 2, "accounts": {"k": {"alias": "dev"}}})):
        store.path.write_text(text)
        assert store.load(["k"])["k"] == AccountMeta()
    store.path.write_text(json.dumps({"schemaVersion": 1, "accounts": {
        "k": {"alias": "Dev", "threshold": 150, "priority": "abc"},
        "j": {"alias": "12", "threshold": "85", "priority": 3}, "i": "not a record"}}))
    loaded = store.load()
    assert loaded["k"] == AccountMeta(alias="dev", policy=AccountPolicy(threshold=None, priority=0))
    assert loaded["j"] == AccountMeta(alias="", policy=AccountPolicy(threshold=85.0, priority=3))
    assert loaded["i"] == AccountMeta()


def test_writes_are_private_atomic_and_drop_empty_records() -> None:
    store = AccountsMeta()
    assert store.set_field("k", "alias", "dev") is True
    assert store.set_field("k", "alias", "dev") is False
    assert json.loads(store.path.read_text()) == {"schemaVersion": 1, "accounts": {"k": {"alias": "dev"}}}
    if os.name != "nt":
        assert store.path.stat().st_mode & 0o777 == 0o600
        assert store.path.parent.stat().st_mode & 0o777 == 0o700
    store.set_field("k", "priority", 4)
    store.set_field("k", "alias", None)
    store.set_field("k", "priority", None)
    assert json.loads(store.path.read_text()) == {"schemaVersion": 1, "accounts": {}}
    assert store.drop("k") is False


@pytest.mark.parametrize("text", ["{broken", "[1]", json.dumps({"schemaVersion": 7, "accounts": {}}),
                                  json.dumps({"schemaVersion": 1, "accounts": []})])
def test_a_corrupt_or_newer_file_is_never_replaced(text: str) -> None:
    store = AccountsMeta()
    store.path.parent.mkdir(parents=True)
    store.path.write_text(text)
    with pytest.raises(MetadataError):
        store.set_field("k", "alias", "dev")
    with pytest.raises(MetadataError):
        store.drop("k")
    assert store.path.read_text() == text


def test_dropping_without_a_file_takes_no_lock_and_creates_no_data_root() -> None:
    assert AccountsMeta().drop("k") is False
    assert not data_paths.data_root().exists()


def test_a_held_lock_is_reported_as_a_safe_message() -> None:
    store = AccountsMeta(lock_timeout=0.2)
    store.path.parent.mkdir(parents=True)
    holder = FileLock(store.path.parent / ".accounts.lock")
    assert holder.acquire()
    try:
        with pytest.raises(MetadataError, match="Another Codex Swap process is changing account settings"):
            store.set_field("k", "alias", "dev")
    finally:
        holder.release()


# The backend: keyed by identity, checked against the current pool

def pool_with(*names: str, **extra: object) -> list[dict]:
    accounts = [{"accountId": f"ws-{n}", "recordId": f"rec-{n}", "email": f"{n}@example.test", "refreshToken": f"rt-{n}",
                 "accessToken": f"at-{n}", "expiresAt": 4102444800000, "addedAt": i, "lastUsed": 0, "enabled": True}
                for i, n in enumerate(names)]
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0, **extra}))
    return accounts


def test_metadata_follows_the_account_through_a_reorder_and_goes_with_its_removal() -> None:
    a, b, c = pool_with("a", "b", "c")
    backend = LocalBackend()
    assert backend.set_alias(ref(b), "Bee") == (True, "bee")
    backend.set_threshold(ref(b), "85")
    backend.set_priority(ref(c), "3")
    backend.swap(ref(a), ref(b))
    rows = backend.snapshot().accounts
    assert [(row.slot, row.alias) for row in rows] == [(1, "bee"), (2, ""), (3, "")]
    meta = backend.metadata(rows)
    assert meta[key(ref(b))].policy == AccountPolicy(threshold=85.0, priority=0)
    assert meta[key(ref(c))].policy.priority == 3
    backend.change("remove", ref(b))
    assert key(ref(b)) not in json.loads(data_paths.accounts_path().read_text())["accounts"]
    assert backend.set_priority(ref(c), None) == (True, 0)


def test_an_alias_is_unique_among_the_current_pool_only() -> None:
    a, b = pool_with("a", "b")
    backend = LocalBackend()
    backend.set_alias(ref(a), "dev")
    with pytest.raises(BackendError, match="Alias 'dev' is already used by account 1"):
        backend.set_alias(ref(b), "DEV")
    assert backend.set_alias(ref(a), "dev") == (False, "dev")
    # A key left behind by a pool elsewhere (another CODEX_MULTI_AUTH_DIR) is kept, and blocks nothing.
    AccountsMeta().set_field(json.dumps(["rec-elsewhere", "ws-elsewhere"]), "alias", "solo")
    assert backend.set_alias(ref(b), "solo") == (True, "solo")
    assert "rec-elsewhere" in data_paths.accounts_path().read_text()


def test_a_stale_target_or_a_bad_value_writes_nothing() -> None:
    a, _ = pool_with("a", "b")
    backend = LocalBackend()
    gone = {**a, "accountId": "ws-gone", "recordId": "rec-gone"}
    for call in (lambda: backend.set_alias(ref(gone), "x"), lambda: backend.set_threshold(ref(a), 150),
                 lambda: backend.set_priority(ref(a), "-1"), lambda: backend.set_alias(ref(a), "9")):
        with pytest.raises(BackendError):
            call()
    assert not data_paths.data_root().exists()
