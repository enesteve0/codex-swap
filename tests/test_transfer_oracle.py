"""The pool after `coswap import` against codex-multi-auth 2.26.2 (compat/): new rows, a `--force`
overwrite and the auto-heal each leave a pool upstream loads with every row's identity (its record id,
as upstream resolves it, and its selected workspace) and the selection fields as they were, and
upstream's real router (driver.mjs `router_session`) serves the pinned account with the imported login.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

import oracle
from codex_swap import model
from codex_swap.pool import paths, store
from test_cli import cli
from test_transfer import envelope, write_file

pytestmark = oracle.requires_oracle


def now_ms() -> int:
    return int(time.time() * 1000)


def account(name: str, **extra: Any) -> dict[str, Any]:
    return {"accountId": f"fixture-{name}", "recordId": f"fixture-{name}", "email": f"fixture-{name}@example.test",
            "refreshToken": f"refresh-fixture-{name}", "accessToken": f"access-fixture-{name}",
            "expiresAt": now_ms() + 3_600_000, "lastUsed": 0, "addedAt": 100, "enabled": True,
            "workspaces": [{"id": f"fixture-{name}", "name": f"Workspace {name}", "enabled": True}], **extra}


def imported(name: str, **extra: Any) -> dict[str, Any]:
    """The same account as exported from another machine: a new login."""
    return account(name, refreshToken=f"refresh-imported-{name}", accessToken=f"access-imported-{name}", **extra)


def write(accounts: list[dict], **selection: Any) -> None:
    Path(paths.pool_path()).write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0,
                                                   "affinityGeneration": 5, **selection}), encoding="utf-8")


def selection(pool: dict) -> dict:
    return {"pinnedAccountIndex": pool.get("pinnedAccountIndex"), "activeIndex": pool.get("activeIndex"),
            "activeIndexByFamily": pool.get("activeIndexByFamily"), "affinityGeneration": pool.get("affinityGeneration"),
            "lastSwitchReason": [row.get("lastSwitchReason") for row in pool["accounts"]]}


def upstream_identities(home: Path) -> tuple[dict, list[str]]:
    """The pool as codex-multi-auth loads it, and each row's identity with upstream's record id."""
    loaded = oracle.call("load", home)["result"]
    assert loaded is not None, "upstream refused the pool"
    identities = []
    for row in loaded["accounts"]:
        record_id = oracle.call("record_id", home, account=row)["resolved"]
        identities.append(json.dumps([record_id, model.ref(row).workspace]))
    return loaded, identities


def served(home: Path) -> tuple[int, list[str]]:
    """One request through upstream's router: its status and the access tokens that reached upstream."""
    with oracle.session("router_session", home) as router:
        assert router.read()["event"] == "ready"
        done = router.send(cmd="request", id="r0", kind="responses")
        assert router.send(cmd="settle")["settled"]
        router.close()
    return done["status"], [entry["token"] for entry in done["upstream"]]


