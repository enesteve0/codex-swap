"""mappings.json (Claude Swap's mappings.py): normalized keys, the nearest-ancestor lookup, pruning by
account identity, forgiving reads, strict and private atomic writes. POSIX paths only: Windows
paths (drive letters, case folding by normcase) are not exercised here."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from codex_swap import data_paths
from codex_swap.backend import BackendError
from codex_swap.mappings import MappingStore, normalize_path

A = '["record-a", "ws-a"]'
B = '["record-b", "ws-b"]'


def stored() -> dict:
    return json.loads(data_paths.mappings_path().read_text())


def test_paths_are_absolute_resolved_and_expanded(temp_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    monkeypatch.chdir(tmp_path)
    folded = os.path.normcase  # Case-folded on Windows, as Claude Swap's keys are; unchanged on POSIX.
    assert normalize_path("real") == folded(str(real.resolve()))
    assert normalize_path(tmp_path / "link") == folded(str(real.resolve())), "a symlink maps its target"
    assert normalize_path("~/x") == folded(str((temp_home / "x").resolve()))
    assert normalize_path(f"{real}/./sub/..") == folded(str(real.resolve()))


def test_set_get_and_the_file_it_writes(temp_home: Path, tmp_path: Path) -> None:
    store = MappingStore()
    assert store.all() == {} and not data_paths.data_root().exists()
    store.set(tmp_path, A, "a@example.test")
    key = normalize_path(tmp_path)
    entry = store.get(tmp_path)
    assert entry is not None and (entry["account"], entry["email"]) == (A, "a@example.test")
    assert entry["added"].endswith("Z") and len(entry["added"]) == 20
    assert stored() == {"schemaVersion": 1, "mappings": {key: entry}}, "the account by identity, never a slot"
    if sys.platform != "win32":
        assert data_paths.mappings_path().stat().st_mode & 0o777 == 0o600
        assert data_paths.data_root().stat().st_mode & 0o777 == 0o700
    store.set(tmp_path, B, "b@example.test")
    assert store.get(tmp_path)["account"] == B and len(store.all()) == 1


def test_the_nearest_mapped_ancestor_wins(temp_home: Path, tmp_path: Path) -> None:
    store = MappingStore()
    deep = tmp_path / "work" / "client" / "app"
    deep.mkdir(parents=True)
    store.set(tmp_path / "work", A, "a@example.test")
    store.set(tmp_path / "work" / "client", B, "b@example.test")
    assert store.resolve(deep)[1]["account"] == B
    assert store.resolve(tmp_path / "work" / "client")[1]["account"] == B, "the directory itself"
    assert store.resolve(tmp_path / "work" / "other")[1]["account"] == A
    assert store.resolve(tmp_path / "workshop") is None, "a sibling with a longer name is not inside it"
    assert store.resolve(tmp_path) is None
    assert store.get(deep) is None, "get is an exact match"


def test_remove_and_prune_by_account(temp_home: Path, tmp_path: Path) -> None:
    store = MappingStore()
    assert store.remove(tmp_path) is False and store.prune_account(A) == 0
    assert not data_paths.data_root().exists(), "nothing to change creates nothing"
    for name, account in (("one", A), ("two", B), ("three", A)):
        store.set(tmp_path / name, account, "x@example.test")
    assert store.remove(tmp_path / "two") is True and store.remove(tmp_path / "two") is False
    store.set(tmp_path / "two", B, "b@example.test")
    assert store.prune_account(A) == 2
    assert list(store.all()) == [normalize_path(tmp_path / "two")]
    assert store.prune_account(A) == 0


@pytest.mark.parametrize("content", ["{broken", "[]", json.dumps({"schemaVersion": 2, "mappings": {}}),
                                     json.dumps({"schemaVersion": 1, "mappings": []})])
def test_reads_are_forgiving_and_writes_never_replace_a_file_they_cannot_read(temp_home: Path, tmp_path: Path,
                                                                              content: str) -> None:
    path = data_paths.mappings_path()
    path.parent.mkdir(parents=True)
    path.write_text(content)
    store = MappingStore()
    assert store.all() == {} and store.resolve(tmp_path) is None
    with pytest.raises(BackendError):
        store.set(tmp_path, A, "a@example.test")
    assert path.read_text() == content


def test_unusable_entries_are_ignored(temp_home: Path, tmp_path: Path) -> None:
    path = data_paths.mappings_path()
    path.parent.mkdir(parents=True)
    good = {"account": A, "email": "a@example.test", "added": "2026-01-01T00:00:00Z"}
    path.write_text(json.dumps({"schemaVersion": 1, "mappings": {
        normalize_path(tmp_path): good, "/elsewhere": "not an entry", "/slot": {"account": 2}}}))
    assert MappingStore().all() == {normalize_path(tmp_path): good}


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_a_symlinked_file_is_written_through(temp_home: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"schemaVersion": 1, "mappings": {}}))
    data_paths.data_root().mkdir(parents=True)
    data_paths.mappings_path().symlink_to(target)
    MappingStore().set(tmp_path, A, "a@example.test")
    assert data_paths.mappings_path().is_symlink()
    assert [entry["account"] for entry in json.loads(target.read_text())["mappings"].values()] == [A]
