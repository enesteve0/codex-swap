"""Pool reads and writes must interoperate with codex-multi-auth on the same files."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import oracle
from codex_swap.pool import paths, store

ACCOUNT = {"refreshToken": "rt-a", "accessToken": "at-a", "addedAt": 1, "lastUsed": 1, "accountId": "acct-a",
           "email": "a@example.test", "enabled": True, "expiresAt": 4102444800000}
SECOND = {**ACCOUNT, "refreshToken": "rt-b", "accessToken": "at-b", "accountId": "acct-b", "email": "b@example.test"}


def _pool(*accounts: dict, **extra) -> dict:
    return {"version": 3, "accounts": [dict(a) for a in accounts], "activeIndex": 0, **extra}


def _strip_restore(pool: dict | None) -> dict | None:
    return None if pool is None else {k: v for k, v in pool.items() if not k.startswith("restore")}


@pytest.fixture
def pool_path(temp_home: Path) -> str:
    return paths.pool_path()


@oracle.requires_oracle
def test_python_write_is_what_upstream_loads(pool_path: str, temp_home: Path) -> None:
    written = store.transaction(lambda _: _pool(ACCOUNT, SECOND, pinnedAccountIndex=1, affinityGeneration=4))
    assert _strip_restore(oracle.call("load", temp_home)["result"]) == _strip_restore(oracle.call("normalize", temp_home, data=written)["result"])
    assert not os.path.exists(store.wal_path(pool_path))
    assert "null" not in Path(pool_path).read_text()
    if os.name != "nt":
        assert os.stat(pool_path).st_mode & 0o777 == 0o600


@oracle.requires_oracle
def test_upstream_write_is_what_python_reads(temp_home: Path) -> None:
    oracle.call("save", temp_home, data=_pool(ACCOUNT, SECOND, activeIndex=1))
    assert store.read_pool() == oracle.call("load", temp_home)["result"]


def test_no_pool_reads_as_none_and_first_write_creates_it(pool_path: str) -> None:
    assert store.read_pool() is None
    store.transaction(lambda pool: {**pool, "accounts": [ACCOUNT]})
    assert store.read_pool()["accounts"][0]["accountId"] == "acct-a"


@oracle.requires_oracle
def test_reset_marker_means_empty_and_a_save_clears_it(pool_path: str, temp_home: Path) -> None:
    oracle.call("save", temp_home, data=_pool(ACCOUNT))
    Path(store.reset_marker_path(pool_path)).write_text("")
    assert store.read_pool()["accounts"] == []
    store.transaction(lambda pool: {**pool, "accounts": [SECOND]})
    assert not os.path.exists(store.reset_marker_path(pool_path))
    assert [a["accountId"] for a in oracle.call("load", temp_home)["result"]["accounts"]] == ["acct-b"]


def test_journal_is_used_only_when_the_pool_file_is_missing(pool_path: str) -> None:
    content = json.dumps(_pool(SECOND))
    entry = {"version": 1, "createdAt": 1, "path": pool_path, "checksum": hashlib.sha256(content.encode()).hexdigest(), "content": content}
    Path(store.wal_path(pool_path)).write_text(json.dumps(entry))
    assert store.read_pool()["accounts"][0]["accountId"] == "acct-b"
    Path(pool_path).write_text(json.dumps(_pool(ACCOUNT)))
    assert store.read_pool()["accounts"][0]["accountId"] == "acct-a"
    os.unlink(pool_path)
    Path(store.wal_path(pool_path)).write_text(json.dumps({**entry, "checksum": "0" * 64}))
    assert store.read_pool()["accounts"] == []


@pytest.mark.parametrize("content", ["{not json", '{"version": 3, "accounts": [], "activeIndex": NaN}'])
def test_unreadable_pool_fails_closed_and_is_left_untouched(pool_path: str, content: str) -> None:
    # JSON.parse rejects NaN and Infinity literals, so upstream treats such a file as unreadable too.
    Path(pool_path).write_text(content)
    with pytest.raises(store.PoolUnreadable):
        store.transaction(lambda pool: pool)
    assert Path(pool_path).read_text() == content


@oracle.requires_oracle
def test_pending_rotated_credentials_overlay_like_upstream(pool_path: str, temp_home: Path) -> None:
    invalidated = {**ACCOUNT, "authInvalidatedAt": 5, "authInvalidationErrorCode": "token_invalidated",
                   "coolingDownUntil": 4102444800000, "cooldownReason": "auth-failure"}
    oracle.call("save", temp_home, data=_pool(invalidated, SECOND))
    entry = {"prior": hashlib.sha256(b"rt-a").hexdigest(), "recordId": "record:rotated", "refreshToken": "rt-a2",
             "accessToken": "at-a2", "expiresAt": 4102444900000, "at": 2}
    Path(store.pending_auth_path(pool_path)).write_text(json.dumps({"version": 1, "entries": [entry]}) + "\n")
    python_view = store.read_pool()
    assert python_view == _strip_restore(oracle.call("load", temp_home)["result"])
    assert python_view["accounts"][0]["refreshToken"] == "rt-a2"
    assert "authInvalidatedAt" not in python_view["accounts"][0]


def test_backups_rotate_three_deep_and_skip_unchanged_credentials(pool_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_AUTH_STORAGE_BACKUP_MIN_INTERVAL_MS", "0")
    for generation in range(4):
        store.transaction(lambda pool, g=generation: {**_pool(ACCOUNT), "affinityGeneration": g})
    assert [json.loads(Path(store.backup_path(pool_path, i)).read_text())["affinityGeneration"] for i in range(3)] == [2, 1, 0]
    monkeypatch.delenv("CODEX_AUTH_STORAGE_BACKUP_MIN_INTERVAL_MS")
    store.transaction(lambda pool: {**pool, "affinityGeneration": 9})
    assert json.loads(Path(store.backup_path(pool_path)).read_text())["affinityGeneration"] == 2
    assert not [name for name in os.listdir(os.path.dirname(pool_path)) if ".rotate." in name or name.endswith(".tmp")]


@pytest.mark.parametrize("writer", ["python", pytest.param("upstream", marks=oracle.requires_oracle)])
def test_backups_are_owner_only_like_the_pool(pool_path: str, temp_home: Path, monkeypatch: pytest.MonkeyPatch,
                                              writer: str) -> None:
    """A backup holds every saved login's refresh token, so it is as private as the pool: upstream's
    fs.copyFile keeps the pool's 0600. Under the common umask 022 a copy made with the umask's mode is
    readable by everyone. On every platform the newest backup is the previous pool, byte for byte."""
    monkeypatch.setenv("CODEX_AUTH_STORAGE_BACKUP_MIN_INTERVAL_MS", "0")
    umask = os.umask(0o022)
    try:
        for generation in range(4):
            before = Path(pool_path).read_bytes() if os.path.exists(pool_path) else b""
            revised = _pool(ACCOUNT, affinityGeneration=generation)
            if writer == "python":
                store.transaction(lambda _, revised=revised: revised)
            else:
                oracle.call("save", temp_home, data=revised,
                            env=oracle.safe_env(temp_home, CODEX_AUTH_STORAGE_BACKUP_MIN_INTERVAL_MS="0"))
    finally:
        os.umask(umask)
    assert Path(store.backup_path(pool_path)).read_bytes() == before
    if os.name != "nt":  # Windows has no POSIX modes.
        modes = {index: stat.S_IMODE(os.stat(store.backup_path(pool_path, index)).st_mode) for index in range(3)}
        assert modes == {0: 0o600, 1: 0o600, 2: 0o600}


@oracle.requires_oracle
def test_concurrent_python_and_upstream_writers_lose_nothing(pool_path: str, temp_home: Path) -> None:
    oracle.call("save", temp_home, data=_pool(ACCOUNT, affinityGeneration=0))
    workers, times = 3, 15
    python_code = ("from codex_swap.pool import store\n"
                   f"for _ in range({times}):\n"
                   "    store.transaction(lambda p: {**p, 'affinityGeneration': p.get('affinityGeneration', 0) + 1}, timeout=60)\n")
    env = oracle.safe_env(temp_home)
    pythons = [subprocess.Popen([sys.executable, "-c", python_code], env={**env, "PYTHONPATH": os.pathsep.join(sys.path)},
                                cwd=temp_home, stderr=subprocess.PIPE, text=True) for _ in range(workers)]
    nodes = [oracle.spawn("increment", temp_home, times=times) for _ in range(workers)]
    for process in pythons + nodes:
        _, err = process.communicate(timeout=180)
        assert process.returncode == 0, err[-2000:]
    assert store.read_pool()["affinityGeneration"] == 2 * workers * times
    assert oracle.call("load", temp_home)["result"]["affinityGeneration"] == 2 * workers * times


@oracle.requires_oracle
@pytest.mark.parametrize("change", [{"recordId": None}, {"recordId": "  "}, {"version": True}, {"expiresAt": "soon"}],
                         ids=["null recordId", "blank recordId", "version true", "string expiresAt"])
def test_an_invalid_pending_journal_is_ignored_whole_like_upstream(pool_path: str, temp_home: Path, change: dict) -> None:
    oracle.call("save", temp_home, data=_pool(ACCOUNT, SECOND))
    good = {"prior": hashlib.sha256(b"rt-a").hexdigest(), "refreshToken": "rt-a2", "accessToken": "at-a2", "expiresAt": 9, "at": 1}
    bad = {"prior": hashlib.sha256(b"rt-b").hexdigest(), "refreshToken": "rt-b2", "accessToken": "at-b2", "expiresAt": 9, "at": 1}
    journal = {"version": 1, "entries": [good, bad]}
    if "version" in change:
        journal["version"] = change["version"]
    else:
        bad.update(change)
    Path(store.pending_auth_path(pool_path)).write_text(json.dumps(journal) + "\n")
    python_tokens = [a["refreshToken"] for a in store.read_pool()["accounts"]]
    upstream_tokens = [a["refreshToken"] for a in oracle.call("load", temp_home)["result"]["accounts"]]
    assert python_tokens == upstream_tokens == ["rt-a", "rt-b"], "the valid entry is ignored too"


@oracle.requires_oracle
def test_a_pending_record_id_is_applied_trimmed_like_upstream(pool_path: str, temp_home: Path) -> None:
    legacy = {k: v for k, v in ACCOUNT.items()}
    oracle.call("save", temp_home, data=_pool(legacy))
    entry = {"prior": hashlib.sha256(b"rt-a").hexdigest(), "recordId": "  record:x  ", "refreshToken": "rt-a2",
             "accessToken": "at-a2", "expiresAt": 9, "at": 1}
    Path(store.pending_auth_path(pool_path)).write_text(json.dumps({"version": 1, "entries": [entry]}) + "\n")
    assert store.read_pool()["accounts"][0]["recordId"] == oracle.call("load", temp_home)["result"]["accounts"][0]["recordId"] == "record:x"