@pytest.fixture
def home(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert Path(paths.pool_path()).resolve().is_relative_to(temp_home.resolve())
    return temp_home


def test_new_rows_load_and_route_in_upstream_with_their_identities(capsys, home: Path, tmp_path: Path) -> None:
    write([account("a"), account("b")], pinnedAccountIndex=1, activeIndexByFamily={"codex": 1, "gpt-5.2": 0})
    before = store.read_pool()
    file = write_file(tmp_path / "b.json", envelope(account("c"), account("d", currentWorkspaceIndex=0)))
    assert cli(capsys, "import", str(file))[0] == 0
    after = store.read_pool()
    loaded, identities = upstream_identities(home)
    assert identities == [model.identity(row) for row in after["accounts"]] == [
        json.dumps([f"fixture-{name}", f"fixture-{name}"]) for name in "abcd"]
    assert selection(loaded) == selection(after) == {**selection(before), "lastSwitchReason": [None] * 4}
    assert served(home) == (200, ["access-fixture-b"]), "the pin still names b"
    write(after["accounts"], pinnedAccountIndex=3)
    assert served(home) == (200, ["access-fixture-d"]), "an imported row serves"


def test_a_forced_overwrite_keeps_the_rows_identity_and_the_router_uses_the_new_login(capsys, home: Path,
                                                                                     tmp_path: Path) -> None:
    legacy = account("b")
    del legacy["recordId"]
    write([account("a"), legacy], pinnedAccountIndex=1, activeIndexByFamily={"codex": 1})
    before = store.read_pool()
    _, identities_before = upstream_identities(home)
    # The file says the account is disabled there; written over the pinned row here, the pin must
    # still route (an overwritten row is enabled, as a sign-in leaves it).
    file = write_file(tmp_path / "b.json", envelope(imported("b", enabled=False)))
    assert cli(capsys, "import", str(file), "--force")[2].startswith("Overwrote fixture-b@example.test (slot 2)")
    after = store.read_pool()
    loaded, identities = upstream_identities(home)
    assert identities == identities_before == [model.identity(row) for row in before["accounts"]]
    assert selection(loaded) == selection(after) == selection(before)
    assert served(home) == (200, ["access-imported-b"])


def test_an_auto_healed_row_routes_again_with_its_identity_and_the_selection_kept(capsys, home: Path,
                                                                                   tmp_path: Path) -> None:
    """A refused refresh leaves the pinned account invalidated and cooling down for auth-failure, so
    upstream's router cannot serve the pin (the control). A plain import replaces the dead login, and
    the same router serves the pin with it."""
    dead = account("b", authInvalidatedAt=now_ms(), authInvalidationErrorCode="token_invalidated",
                   coolingDownUntil=now_ms() + 300_000, cooldownReason="auth-failure")
    write([account("a"), dead], pinnedAccountIndex=1, activeIndexByFamily={"codex": 1})
    status, tokens = served(home)
    assert (status, tokens) == (503, []), "the control: upstream cannot serve a dead pinned login"
    write([account("a"), dead], pinnedAccountIndex=1, activeIndexByFamily={"codex": 1})
    before = store.read_pool()
    file = write_file(tmp_path / "b.json", envelope(account("a"), imported("b")))
    err = cli(capsys, "import", str(file))[2]
    assert "Replaced fixture-b@example.test (slot 2 needed sign-in: refresh token dead)" in err.splitlines()
    after = store.read_pool()
    loaded, identities = upstream_identities(home)
    assert identities == [model.identity(row) for row in before["accounts"]]
    assert selection(loaded) == selection(after) == selection(before)
    assert served(home) == (200, ["access-imported-b"])


# An import while codex-multi-auth's router is already running (the reorder gate's held-request
# harness, tests/test_reorder.py): the router's manager loaded the pool before the import, one of its
# requests is held at the fake upstream while the import writes, and when it finishes that pre-write
# manager saves, merging by identity under the lock.


def run_import(capsys, home: Path, tmp_path: Path, *, reply: str) -> Any:
    from test_reorder import B, account as reorder_account, run_router
    incoming = [reorder_account("d"), {**B, "refreshToken": "refresh-imported-b", "accessToken": "access-imported-b"}]
    file = write_file(tmp_path / "running.json", envelope(*incoming))
    outputs: list[tuple[int, str, str]] = []
    run = run_router(home, [], reply=reply, write=lambda: outputs.append(cli(capsys, "import", str(file), "--force")))
    [(code, _, err)] = outputs
    assert code == 0 and err.splitlines()[:3] == ["Imported fixture-d@example.test → slot 4",
                                                  "Overwrote fixture-b@example.test (slot 2)",
                                                  "Done: 1 imported, 1 overwritten, 0 skipped"], err
    return run


def assert_the_import_survived(run: Any) -> None:
    from test_reorder import names, record_ids
    assert names(run.written) == names(run.final) == "abcd"
    assert record_ids(run.final) == record_ids(run.written) == ["fixture-a", "fixture-b", "fixture-c", "fixture-d"]
    assert [model.identity(row) for row in run.final["accounts"]] == [model.identity(row) for row in run.written["accounts"]]
    b = run.final["accounts"][1]
    assert (b["refreshToken"], b["accessToken"]) == ("refresh-imported-b", "access-imported-b"), \
        "the pre-write manager's save must not write the old login back"


def test_an_import_survives_the_save_of_a_router_already_running_on_the_pinned_account(capsys, home: Path,
                                                                                       tmp_path: Path) -> None:
    """One file with a new account and a `--force` overwrite of the pinned account: after the stale
    save the appended row keeps its identity, the overwritten row its imported login, the selection
    is as before the import, and the next request goes out with the imported access token."""
    from test_reorder import MODEL_FAMILIES, saved_name, stale_save, write_pool as reorder_pool
    # activeIndex follows the pin, as the router itself leaves it after serving the pinned account.
    reorder_pool(pinnedAccountIndex=1, activeIndex=1, activeIndexByFamily={family: 1 for family in MODEL_FAMILIES})
    run = run_import(capsys, home, tmp_path, reply="break")
    assert run.held == "b"
    save = stale_save(run)
    assert saved_name(save, "pinnedAccountIndex") == "b"
    assert_the_import_survived(run)
    fields = ("pinnedAccountIndex", "activeIndex", "activeIndexByFamily", "affinityGeneration")
    assert {f: run.final.get(f) for f in fields} == {f: run.written.get(f) for f in fields} == \
        {f: run.before.get(f) for f in fields}
    assert run.final["affinityGeneration"] == 5
    assert (run.next, run.next_token) == ("b", "access-imported-b")


def test_an_import_survives_the_save_of_a_router_already_running_in_automatic_mode(capsys, home: Path,
                                                                                   tmp_path: Path) -> None:
    """The same without a pin: the stale save only writes the cursor of the family it served, by
    identity, and every request after it goes out with a login that is on disk."""
    from test_reorder import MODEL_FAMILIES, stale_save, write_pool as reorder_pool
    reorder_pool(activeIndex=1, activeIndexByFamily={family: 1 for family in MODEL_FAMILIES})
    run = run_import(capsys, home, tmp_path, reply="ok")
    stale_save(run)
    assert_the_import_survived(run)
    assert "pinnedAccountIndex" not in run.final and run.final["affinityGeneration"] == 5
    tokens = {row["accessToken"] for row in run.final["accounts"]}
    assert run.next_token in tokens and "access-fixture-b" not in tokens


# A fresh home's starting account: the cursors the import seeds from the file's active account.


def test_a_seeded_fresh_home_loads_in_upstream_and_upstreams_router_picks_by_its_own_score(capsys, home: Path,
                                                                                           tmp_path: Path) -> None:
    """The seeded pool loads in codex-multi-auth with the same cursors and no pin. Codex Swap's router
    starts automatic selection at the seeded cursor. Upstream's router does not: its automatic pick
    is its hybrid score (health, tokens, time since last use, and a per-process pid offset;
    rotation.js selectHybridAccount), which the cursor is no part of, so the first account it serves
    is any saved one (in clean runs mostly the last row, whatever the cursor)."""
    from test_session_pin import our_router
    file = write_file(tmp_path / "f.json", envelope(account("a"), account("b"), account("c"), activeAccountNumber=2))
    assert cli(capsys, "import", str(file))[0] == 0
    ours = store.read_pool()
    assert ours["activeIndex"] == 1 and set(ours["activeIndexByFamily"].values()) == {1}
    loaded = oracle.call("load", home)["result"]
    assert loaded is not None and "pinnedAccountIndex" not in loaded
    assert (loaded["activeIndex"], loaded["activeIndexByFamily"]) == (ours["activeIndex"], ours["activeIndexByFamily"])
    status, tokens = served(home)
    assert status == 200 and len(tokens) == 1 and tokens[0] in {f"access-fixture-{name}" for name in "abc"}
    assert len(store.read_pool()["accounts"]) == 3 and "pinnedAccountIndex" not in store.read_pool()
    Path(paths.pool_path()).unlink()
    assert cli(capsys, "import", str(file))[0] == 0
    assert our_router(home, None)[0]["served"] == ["b"], "Codex Swap's router starts at the seeded cursor"
