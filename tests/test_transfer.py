"""`export`, `import` and `import-usage` (transfer.py, ported from Claude Swap's transfer.py) against the
real pool layer in fixture homes with fake, opaque tokens: the envelope in each mode, every input check
and message, matching, the skip/overwrite/auto-heal rules, aliases, the selection, the run-session
warning, a refresh in flight, the round trip, the usage hold and that no token leaves the export file.
The pool after an import is checked against codex-multi-auth in test_transfer_oracle.py."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import Any

import pytest

from codex_swap import autoswitch, cli as cli_module, data_paths, model, sessions, transfer, usage_store
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.auth import refresh
from codex_swap.pool import paths, store
from codex_swap.pool.record_id import derive_record_id, resolve_record_id
from codex_swap.usage_store import UsageStore
from test_cli import CLAIM, FAR, Fetches, cli, entry, has_line, jwt, offline, saved, seed_usage, write_pool  # noqa: F401
from test_refresh import FakeTokenEndpoint, Reply, access_token, token_body

TOKEN = re.compile(r"fixture-sensitive|imported-(refresh|access)")


@pytest.fixture(autouse=True)
def inside_the_fixture(temp_home: Path) -> Path:
    """Every command here runs on a fixture home: the pool, the Codex home and the data root."""
    for path in (paths.pool_path(), paths.codex_home(), data_paths.data_root()):
        assert Path(path).resolve().is_relative_to(temp_home.resolve()), path
    return temp_home


def use_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    """Point every path at another fixture home (another machine)."""
    (home / ".codex" / "multi-auth").mkdir(parents=True, exist_ok=True)
    for variable, value in {
        "HOME": home, "USERPROFILE": home, "CODEX_HOME": home / ".codex",
        "CODEX_MULTI_AUTH_DIR": home / ".codex" / "multi-auth", "XDG_CONFIG_HOME": home / ".config",
        "APPDATA": home / "AppData", "XDG_DATA_HOME": home / ".local" / "share",
    }.items():
        monkeypatch.setenv(variable, str(value))
    for path in (paths.pool_path(), data_paths.data_root()):
        assert Path(path).resolve().is_relative_to(home.resolve())
    return home


def login(i: int, email: str | None = None, *, workspace: str | None = None, **extra: Any) -> dict:
    """A saved login with opaque tokens (no usage request is ever made for it)."""
    row = entry(i, email or f"user{i}@example.test", **extra)
    if workspace is not None:
        row["accountId"] = workspace
        row["workspaces"] = [{"id": workspace, "name": f"Team {workspace}", "enabled": True}]
    return row


def envelope(*rows: dict, aliases: dict[int, str] | None = None, **fields: Any) -> dict:
    """An export file as `export` writes it (default mode) for these pool rows."""
    accounts = []
    for number, row in enumerate(rows, start=1):
        item: dict[str, Any] = {"number": number, "email": row["email"],
                                "row": {"recordId": resolve_record_id(row),
                                        **{f: row[f] for f in transfer.LOGIN_FIELDS[1:] if f in row}}}
        if aliases and number in aliases:
            item["alias"] = aliases[number]
        accounts.append(item)
    return {"version": 1, "exportedAt": "2026-11-30T00:00:00Z", "exportedFrom": "macos", "swapVersion": "0",
            "encrypted": False, "activeAccountNumber": None, "accounts": accounts, **fields}


def write_file(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")
    return path


def pool_bytes() -> bytes | None:
    path = Path(paths.pool_path())
    return path.read_bytes() if path.exists() else None


def selection(pool: dict) -> dict:
    return {"pinnedAccountIndex": pool.get("pinnedAccountIndex"), "activeIndex": pool.get("activeIndex"),
            "activeIndexByFamily": pool.get("activeIndexByFamily"), "affinityGeneration": pool.get("affinityGeneration"),
            "lastSwitchReason": [row.get("lastSwitchReason") for row in pool["accounts"]]}


def aliases() -> dict[str, str]:
    return {k: v.alias for k, v in AccountsMeta().load().items() if v.alias}


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def quarantine(account: dict, token: str, reason: str = "invalid_grant") -> None:
    path = data_paths.autoswitch_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schemaVersion": 1, "quarantine": {model.identity(account): {
        "email": account["email"], "reason": reason, "at": "2026-11-30T00:00:00Z",
        "refreshTokenFingerprint": fingerprint(token)}}}))


# export


def test_export_default_mode_carries_the_login_fields_and_alias_only(capsys, tmp_path: Path) -> None:
    rows = [login(0, lastUsed=99, lastSwitchReason="manual", rateLimitResetTimes={"codex": FAR},
                  coolingDownUntil=FAR, cooldownReason="rate-limit"),
            login(1, accountIdSource="manual", accountLabel="Team", currentWorkspaceIndex=0,
                  codexCliMirror={"forAccountId": "fixture-workspace-1", "accountId": "fixture-native-1"},
                  authInvalidatedAt=5, authInvalidationErrorCode="token_invalidated")]
    write_pool(rows, pinnedAccountIndex=1, activeIndexByFamily={"codex": 1}, affinityGeneration=3)
    AccountsMeta().set_field(model.identity(rows[1]), "alias", "dev")
    AccountsMeta().set_field(model.identity(rows[1]), "threshold", 80.0)
    AccountsMeta().set_field(model.identity(rows[1]), "priority", 2)
    out_path = tmp_path / "backup.json"
    code, out, err = cli(capsys, "export", str(out_path))
    assert (code, out) == (0, "")
    assert lines_of(err)[0] == f"Exported 2 account(s) to {out_path}"
    assert lines_of(err)[1:] == [transfer.EXPORT_WARNING, transfer.MOVE_NOTE]
    data = json.loads(out_path.read_text())
    assert list(data) == ["version", "exportedAt", "exportedFrom", "swapVersion", "encrypted", "activeAccountNumber",
                          "accounts"]
    assert data["version"] == 1 and data["encrypted"] is False and data["activeAccountNumber"] == 2
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", data["exportedAt"])
    assert data["exportedFrom"] == transfer._platform_tag() and data["swapVersion"] == cli_module._version()
    first, second = data["accounts"]
    assert list(first) == ["number", "email", "row"] and list(second) == ["number", "email", "row", "alias"]
    assert (first["number"], first["email"], second["alias"]) == (1, "user0@example.test", "dev")
    # Exactly the login fields; no runtime marker, no threshold or priority (Claude Swap carries the alias only).
    assert list(first["row"]) == ["recordId", "accountId", "email", "refreshToken", "accessToken", "expiresAt",
                                  "enabled", "addedAt", "workspaces"]
    assert list(second["row"]) == ["recordId", "accountId", "accountIdSource", "accountLabel", "email", "refreshToken",
                                   "accessToken", "expiresAt", "enabled", "addedAt", "workspaces",
                                   "currentWorkspaceIndex", "codexCliMirror"]
    assert second["row"]["codexCliMirror"] == rows[1]["codexCliMirror"]
    assert not set(transfer.RUNTIME_FIELDS) & (set(first["row"]) | set(second["row"]))
    assert set(transfer.LOGIN_FIELDS) | set(transfer.RUNTIME_FIELDS) >= set(rows[0]) | set(rows[1])
    if os.name != "nt":
        assert out_path.stat().st_mode & 0o777 == 0o600


def lines_of(text: str) -> list[str]:
    return text.splitlines()


def test_export_full_carries_the_whole_row_and_both_modes_the_resolved_record_id(capsys, tmp_path: Path) -> None:
    legacy = login(0, lastUsed=99, lastSwitchReason="manual", rateLimitResetTimes={"codex": FAR})
    del legacy["recordId"]
    write_pool([legacy, login(1)])
    assert cli(capsys, "export", str(tmp_path / "full.json"), "--full")[0] == 0
    assert cli(capsys, "export", str(tmp_path / "slim.json"))[0] == 0
    full = json.loads((tmp_path / "full.json").read_text())["accounts"]
    slim = json.loads((tmp_path / "slim.json").read_text())["accounts"]
    stored = store.read_pool()["accounts"]
    assert full[0]["row"] == {**stored[0], "recordId": derive_record_id(legacy)}
    assert full[1]["row"] == stored[1]
    assert slim[0]["row"]["recordId"] == derive_record_id(legacy) == resolve_record_id(full[0]["row"])
    assert {"lastUsed", "lastSwitchReason", "rateLimitResetTimes"} <= set(full[0]["row"])


def test_export_to_stdout_is_pure_json_and_every_notice_goes_to_stderr(capsys) -> None:
    write_pool([login(0)])
    code, out, err = cli(capsys, "export", "-")
    assert code == 0 and json.loads(out)["accounts"][0]["email"] == "user0@example.test"
    assert out.endswith("}\n") and "Exported" not in err
    assert lines_of(err) == [transfer.EXPORT_WARNING, transfer.MOVE_NOTE]


def test_export_one_account_by_slot_alias_or_email(capsys) -> None:
    rows = [login(0), login(1), login(2, "user0@example.test")]
    write_pool(rows, pinnedAccountIndex=0)
    AccountsMeta().set_field(model.identity(rows[1]), "alias", "dev")
    for target, email in (("1", "user0@example.test"), ("dev", "user1@example.test"),
                          ("user1@example.test", "user1@example.test")):
        data = json.loads(cli(capsys, "export", "-", "--account", target)[1])
        assert [item["email"] for item in data["accounts"]] == [email]
        # The selected account (slot 1) is carried only when it is in the payload.
        assert data["activeAccountNumber"] == (1 if target == "1" else None)
    assert cli(capsys, "export", "-", "--account", "9")[1:] == ("", "Error: account not found: 9\n")
    assert cli(capsys, "export", "-", "--account", "nobody@example.test")[2] == \
        "Error: account not found: nobody@example.test\n"
    code, out, err = cli(capsys, "export", "-", "--account", "user0@example.test")
    assert (code, out) == (1, "") and err.startswith("Error: Email 'user0@example.test' is ambiguous")


def test_export_errors(capsys, tmp_path: Path) -> None:
    assert cli(capsys, "export", str(tmp_path / "x.json"))[2] == "Error: no accounts to export — run coswap add first\n"
    write_pool([login(0)])
    assert cli(capsys, "export", str(tmp_path))[2] == \
        f"Error: export destination must be a file path, not a directory: {tmp_path}\n"
    missing = tmp_path / "missing" / "x.json"
    assert cli(capsys, "export", str(missing))[2] == f"Error: could not write {missing}: No such file or directory\n"
    assert not list(tmp_path.glob("*.tmp"))


def test_an_account_without_an_email_is_skipped_or_refused(capsys, tmp_path: Path) -> None:
    nameless = login(1)
    del nameless["email"]
    write_pool([login(0), nameless])
    code, _, err = cli(capsys, "export", str(tmp_path / "x.json"))
    assert code == 0 and lines_of(err)[:2] == [
        "Skipping Account-2 (Saved account): its saved login names no email — sign in again with: coswap add 2",
        f"Exported 1 account(s) to {tmp_path / 'x.json'}"]
    assert cli(capsys, "export", "-", "--account", "2")[1:] == (
        "", "Error: no exportable login for account 2 (Saved account): its saved login names no email\n")
    write_pool([nameless])
    assert cli(capsys, "export", "-")[2] == ("Skipping Account-1 (Saved account): its saved login names no email — "
                                             "sign in again with: coswap add 1\nError: no exportable accounts — no "
                                             "saved login names an email. Sign in again with: coswap add <number>\n")


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_export_replaces_a_planted_symlink_instead_of_writing_through_it(capsys, tmp_path: Path) -> None:
    write_pool([login(0)])
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    link = tmp_path / "backup.json"
    link.symlink_to(victim)
    assert cli(capsys, "export", str(link))[0] == 0
    assert victim.read_text() == "keep me"
    assert not link.is_symlink() and json.loads(link.read_text())["version"] == 1
    assert link.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("argv", "message"), [
    (["export", ""], "'export' requires a non-empty PATH"),
    (["import", ""], "'import' requires a non-empty PATH"),
    (["import-usage", ""], "'import-usage' requires a non-empty PATH"),
    (["export"], "argument --export: expected one argument"),
    (["list", "--account", "1"], "--account can only be used with 'export'"),
    (["import", "x.json", "--account", "1"], "--account can only be used with 'export'"),
    (["list", "--full"], "--full can only be used with 'export'"),
    (["import", "x.json", "--full"], "--full can only be used with 'export'"),
    (["export", "x.json", "--force"], "--force can only be used with 'import' or 'switch <num|email>'"),
    (["switch", "--force"], "--force can only be used with 'import' or 'switch <num|email>'"),
    (["add", "--force"], "--force can only be used with 'import' or 'switch <num|email>'"),
    (["import", "x.json", "--hold", "5"], "--hold can only be used with 'import-usage'"),
    (["import-usage", "x.json", "--hold", "-1"], "--hold must be a non-negative number of seconds"),
    (["import-usage", "x.json", "--hold", "nan"], "--hold must be a non-negative number of seconds"),
    (["import-usage", "x.json", "--hold", "inf"], "--hold must be a non-negative number of seconds"),
    (["import-usage", "x.json", "--hold", "soon"], "argument --hold: invalid float value: 'soon'"),
    (["export", "x.json", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["import", "x.json", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["import-usage", "x.json", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["export", "a.json", "--import", "b.json"], "argument --import: not allowed with argument --export"),
])
def test_transfer_usage_errors(capsys, argv: list[str], message: str) -> None:
    code, out, err = cli(capsys, *argv)
    assert (code, out) == (1, "")
    assert err.splitlines()[0].startswith("usage: coswap"), err
    assert err.splitlines()[-1] == f"coswap: error: {message}"
    assert pool_bytes() is None


def test_the_help_lists_the_transfer_verbs_and_flags(capsys) -> None:
    out = cli(capsys, "--help")[1]
    assert has_line(out, r"  coswap export <path>\s+export accounts")
    assert has_line(out, r"  coswap import <path>\s+import accounts")
    assert has_line(out, r"  coswap import-usage <path>\s+adopt usage another machine read \(list --json\)")
    assert has_line(out, r"  coswap import-usage usage.json --hold 600  # adopt another machine's list --json")
    for flag in ("--account NUM|EMAIL", "--full", "--hold SECONDS"):
        assert has_line(out, rf"  {re.escape(flag)}\s+.*"), flag


def test_transfer_commands_recover_a_dead_engine_and_refuse_root(capsys, monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli_module, "recover_engine_pin", lambda argv: calls.append(argv))
    write_pool([login(0)])
    cli(capsys, "export", "-")
    cli(capsys, "import", str(tmp_path / "none.json"))
    cli(capsys, "import-usage", str(tmp_path / "none.json"))
    assert [argv[0] for argv in calls] == ["export", "import", "import-usage"]
    if os.name != "nt":
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(cli_module, "running_in_container", lambda: False)
        for verb in ("export", "import", "import-usage"):
            assert cli(capsys, verb, "-")[2] == "Error: Do not run this script as root (unless running in a container)\n"


# import: reading and validation


def stdin_bytes(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", TextIOWrapper(BytesIO(data), encoding="utf-8"))


def test_import_source_checks(capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert cli(capsys, "import", str(missing))[2] == f"Error: import file not found: {missing}\n"
    assert cli(capsys, "import", str(tmp_path))[2] == \
        f"Error: import source must be a file path, not a directory: {tmp_path}\n"
    binary = tmp_path / "backup.gpg"
    binary.write_bytes(b"\x8c\x0d\x04\x09\x03\x02\xff\xfe")
    assert cli(capsys, "import", str(binary))[2] == (
        f"Error: {binary} is not UTF-8 text — if it is an encrypted backup, decrypt it first "
        "(e.g. gpg -d backup.gpg | coswap import -)\n")
    stdin_bytes(monkeypatch, b"\x8c\x0d\x04\x09\x03\x02\xff\xfe")
    assert cli(capsys, "import", "-")[2] == ("Error: piped input is not UTF-8 text — decrypt an encrypted backup first "
                                             "(e.g. gpg -d backup.gpg | coswap import -)\n")
    stdin_bytes(monkeypatch, json.dumps(envelope(login(0))).encode())
    assert cli(capsys, "import", "-")[0] == 0 and saved()["accounts"][0]["email"] == "user0@example.test"


def bad_row(**changes: Any) -> dict:
    data = envelope(login(0))
    data["accounts"][0]["row"].update(changes)
    data["accounts"][0]["row"] = {k: v for k, v in data["accounts"][0]["row"].items() if v != "DROP"}
    return data


@pytest.mark.parametrize(("data", "message"), [
    ("{not json", "export file is not valid JSON: Expecting property name enclosed in double quotes: line 1 column 2 "
                  "(char 1)"),
    ([], "export file must be a JSON object"),
    ({**envelope(login(0)), "version": 2}, "unsupported export version: 2 (expected 1)"),
    ({**envelope(login(0)), "version": "fixture-sensitive-refresh-0"}, "unsupported export version: a string (expected 1)"),
    ({**envelope(login(0)), "version": True}, "unsupported export version: True (expected 1)"),
    ({**envelope(login(0)), "encrypted": True}, "encrypted exports are not supported in this version — decrypt before "
                                                "piping (e.g. gpg -d backup.gpg | coswap import -)"),
    ({**envelope(login(0)), "accounts": []}, "export file has no accounts to import"),
    ({**envelope(login(0)), "accounts": None}, "export file has no accounts to import"),
    ({**envelope(login(0)), "accounts": ["x"]}, "account entry must be a JSON object"),
    ({**envelope(login(0)), "accounts": [{"number": 1, "email": "fixture-sensitive-refresh-0"}]},
     "invalid or missing email in imported account 1: a string"),
    ({**envelope(login(0)), "accounts": [{"number": 1}]}, "invalid or missing email in imported account 1: None"),
    ({**envelope(login(0)), "accounts": [{"number": "1", "email": "a@example.test"}]},
     "invalid slot number in imported account (a@example.test): a string"),
    ({**envelope(login(0)), "accounts": [{"number": 0, "email": "a@example.test"}]},
     "invalid slot number in imported account (a@example.test): 0"),
    ({**envelope(login(0)), "accounts": [{"number": True, "email": "a@example.test"}]},
     "invalid slot number in imported account (a@example.test): True"),
    (envelope(login(0), aliases={1: ["x"]}), "alias for user0@example.test must be a string, got list"),
    (envelope(login(0), aliases={1: "12"}), "invalid alias for user0@example.test: alias '12' cannot be purely "
                                             "numeric (reserved for slot numbers)"),
    (envelope(login(0), aliases={1: "dev"}) | {"accounts": envelope(login(0), login(1), aliases={1: "dev", 2: "DEV"})[
        "accounts"]}, "duplicate alias in export: dev"),
    (envelope(login(0), login(0)), "duplicate account in export: user0@example.test (workspace=Personal)"),
    (envelope(login(0), {k: v for k, v in login(1, "user0@example.test").items() if k != "accountId"}),
     "duplicate account in export: user0@example.test (workspace=Personal)"),
    ({**envelope(login(0)), "accounts": [{"number": 1, "email": "user0@example.test", "row": "x"}]},
     "row for user0@example.test must be a JSON object"),
    (bad_row(refreshToken="DROP"), "row for user0@example.test: refreshToken must be a non-empty string"),
    (bad_row(refreshToken="  "), "row for user0@example.test: refreshToken must be a non-empty string"),
    (bad_row(accessToken=5), "row for user0@example.test: accessToken must be a string"),
    (bad_row(accountId=["x"]), "row for user0@example.test: accountId must be a string"),
    (bad_row(recordId=""), "row for user0@example.test: recordId must be a non-empty string"),
    (bad_row(accountIdSource="cookie"), "row for user0@example.test: accountIdSource must be one of token, id_token, "
                                        "org, manual"),
    (bad_row(expiresAt="soon"), "row for user0@example.test: expiresAt must be a number"),
    (bad_row(addedAt=True), "row for user0@example.test: addedAt must be a number"),
    (bad_row(enabled="yes"), "row for user0@example.test: enabled must be a boolean"),
    (bad_row(workspaces={"id": "x"}), "row for user0@example.test: workspaces must be a list of objects"),
    (bad_row(workspaces=[{"id": "x"}]), "row for user0@example.test: workspaces must be objects with a string id and a "
                                        "boolean enabled"),
    (bad_row(currentWorkspaceIndex=1), "row for user0@example.test: currentWorkspaceIndex must be the index of one of "
                                       "its workspaces"),
    (bad_row(codexCliMirror={"forAccountId": "x"}), "row for user0@example.test: codexCliMirror must be an object with "
                                                    "a forAccountId and an accountId"),
    (bad_row(email="other@example.test"), "row for user0@example.test: its email does not match the account's"),
])
def test_import_refuses_a_malformed_file_and_writes_nothing(capsys, tmp_path: Path, data: Any, message: str) -> None:
    write_pool([login(5)])
    before = pool_bytes()
    code, out, err = cli(capsys, "import", str(write_file(tmp_path / "backup.json", data)))
    assert (code, out, err) == (1, "", f"Error: {message}\n")
    assert pool_bytes() == before and not data_paths.accounts_path().exists()
    assert not TOKEN.search(err)


def test_a_malformed_row_after_valid_ones_writes_nothing(capsys, tmp_path: Path) -> None:
    write_pool([login(5)])
    before = pool_bytes()
    data = envelope(login(0), login(1), aliases={1: "dev"})
    data["accounts"][1]["row"]["workspaces"] = "broken"
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", data)))[0] == 1
    assert pool_bytes() == before and aliases() == {}


# import: matching, writing, selection


def test_new_accounts_are_appended_keeping_every_slot_and_the_selection(capsys, tmp_path: Path) -> None:
    local = [login(0, lastSwitchReason="manual"), login(1)]
    write_pool(local, pinnedAccountIndex=1, activeIndexByFamily={"codex": 1, "gpt-5.1": 0}, affinityGeneration=4)
    before = store.read_pool()
    data = envelope(login(2), login(3, accountIdSource="manual", accountLabel="Team"), aliases={2: "ops"})
    data["accounts"][0]["number"], data["accounts"][1]["number"] = 1, 7  # slot 1 is taken; 7 is past the end
    code, out, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", data)))
    assert (code, out) == (0, "")
    assert lines_of(err) == ["Imported user2@example.test → slot 3", "Imported user3@example.test → slot 4",
                             "Done: 2 imported, 0 overwritten, 0 skipped"]
    after = store.read_pool()
    assert [row["email"] for row in after["accounts"]] == ["user0@example.test", "user1@example.test",
                                                         "user2@example.test", "user3@example.test"]
    assert after["accounts"][:2] == before["accounts"]
    assert selection(after) == {**selection(before), "lastSwitchReason": ["manual", None, None, None]}
    imported = after["accounts"][3]
    assert {k: imported.get(k) for k in ("recordId", "accountIdSource", "accountLabel", "enabled", "addedAt")} == {
        "recordId": "fixture-3", "accountIdSource": "manual", "accountLabel": "Team", "enabled": True, "addedAt": 4}
    assert aliases() == {model.identity(imported): "ops"}


def test_existing_accounts_are_skipped_without_force(capsys, tmp_path: Path) -> None:
    local = [login(0), login(1)]
    write_pool(local, pinnedAccountIndex=0)
    before = pool_bytes()
    file = write_file(tmp_path / "b.json", envelope({**login(1), "refreshToken": "imported-refresh-1"}, login(0)))
    code, _, err = cli(capsys, "import", str(file))
    assert code == 0 and lines_of(err) == ["Skipped user1@example.test (already exists, use --force)",
                                           "Skipped user0@example.test (already exists, use --force)",
                                           "Done: 0 imported, 0 overwritten, 2 skipped"]
    assert pool_bytes() == before


def test_force_overwrites_in_place_keeping_slot_identity_and_this_machines_runtime_state(capsys, tmp_path: Path) -> None:
    legacy = login(1, rateLimitResetTimes={"codex": FAR}, lastSwitchReason="rotation", lastUsed=7)
    del legacy["recordId"]
    local = [login(0), legacy, login(2, enabled=False)]
    write_pool(local, pinnedAccountIndex=0, activeIndexByFamily={"codex": 0}, affinityGeneration=9)
    identities = [model.identity(row) for row in local]
    meta = AccountsMeta()
    meta.set_field(identities[1], "alias", "old")
    meta.set_field(identities[1], "threshold", 85.0)
    meta.set_field(identities[1], "priority", 3)
    meta.set_field(identities[2], "alias", "keepme")
    before = store.read_pool()
    incoming = [{**login(1), "recordId": "other-machine-id", "refreshToken": "imported-refresh-1",
                 "accessToken": "imported-access-1", "accountLabel": "Renamed", "enabled": False},
                {**login(2), "refreshToken": "imported-refresh-2", "accessToken": "imported-access-2"}]
    file = write_file(tmp_path / "b.json", envelope(*incoming, aliases={1: "new"}))
    code, _, err = cli(capsys, "import", str(file), "--force")
    assert code == 0 and lines_of(err) == ["Overwrote user1@example.test (slot 2)", "Overwrote user2@example.test (slot 3)",
                                           "Done: 0 imported, 2 overwritten, 0 skipped"]
    after = store.read_pool()
    assert selection(after) == selection(before)
    assert [model.identity(row) for row in after["accounts"]] == identities, "slots and identities are kept"
    second, third = after["accounts"][1], after["accounts"][2]
    assert (second["refreshToken"], second["accessToken"], second["accountLabel"]) == (
        "imported-refresh-1", "imported-access-1", "Renamed")
    assert second["recordId"] == derive_record_id(legacy), "a legacy row's identity is stored before the overwrite"
    assert second["rateLimitResetTimes"] == {"codex": FAR} and second["lastSwitchReason"] == "rotation"
    assert second["enabled"] is True and third["enabled"] is True, \
        "an overwritten account is enabled, as a sign-in to it leaves it, whatever the file says"
    # The file's alias replaces the local one, or with none drops it (Claude Swap rebuilds the record);
    # threshold and priority, which the file does not carry, stay.
    loaded = AccountsMeta().load(identities)
    assert (loaded[identities[1]].alias, loaded[identities[1]].policy.threshold,
            loaded[identities[1]].policy.priority) == ("new", 85.0, 3)
    assert loaded[identities[2]].alias == ""


def test_matching_follows_the_pool_matcher_never_the_email_alone(capsys, tmp_path: Path) -> None:
    local = [login(0, "same@example.test", workspace="ws-a"), login(1, "same@example.test", workspace="ws-b")]
    write_pool(local)
    incoming = [{**login(1, "same@example.test", workspace="ws-b"), "refreshToken": "imported-refresh-b"},
                {**login(2, "same@example.test", workspace="ws-c"), "refreshToken": "imported-refresh-c"}]
    code, _, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(*incoming))), "--force")
    assert code == 0 and lines_of(err) == ["Overwrote same@example.test (slot 2)", "Imported same@example.test → slot 3",
                                           "Done: 1 imported, 1 overwritten, 0 skipped"]
    rows = store.read_pool()["accounts"]
    assert [(row["accountId"], row["refreshToken"]) for row in rows] == [
        ("ws-a", "fixture-sensitive-refresh-0"), ("ws-b", "imported-refresh-b"), ("ws-c", "imported-refresh-c")]


def test_an_alias_already_used_by_another_account_is_dropped(capsys, tmp_path: Path) -> None:
    local = [login(0), login(1)]
    write_pool(local)
    AccountsMeta().set_field(model.identity(local[0]), "alias", "dev")
    AccountsMeta().set_field(model.identity(local[1]), "alias", "ops")
    file = write_file(tmp_path / "b.json", envelope(login(2), {**login(1), "refreshToken": "imported-refresh-1"},
                                                    aliases={1: "dev", 2: "ops"}))
    code, _, err = cli(capsys, "import", str(file), "--force")
    assert code == 0 and lines_of(err)[0] == ("Warning: alias 'dev' for user2@example.test already used by an existing "
                                              "account, dropping the imported alias")
    assert lines_of(err)[1:] == ["Imported user2@example.test → slot 3", "Overwrote user1@example.test (slot 2)",
                                 "Done: 1 imported, 1 overwritten, 0 skipped"]
    assert aliases() == {model.identity(local[0]): "dev", model.identity(local[1]): "ops"}


def test_an_alias_another_process_takes_during_the_import_is_dropped_under_the_lock(
        capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The first pass found 'dev' free; another process gives it to a saved account before the aliases are
    written. The check under the metadata lock drops the imported alias rather than save it twice."""
    local = [login(0)]
    write_pool(local)
    real = store.transaction

    def then_another_process(change: Any, *args: Any, **kwargs: Any) -> Any:
        saved_pool = real(change, *args, **kwargs)
        AccountsMeta().set_field(model.identity(local[0]), "alias", "dev")
        return saved_pool

    monkeypatch.setattr(store, "transaction", then_another_process)
    code, _, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(login(1), aliases={1: "dev"}))))
    assert code == 0 and lines_of(err) == [
        "Imported user1@example.test → slot 2",
        "Warning: alias 'dev' for user1@example.test already used by an existing account, dropping the imported alias",
        "Done: 1 imported, 0 overwritten, 0 skipped"]
    assert aliases() == {model.identity(local[0]): "dev"}


def test_a_corrupt_accounts_file_refuses_the_import_before_the_pool_changes(capsys, tmp_path: Path) -> None:
    write_pool([login(0)])
    before = pool_bytes()
    data_paths.accounts_path().parent.mkdir(parents=True, exist_ok=True)
    data_paths.accounts_path().write_text("{broken")
    code, _, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(login(1)))))
    assert code == 1 and err.endswith("is not valid JSON; fix or delete it before changing account settings\n")
    assert pool_bytes() == before


def test_an_unreadable_pool_writes_nothing(capsys, tmp_path: Path) -> None:
    Path(paths.pool_path()).write_text("{broken")
    for argv in (["export", "-"], ["import", str(write_file(tmp_path / "b.json", envelope(login(1))))]):
        assert cli(capsys, *argv)[1:] == ("", "Error: Saved account storage could not be validated.\n")
    assert Path(paths.pool_path()).read_text() == "{broken"


def test_import_into_an_empty_home_creates_the_pool_and_never_writes_codex_auth(capsys, tmp_path: Path) -> None:
    auth = Path(paths.codex_home()) / "auth.json"
    auth.write_text('{"fixture": true}')
    code, _, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(login(0), login(1)))))
    assert code == 0 and lines_of(err)[-1] == "Done: 2 imported, 0 overwritten, 0 skipped"
    assert [row["email"] for row in saved()["accounts"]] == ["user0@example.test", "user1@example.test"]
    assert auth.read_text() == '{"fixture": true}'


# import: dead tokens (Claude Swap's auto-heal) and fingerprints


def dead(i: int, token: str | None = None) -> dict:
    """A row as a refused refresh leaves it (refresh._persist_failure): marked invalidated and cooling
    down for auth-failure."""
    return login(i, authInvalidatedAt=int(time.time() * 1000), authInvalidationErrorCode="token_invalidated",
                 coolingDownUntil=FAR, cooldownReason="auth-failure")


def test_a_needs_sign_in_login_is_replaced_without_force(capsys, tmp_path: Path) -> None:
    local = [login(0), dead(1)]
    write_pool(local, pinnedAccountIndex=0)
    seed_usage(local[1], 10, error="invalid_grant", backoff=600)
    file = write_file(tmp_path / "b.json", envelope(login(0), {**login(1), "refreshToken": "imported-refresh-1"}))
    code, _, err = cli(capsys, "import", str(file))
    assert code == 0 and lines_of(err) == [
        "Skipped user0@example.test (already exists, use --force)",
        "Replaced user1@example.test (slot 2 needed sign-in: refresh token dead)",
        "Done: 0 imported, 0 overwritten, 1 skipped, 1 replaced (dead token)"]
    healed = store.read_pool()["accounts"][1]
    assert healed["refreshToken"] == "imported-refresh-1"
    assert not {"authInvalidatedAt", "authInvalidationErrorCode", "coolingDownUntil", "cooldownReason"} & set(healed)
    assert model.health(healed, time.time() * 1000) == "Ready"
    entry_ = UsageStore().entries([model.identity(healed)])[model.identity(healed)]
    assert (entry_.consecutive_failures, entry_.last_error, entry_.backoff_until) == (0, None, None)


def test_a_quarantined_login_is_replaced_and_its_quarantine_released(capsys, tmp_path: Path) -> None:
    local = [login(0), login(1)]
    write_pool(local)
    quarantine(local[1], local[1]["refreshToken"])
    file = write_file(tmp_path / "b.json", envelope({**login(1), "refreshToken": "imported-refresh-1"}))
    code, _, err = cli(capsys, "import", str(file))
    assert code == 0 and lines_of(err)[0] == "Replaced user1@example.test (slot 2 was quarantined: refresh token dead)"
    assert autoswitch.quarantined_logins() == {}


def test_a_login_quarantined_for_being_codexs_own_is_no_dead_token(capsys, tmp_path: Path) -> None:
    """The engine quarantines a login that is also Codex's own sign-in, which still works: a plain
    import skips it, as any healthy login, and only --force replaces it."""
    local = [login(0), login(1)]
    write_pool(local)
    quarantine(local[1], local[1]["refreshToken"], reason="codex-login")
    before = pool_bytes()
    file = write_file(tmp_path / "b.json", envelope({**login(1), "refreshToken": "imported-refresh-1"}))
    assert lines_of(cli(capsys, "import", str(file))[2])[0] == "Skipped user1@example.test (already exists, use --force)"
    assert pool_bytes() == before and autoswitch.quarantined_logins() != {}
    assert autoswitch.quarantined_logins(dead_only=True) == {}


def test_a_verdict_on_an_earlier_token_never_condemns_the_current_one(capsys, tmp_path: Path) -> None:
    """The quarantine names the token it judged: a refresh since then makes the account healthy, and a
    plain import must still skip it."""
    local = [login(0), login(1)]
    write_pool(local)
    quarantine(local[1], "fixture-sensitive-refresh-rotated-away")
    before = pool_bytes()
    file = write_file(tmp_path / "b.json", envelope({**login(1), "refreshToken": "imported-refresh-1"}))
    assert lines_of(cli(capsys, "import", str(file))[2])[0] == "Skipped user1@example.test (already exists, use --force)"
    assert pool_bytes() == before
    assert autoswitch.quarantined_logins() != {}, "a skipped account's verdict stays"


def test_dead_is_decided_inside_the_transaction_on_the_current_row(capsys, monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path: Path) -> None:
    """A refresh between the state-file read and the pool write rotates the token: the import must see
    the healthy row it is about to write over, not the verdict it read earlier."""
    local = [login(0), login(1)]
    write_pool(local)
    quarantine(local[1], local[1]["refreshToken"])
    real = store.transaction

    def refreshed_first(change: Any, *args: Any, **kwargs: Any) -> Any:
        def rotate(pool: dict) -> dict:
            pool["accounts"][1]["refreshToken"] = "fixture-sensitive-refresh-rotated"
            return pool
        real(rotate)
        return real(change, *args, **kwargs)

    monkeypatch.setattr(store, "transaction", refreshed_first)
    file = write_file(tmp_path / "b.json", envelope({**login(1), "refreshToken": "imported-refresh-1"}))
    assert lines_of(cli(capsys, "import", str(file))[2])[0] == "Skipped user1@example.test (already exists, use --force)"
    assert saved()["accounts"][1]["refreshToken"] == "fixture-sensitive-refresh-rotated"


def test_force_over_a_dead_login_says_the_verdict_was_cleared_and_whether_it_is_the_same_token(
        capsys, tmp_path: Path) -> None:
    local = [dead(0), dead(1)]
    write_pool(local)
    file = write_file(tmp_path / "b.json", envelope(login(0), {**login(1), "refreshToken": "imported-refresh-1"}))
    code, _, err = cli(capsys, "import", str(file), "--force")
    assert code == 0 and lines_of(err) == [
        "Overwrote user0@example.test (slot 1)",
        "  └ cleared this slot's stored dead-token verdict",
        "  └ this import holds the same credential generation the verdict condemned; another permanent auth failure "
        "will mark it dead again — recover with a newer export or a re-login (coswap add 1)",
        "Overwrote user1@example.test (slot 2)",
        "  └ cleared this slot's stored dead-token verdict",
        "Done: 0 imported, 2 overwritten, 0 skipped",
        "Note: user0@example.test is the selected account — managed Codex sessions use the imported login from their "
        "next request; no switch is needed."]


# import: sessions and the selected account


def test_overwriting_a_running_sessions_account_warns_and_the_selected_account_gets_a_note(
        capsys, tmp_path: Path) -> None:
    local = [login(0), login(1)]
    write_pool(local, pinnedAccountIndex=1)
    sessions.register(str(tmp_path), model.identity(local[1]))
    file = write_file(tmp_path / "b.json", envelope({**login(1), "refreshToken": "imported-refresh-1"}))
    code, _, err = cli(capsys, "import", str(file), "--force")
    assert code == 0 and lines_of(err) == [
        f"Warning: user1@example.test (slot 2) has a live session-mode Codex instance (PID {os.getpid()}); it uses the "
        "imported login from its next request.",
        "Overwrote user1@example.test (slot 2)",
        "Done: 0 imported, 1 overwritten, 0 skipped",
        "Note: user1@example.test is the selected account — managed Codex sessions use the imported login from their "
        "next request; no switch is needed."]


def test_import_is_not_refused_inside_a_run_session(capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Claude Swap's import is not one of _refuse_session_shell's call sites."""
    write_pool([login(0)])
    sessions.register(str(tmp_path), model.identity(login(0)))
    monkeypatch.setenv("CODEX_SWAP_SESSION", str(os.getpid()))
    assert cli(capsys, "switch", "1")[2].startswith("Error: ")  # the guard is live here
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(login(1)))))[0] == 0
    assert cli(capsys, "export", "-")[0] == 0


# a refresh in flight


@pytest.mark.parametrize("outcome", ["success", "invalidated"])
def test_overwriting_a_login_while_its_refresh_is_in_flight_keeps_the_import(capsys, tmp_path: Path,
                                                                             outcome: str) -> None:
    """The login write's own guard: a refresh that started on the old token (holding its lease) finds
    the row replaced when it lands, and neither its rotated token nor its failure is written over the
    imported login. Either way the refresh then hands back the imported login, which is the
    account's now (a refusal of the old token says nothing about it)."""
    refresh._reset_for_tests()
    endpoint = FakeTokenEndpoint()
    endpoint.gate = threading.Event()
    old = login(0, expiresAt=1)
    write_pool([old])
    endpoint.replies[old["refreshToken"]] = (
        Reply(body=token_body(access_token("fixture-workspace-0", "user0@example.test"), refresh_token="rt-rotated"))
        if outcome == "success" else
        Reply(status=401, body={"error": {"message": "Your authentication token has been invalidated."}}))
    errors: list[BaseException] = []
    returned: list[dict] = []

    def refreshing() -> None:
        try:
            returned.append(refresh.ensure_fresh(dict(old), auth_base=endpoint.base))
        except refresh.RefreshError as error:
            errors.append(error)

    worker = threading.Thread(target=refreshing)
    worker.start()
    try:
        assert endpoint.arrived.wait(10)
        leases = list((Path(paths.multi_auth_dir()) / "refresh-leases").glob("*.lock"))
        assert len(leases) == 1, "the refresh holds the login's lease"
        incoming = {**login(0), "refreshToken": "imported-refresh-0", "accessToken": "imported-access-0"}
        file = write_file(tmp_path / "b.json", envelope(incoming))
        assert cli(capsys, "import", str(file), "--force")[0] == 0
    finally:
        endpoint.gate.set()
        worker.join(30)
        endpoint.close()
        refresh._reset_for_tests()
    row = store.read_pool()["accounts"][0]
    assert (row["refreshToken"], row["accessToken"], row["expiresAt"]) == ("imported-refresh-0", "imported-access-0", FAR)
    assert not {"authInvalidatedAt", "coolingDownUntil"} & set(row)
    assert errors == [] and [fresh["refreshToken"] for fresh in returned] == ["imported-refresh-0"]


# the round trip


def round_trip_pool() -> list[dict]:
    legacy = login(0, lastUsed=99, lastSwitchReason="manual", rateLimitResetTimes={"codex": FAR})
    del legacy["recordId"]
    # Bound to ws-b but on its default workspace (ws-a), which a sign-in would not pick: the import
    # must keep the exported selection, the identity's workspace.
    multi = login(1, "multi@example.test", accountIdSource="org", accountLabel="Team (team)",
                  coolingDownUntil=FAR, cooldownReason="rate-limit", currentWorkspaceIndex=0)
    multi["accountId"] = "fixture-ws-b"
    multi["workspaces"] = [{"id": "fixture-ws-a", "name": "Personal", "enabled": True, "isDefault": True},
                           {"id": "fixture-ws-b", "name": "Team", "enabled": True},
                           {"id": "fixture-ws-c", "name": "Old", "enabled": False, "disabledAt": 123}]
    disabled = login(2, enabled=False, authInvalidatedAt=5, authInvalidationErrorCode="token_invalidated")
    manual = login(3, accountIdSource="manual", codexCliMirror={"forAccountId": "fixture-workspace-3",
                                                                "accountId": "fixture-native-3"})
    return [legacy, multi, disabled, manual]


def test_round_trip_into_an_empty_home_and_one_that_holds_some_of_the_accounts(
        capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = round_trip_pool()
    write_pool(source, pinnedAccountIndex=1, affinityGeneration=2)
    identities = [model.identity(row) for row in source]
    AccountsMeta().set_field(identities[1], "alias", "team")
    AccountsMeta().set_field(identities[3], "alias", "manual")
    backup = tmp_path / "backup.json"
    assert cli(capsys, "export", str(backup))[0] == 0
    exported = store.read_pool()["accounts"]
    assert not any(set(transfer.RUNTIME_FIELDS) & set(item["row"]) for item in json.loads(backup.read_text())["accounts"])

    use_home(monkeypatch, tmp_path / "empty")
    code, _, err = cli(capsys, "import", str(backup))
    assert code == 0 and lines_of(err)[-1] == "Done: 4 imported, 0 overwritten, 0 skipped"
    rows = store.read_pool()["accounts"]
    assert [model.identity(row) for row in rows] == identities
    for imported, original in zip(rows, exported):
        login_part = {f: original[f] for f in transfer.LOGIN_FIELDS if f in original and f != "recordId"}
        assert {f: imported[f] for f in login_part} == login_part
        assert not {"lastSwitchReason", "rateLimitResetTimes", "coolingDownUntil", "cooldownReason",
                    "authInvalidatedAt", "authInvalidationErrorCode"} & set(imported), "runtime markers stay behind"
    assert rows[1]["currentWorkspaceIndex"] == 0 and rows[2]["enabled"] is False
    assert aliases() == {identities[1]: "team", identities[3]: "manual"}
    # A fresh home starts at the exported active account (the source pinned slot 2), never pinned.
    assert json.loads(backup.read_text())["activeAccountNumber"] == 2
    seeded = store.read_pool()
    assert (seeded.get("pinnedAccountIndex"), seeded["activeIndex"], seeded.get("affinityGeneration")) == (None, 1, None)
    assert set(seeded["activeIndexByFamily"].values()) == {1}

    # Another machine that signed in to two of the accounts itself: other record ids and tokens.
    use_home(monkeypatch, tmp_path / "partial")
    theirs = [{**source[1], "recordId": "partial-multi", "refreshToken": "fixture-sensitive-refresh-p1"},
              login(9)]
    write_pool(theirs, pinnedAccountIndex=0)
    before = store.read_pool()
    code, _, err = cli(capsys, "import", str(backup))
    assert code == 0 and lines_of(err) == ["Imported user0@example.test → slot 3",
                                           "Skipped multi@example.test (already exists, use --force)",
                                           "Imported user2@example.test → slot 4", "Imported user3@example.test → slot 5",
                                           "Done: 3 imported, 0 overwritten, 1 skipped"]
    assert cli(capsys, "import", str(backup), "--force")[0] == 0
    rows = store.read_pool()["accounts"]
    assert model.identity(rows[0]) == model.identity(theirs[0]) == json.dumps(["partial-multi", "fixture-ws-a"])
    assert rows[0]["refreshToken"] == "fixture-sensitive-refresh-1", "--force took the exported login"
    assert selection(store.read_pool()) == {**selection(before), "lastSwitchReason": [None] * 5}
    assert aliases()[model.identity(rows[0])] == "team"


# no secrets anywhere but the export file


def test_no_token_reaches_stderr_the_log_or_codex_swaps_files(capsys, monkeypatch: pytest.MonkeyPatch,
                                                               tmp_path: Path) -> None:
    rows = [login(0), dead(1), login(2)]
    write_pool(rows)
    seed_usage(rows[0], 20)
    backup = tmp_path / "backup.json"
    outputs = [cli(capsys, "--debug", "export", str(backup)), cli(capsys, "--debug", "export", "-", "--full")]
    assert TOKEN.search(backup.read_text()), "the export itself holds the logins"
    replaced = envelope({**rows[1], "refreshToken": "imported-refresh-1"}, {**rows[0], "refreshToken": "imported-refresh-0"},
                        login(4), aliases={3: "new"})
    outputs.append(cli(capsys, "--debug", "import", str(write_file(tmp_path / "b.json", replaced)), "--force"))
    broken = envelope(login(5))
    broken["accounts"][0]["email"] = "fixture-sensitive-refresh-5"
    outputs.append(cli(capsys, "--debug", "import", str(write_file(tmp_path / "c.json", broken))))
    listed = cli(capsys, "list", "--json")[1]
    outputs.append(cli(capsys, "--debug", "import-usage", str(write_file(tmp_path / "u.json", listed)), "--hold", "60"))
    for code, out, err in outputs:
        assert not TOKEN.search(err), err
    assert outputs[3][0] == 1 and all(code == 0 for code, _, _ in outputs[:3] + outputs[4:])
    assert not TOKEN.search(outputs[2][1]) and not TOKEN.search(outputs[4][1])
    for path in data_paths.data_root().rglob("*"):
        if path.is_file():
            assert not TOKEN.search(path.read_text(errors="replace")), path


# import-usage


def other_machine(rows: list[dict]) -> list[dict]:
    """The same accounts signed in separately on another machine: other record ids and tokens, the same
    server-side ids."""
    return [{**row, "recordId": f"other-{i}", "refreshToken": f"fixture-sensitive-refresh-other-{i}",
             "accessToken": jwt({CLAIM: {"chatgpt_user_id": f"user-other-{i}"}}), "addedAt": 500 + i}
            for i, row in enumerate(rows)]


def listing(capsys, rows: list[dict], readings: dict[int, tuple[float, float, float]], plan: str | None = "pro") -> str:
    """`coswap list --json` on a machine holding ``rows`` with ``readings`` (slot -> 5h %, 7d %, age)."""
    write_pool(rows)
    for slot, (five, weekly, age) in readings.items():
        seed_usage(rows[slot - 1], five, weekly, age=age, plan=plan)
    return cli(capsys, "list", "--json")[1]


def test_list_json_carries_the_server_side_ids_and_never_a_record_id(capsys) -> None:
    rows = [login(0), login(1, workspace="ws-b")]
    del rows[0]["workspaces"]
    write_pool(rows)
    accounts = json.loads(cli(capsys, "list", "--json")[1])["accounts"]
    assert [(a["accountId"], a["workspaceId"]) for a in accounts] == [("fixture-workspace-0", "fixture-workspace-0"),
                                                                       ("ws-b", "ws-b")]
    text = json.dumps(accounts)
    assert "fixture-0" not in text and "fixture-1" not in text and "fixture-sensitive" not in text


def test_import_usage_adopts_another_machines_readings_by_server_side_ids(capsys, monkeypatch: pytest.MonkeyPatch,
                                                                          tmp_path: Path) -> None:
    mine = [login(0, "a@example.test"), login(1, "same@example.test", workspace="ws-b"),
            login(2, "same@example.test", workspace="ws-c"), login(3, "d@example.test")]
    use_home(monkeypatch, tmp_path / "poller")
    # The poller has readings of the first three; its fourth (never read, offline) has none.
    document = listing(capsys, other_machine(mine), {1: (11, 21, 30), 2: (12, 22, 40), 3: (13, 23, 50)})
    use_home(monkeypatch, tmp_path / "laptop")
    write_pool(mine)
    seed_usage(mine[2], 50, 60, age=5)  # this machine's own reading of ws-c is newer
    code, out, err = cli(capsys, "import-usage", str(write_file(tmp_path / "u.json", document)))
    assert (code, out) == (0, "")
    assert lines_of(err) == ["Adopted usage for a@example.test → slot 1", "Adopted usage for same@example.test → slot 2",
                             "Kept slot 3's own reading for same@example.test: it is newer",
                             "Done: 2 adopted, 1 kept, 1 skipped"]
    entries = UsageStore().entries([model.identity(row) for row in mine])
    found = [entries[model.identity(row)] for row in mine]
    assert [e.last_good.five_hour.used_percent if e.last_good else None for e in found] == [11.0, 12.0, 50.0, None]
    assert 29 < found[0].age_s < 40 and found[0].plan_type == "pro"
    assert found[1].last_good.weekly.length_seconds == 7 * 86400 and found[1].last_good.weekly.reset_at_ms is not None


def test_import_usage_skips_rows_without_usage_or_not_saved_here(capsys, monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    mine = [login(0), login(1)]
    use_home(monkeypatch, tmp_path / "poller")
    document = json.loads(listing(capsys, other_machine(mine + [login(7)]), {1: (11, 21, 30), 3: (1, 2, 30)}))
    use_home(monkeypatch, tmp_path / "laptop")
    write_pool(mine)
    code, _, err = cli(capsys, "import-usage", str(write_file(tmp_path / "u.json", document)), "--hold", "300")
    # Slot 2 has no usage there; account 7 is not saved here.
    assert code == 0 and lines_of(err) == ["Adopted usage for user0@example.test → slot 1",
                                           "Done: 1 adopted, 0 kept, 2 skipped; fetching held for up to 300s"]


def test_import_usage_never_adopts_a_reading_of_another_workspace_of_the_same_login(capsys, tmp_path: Path) -> None:
    """The selected workspace is part of the match: a row with this account's email and account id, but
    read on another of its workspaces, is skipped; on the workspace this machine selected, it is adopted."""
    here = login(0, workspace="ws-a")
    here["workspaces"] = [{"id": "ws-a", "name": "A", "enabled": True}, {"id": "ws-b", "name": "B", "enabled": True}]
    here["currentWorkspaceIndex"] = 1
    write_pool([here])
    key = model.identity(store.read_pool()["accounts"][0])
    assert model.ref(store.read_pool()["accounts"][0]).workspace == "ws-b"
    other = usage_doc(email="user0@example.test", accountId="ws-a", workspaceId="ws-a")
    code, _, err = cli(capsys, "import-usage", str(write_file(tmp_path / "u.json", other)))
    assert code == 0 and lines_of(err) == ["Done: 0 adopted, 0 kept, 1 skipped"]
    assert UsageStore().entries([key])[key].last_good is None
    same = usage_doc(email="user0@example.test", accountId="ws-a", workspaceId="ws-b")
    code, _, err = cli(capsys, "import-usage", str(write_file(tmp_path / "v.json", same)))
    assert code == 0 and lines_of(err) == ["Adopted usage for user0@example.test → slot 1",
                                           "Done: 1 adopted, 0 kept, 0 skipped"]
    assert UsageStore().entries([key])[key].last_good.five_hour.used_percent == 10.0


def usage_doc(**row: Any) -> dict:
    base = {"email": "user0@example.test", "accountId": "fixture-workspace-0", "workspaceId": "fixture-workspace-0",
            "usageStatus": "ok", "usageAgeSeconds": 30, "usage": {"fiveHour": {"pct": 10, "resetsAt": "2099-01-01T00:00:00Z"}}}
    return {"schemaVersion": 1, "accounts": [{**base, **row}]}


@pytest.mark.parametrize(("data", "message"), [
    ("[]", "usage document must be a JSON object"),
    ("{", "usage document is not valid JSON: Expecting property name enclosed in double quotes: line 1 column 2 "
          "(char 1)"),
    ({"schemaVersion": 2, "accounts": []}, "unsupported usage document schemaVersion: 2 (expected 1, as printed by "
                                           "'coswap list --json')"),
    ({"schemaVersion": 1}, "usage document has no accounts list"),
    ({"schemaVersion": 1, "accounts": [5]}, "each account row must be a JSON object"),
    (usage_doc(email=""), "each account row needs an email, an accountId and a workspaceId"),
    (usage_doc(workspaceId=5), "each account row needs an email, an accountId and a workspaceId"),
    (usage_doc(usageAgeSeconds=-1), "usageAgeSeconds for user0@example.test must be a non-negative number"),
    (usage_doc(usageAgeSeconds=True), "usageAgeSeconds for user0@example.test must be a non-negative number"),
    (usage_doc(usage=None), "usage for user0@example.test: usage must be an object"),
    (usage_doc(usage={}), "usage for user0@example.test: usage carries no windows"),
    (usage_doc(usage={"fiveHour": {"pct": None}}), "usage for user0@example.test: usage carries no windows"),
    (usage_doc(usage={"fiveHour": 5}), "usage for user0@example.test: fiveHour must be an object"),
    (usage_doc(usage={"sevenDay": {"pct": -1}}),
     "usage for user0@example.test: sevenDay.pct must be a non-negative number or null"),
    (usage_doc(usage={"sevenDay": {"pct": 5, "resetsAt": 5}}),
     "usage for user0@example.test: sevenDay.resetsAt must be an ISO-8601 string"),
    (usage_doc(usage={"sevenDay": {"pct": 5, "resetsAt": "soon"}}),
     "usage for user0@example.test: sevenDay.resetsAt is not an ISO-8601 time: 'soon'"),
    ({"schemaVersion": 1, "accounts": usage_doc()["accounts"] * 2},
     "duplicate account in usage document: user0@example.test (workspace=fixture-workspace-0)"),
])
def test_import_usage_refuses_a_malformed_document_and_adopts_nothing(capsys, tmp_path: Path, data: Any,
                                                                      message: str) -> None:
    write_pool([login(0)])
    code, out, err = cli(capsys, "import-usage", str(write_file(tmp_path / "u.json", data)))
    assert (code, out, err) == (1, "", f"Error: {message}\n")
    assert not data_paths.usage_cache_path().exists()


def test_import_usage_reads_stdin_and_reports_a_missing_file(capsys, monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    write_pool([login(0)])
    assert cli(capsys, "import-usage", str(tmp_path / "none.json"))[2] == \
        f"Error: usage file not found: {tmp_path / 'none.json'}\n"
    stdin_bytes(monkeypatch, json.dumps(usage_doc()).encode())
    assert lines_of(cli(capsys, "import-usage", "-")[2]) == ["Adopted usage for user0@example.test → slot 1",
                                                            "Done: 1 adopted, 0 kept, 0 skipped"]


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def test_a_hold_keeps_every_collector_off_until_it_ends(capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rows = [login(0, claims=True)]
    write_pool(rows)
    account_key = model.identity(rows[0])
    reset = time.time() + 5000
    document = usage_doc(usage={"fiveHour": {"pct": 10, "resetsAt": json_time(reset)},
                                "sevenDay": {"pct": 30, "resetsAt": json_time(reset + 86400)}})
    code, _, err = cli(capsys, "import-usage", str(write_file(tmp_path / "u.json", document)), "--hold", "900")
    assert lines_of(err)[-1] == "Done: 1 adopted, 0 kept, 0 skipped; fetching held for up to 900s"
    clock = Clock()
    store_ = UsageStore(clock=clock)
    held = store_.entries([account_key])[account_key]
    assert held.held(clock.now) and abs(held.held_until - (clock.now + 900)) < 5

    fetches = Fetches()
    collect = lambda **kw: usage_store.collect_usage(store_, rows, threading.Event(), fetch=fetches, **kw)  # noqa: E731
    clock.now += 600  # long past the serve TTL and the reading's trust, still held
    collect()
    collect(force=True)  # the dashboard's `f`
    collect(only={account_key}, scheduled=True)  # the auto-switch engine's scheduled read
    collect(only={account_key}, scheduled=False)  # and its escalation
    assert fetches.asked == [] and not store_.reserve([account_key], respect_plans=False)
    entry_ = store_.entries([account_key])[account_key]
    assert usage_store.due_candidate([account_key], {account_key: entry_}, clock.now) is None
    assert entry_.decision_value() is not None, "a held reading stays trusted for switch decisions"

    clock.now += 400  # the hold has ended
    entry_ = store_.entries([account_key])[account_key]
    assert usage_store.due_candidate([account_key], {account_key: entry_}, clock.now) == account_key
    collect()
    assert fetches.asked == ["user0@example.test"]


def json_time(epoch: float) -> str:
    from codex_swap.json_output import timestamp
    return timestamp(epoch)


def test_a_hold_never_runs_past_the_readings_reset_or_trust_and_0_lifts_it(capsys, tmp_path: Path) -> None:
    rows = [login(0)]
    write_pool(rows)
    account_key = model.identity(rows[0])

    def held_until() -> float | None:
        return UsageStore().entries([account_key])[account_key].held_until

    old = write_file(tmp_path / "old.json", usage_doc(usageAgeSeconds=3500, usage={"fiveHour": {"pct": 10}}))
    cli(capsys, "import-usage", str(old), "--hold", "900")
    assert 95 < held_until() - time.time() <= 100, "never past an hour after the reading was taken"
    reset = time.time() + 120
    new = write_file(tmp_path / "new.json", usage_doc(usageAgeSeconds=10, usage={
        "fiveHour": {"pct": 10, "resetsAt": json_time(reset)}}))
    cli(capsys, "import-usage", str(new), "--hold", "900")
    assert abs(held_until() - int(reset)) < 2, "never past the reading's earliest window reset"
    code, _, err = cli(capsys, "import-usage", str(old), "--hold", "0")
    assert lines_of(err) == ["Kept slot 1's own reading for user0@example.test: it is newer",
                             "Done: 0 adopted, 1 kept, 0 skipped; holds lifted"]
    assert held_until() is None
    cli(capsys, "import-usage", str(new), "--hold", "900")
    cli(capsys, "import-usage", str(old))
    assert held_until() is not None, "without --hold an earlier hold stays"


def test_export_carries_a_rotated_login_the_router_could_only_journal(capsys) -> None:
    """The pool is read as every reader reads it: a credential a router rotated but could not save
    (the pending-auth journal) is the one exported, not the spent token."""
    rows = [login(0)]
    write_pool(rows)
    pending = Path(store.pending_auth_path(paths.pool_path()))
    pending.write_text(json.dumps({"version": 1, "entries": [{
        "prior": fingerprint(rows[0]["refreshToken"]), "refreshToken": "fixture-sensitive-refresh-rotated",
        "accessToken": "fixture-sensitive-access-rotated", "expiresAt": FAR, "at": 1}]}))
    row = json.loads(cli(capsys, "export", "-")[1])["accounts"][0]["row"]
    assert (row["refreshToken"], row["accessToken"]) == ("fixture-sensitive-refresh-rotated",
                                                         "fixture-sensitive-access-rotated")


def test_adopt_keeps_this_machines_fetch_state_and_the_stored_plan() -> None:
    rows = [login(0)]
    account_key = model.identity(rows[0])
    seed_usage(rows[0], 50, 60, age=900, plan="plus", error="timeout", backoff=120)
    before = json.loads(data_paths.usage_cache_path().read_text())["accounts"][account_key]
    reading = transfer.usage_from_json({"fiveHour": {"pct": 5}})
    assert UsageStore().adopt({account_key: (reading, 10.0)}) == {account_key}
    after = json.loads(data_paths.usage_cache_path().read_text())["accounts"][account_key]
    assert after["lastGood"] == {"fiveHour": {"usedPercent": 5.0, "lengthSeconds": 18000.0}, "planType": "plus"}
    assert {k: after[k] for k in ("consecutiveFailures", "lastError", "backoffUntil", "nextPollAt", "pollIntervalS",
                                  "lastAttemptAt")} == {k: before[k] for k in ("consecutiveFailures", "lastError",
                                                                               "backoffUntil", "nextPollAt",
                                                                               "pollIntervalS", "lastAttemptAt")}
    assert "heldUntil" not in after
    older = transfer.usage_from_json({"fiveHour": {"pct": 99}}, {"planType": "pro"})
    assert UsageStore().adopt({account_key: (older, 5000.0)}) == set(), "a newer stored reading is never downgraded"
    assert json.loads(data_paths.usage_cache_path().read_text())["accounts"][account_key]["lastGood"] == after["lastGood"]


def test_a_held_account_with_an_expired_token_reads_its_held_reading(capsys, tmp_path: Path) -> None:
    """Claude Swap's collector skips the expired-token state for a held account: it waits on the
    other machine's readings, not on its own refresh. Once the hold is lifted, the expiry shows."""
    rows = [login(0, claims=True, expiresAt=1)]
    write_pool(rows)
    assert json.loads(cli(capsys, "list", "--json")[1])["accounts"][0]["usageStatus"] == "token_expired"
    file = write_file(tmp_path / "u.json", usage_doc())
    cli(capsys, "import-usage", str(file), "--hold", "600")
    account = json.loads(cli(capsys, "list", "--json")[1])["accounts"][0]
    assert (account["usageStatus"], account["usage"]["fiveHour"]["pct"]) == ("ok", 10.0)
    cli(capsys, "import-usage", str(file), "--hold", "0")
    assert json.loads(cli(capsys, "list", "--json")[1])["accounts"][0]["usageStatus"] == "token_expired"


def test_the_file_is_checked_in_order_before_anything_else(capsys, tmp_path: Path) -> None:
    """Claude Swap's first pass: a duplicate is refused where it appears, before a later entry is read."""
    data = envelope(login(0), login(0), login(1))
    data["accounts"][2]["row"]["workspaces"] = "broken"
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", data)))[2] == \
        "Error: duplicate account in export: user0@example.test (workspace=Personal)\n"


def test_a_forced_overwrite_never_leaves_the_pin_on_a_disabled_account(capsys, tmp_path: Path) -> None:
    """The file's `enabled: false` applies to a new account only: written over the pinned account it
    would leave the pin, which has no fallback, on an account the router cannot use."""
    write_pool([login(0), login(1)], pinnedAccountIndex=1)
    incoming = [{**login(1), "refreshToken": "imported-refresh-1", "enabled": False}, login(2, enabled=False)]
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(*incoming))), "--force")[0] == 0
    pool = store.read_pool()
    assert pool["pinnedAccountIndex"] == 1
    assert [row.get("enabled") for row in pool["accounts"]] == [True, True, False]
    assert model.health(pool["accounts"][1], time.time() * 1000) == "Ready"


def test_an_imported_row_never_takes_an_identity_already_saved_on_another_account(capsys, tmp_path: Path) -> None:
    """A row the matcher does not match (here a backup from before an email change) but whose record id
    and workspace an existing account has: two rows with one identity could not be told apart by any
    edit, so the import is refused."""
    write_pool([login(0, "old@example.test")])
    before = pool_bytes()
    code, _, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(
        {**login(0, "new@example.test"), "refreshToken": "imported-refresh-0"}))))
    assert code == 1 and err == ("Error: the import would give two saved accounts the same identity (a record id "
                                 "already saved here, on another account); nothing was imported\n")
    assert pool_bytes() == before
    # A pool that already holds such a pair is not the import's to refuse.
    write_pool([login(0, "old@example.test"), login(0, "new@example.test", refreshToken="fixture-sensitive-refresh-x")])
    assert cli(capsys, "import", str(write_file(tmp_path / "c.json", envelope(login(2)))))[0] == 0


def test_a_full_export_imports_its_login_only(capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`--full` carries the routing state too, but an import writes only the login: a new account starts
    without it, and an overwritten one keeps this machine's."""
    source = [login(0, authInvalidatedAt=5, authInvalidationErrorCode="token_invalidated", coolingDownUntil=FAR,
                    cooldownReason="network-error", lastSwitchReason="manual", rateLimitResetTimes={"codex": FAR},
                    lastUsed=77)]
    write_pool(source)
    backup = tmp_path / "full.json"
    assert cli(capsys, "export", str(backup), "--full")[0] == 0
    assert set(transfer.RUNTIME_FIELDS) <= set(json.loads(backup.read_text())["accounts"][0]["row"])

    use_home(monkeypatch, tmp_path / "new")
    assert cli(capsys, "import", str(backup))[0] == 0
    row = store.read_pool()["accounts"][0]
    assert not {"authInvalidatedAt", "authInvalidationErrorCode", "coolingDownUntil", "cooldownReason",
                "lastSwitchReason", "rateLimitResetTimes"} & set(row) and row["lastUsed"] != 77
    assert model.identity(row) == model.identity(source[0])

    use_home(monkeypatch, tmp_path / "existing")
    write_pool([login(0, refreshToken="fixture-sensitive-refresh-local", lastSwitchReason="rotation",
                      rateLimitResetTimes={"gpt-5.1": 123})])
    assert cli(capsys, "import", str(backup), "--force")[0] == 0
    row = store.read_pool()["accounts"][0]
    assert (row["refreshToken"], row["lastSwitchReason"], row["rateLimitResetTimes"]) == (
        "fixture-sensitive-refresh-0", "rotation", {"gpt-5.1": 123})
    assert not {"authInvalidatedAt", "coolingDownUntil"} & set(row)


def test_an_overwrite_takes_the_files_workspace_binding_mirror_included(capsys, tmp_path: Path) -> None:
    """The file's login replaces the local one, so a local Codex CLI mirror the file does not carry is
    cleared, as a sign-in that found the workspace authorized clears it."""
    mirror = {"forAccountId": "fixture-workspace-0", "accountId": "fixture-native-0"}
    write_pool([login(0, codexCliMirror=mirror), login(1, codexCliMirror=mirror | {"forAccountId": "fixture-workspace-1"})])
    incoming = [{**login(0), "refreshToken": "imported-refresh-0"},
                {**login(1), "refreshToken": "imported-refresh-1", "codexCliMirror": {
                    "forAccountId": "fixture-workspace-1", "accountId": "fixture-native-other"}}]
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", envelope(*incoming))), "--force")[0] == 0
    rows = store.read_pool()["accounts"]
    assert "codexCliMirror" not in rows[0]
    assert rows[1]["codexCliMirror"] == {"forAccountId": "fixture-workspace-1", "accountId": "fixture-native-other"}


def test_any_email_the_login_write_keeps_travels(capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Claude Swap's narrower email pattern would refuse an address with an apostrophe; Codex keeps any
    address the login write keeps."""
    write_pool([login(0, "o'brien@example.test")])
    backup = tmp_path / "b.json"
    assert cli(capsys, "export", str(backup))[0] == 0
    use_home(monkeypatch, tmp_path / "other")
    assert lines_of(cli(capsys, "import", str(backup))[2])[0] == "Imported o'brien@example.test → slot 1"


# A fresh home's starting account (Claude Swap's activeAccountNumber seeding)


def test_a_fresh_home_starts_at_the_exported_active_account_and_is_never_pinned(capsys, tmp_path: Path) -> None:
    """The cursors point at the row the file's active entry was written to (its resolved slot, not its
    exported number); no pin, no generation, and no line of output beyond the import's own."""
    data = envelope(login(0), login(1), login(2), activeAccountNumber=1)
    for item, number in zip(data["accounts"], (3, 1, 2)):
        item["number"] = number
    code, _, err = cli(capsys, "import", str(write_file(tmp_path / "b.json", data)))
    assert code == 0 and lines_of(err) == ["Imported user0@example.test → slot 1", "Imported user1@example.test → slot 2",
                                           "Imported user2@example.test → slot 3",
                                           "Done: 3 imported, 0 overwritten, 0 skipped"]
    pool = saved()
    assert pool["activeIndex"] == 1 and pool["activeIndexByFamily"] == {family: 1 for family in schema_families()}
    assert "pinnedAccountIndex" not in pool and "affinityGeneration" not in pool
    assert model.selected_index(store.read_pool()) == 1


def schema_families() -> tuple[str, ...]:
    from codex_swap.pool.schema import MODEL_FAMILIES
    return MODEL_FAMILIES


@pytest.mark.parametrize("active", [True, None, 7, "1", 1.0], ids=["bool", "missing", "not-in-file", "string", "float"])
def test_an_unusable_active_account_number_leaves_the_login_writes_start(capsys, tmp_path: Path, active: Any) -> None:
    """Numbered so that a boolean (True == 1) or a float (1.0 == 1) taken as a number would seed the
    second row, not the login write's own start."""
    data = envelope(login(0), login(1), activeAccountNumber=active)
    data["accounts"][0]["number"], data["accounts"][1]["number"] = 2, 1
    if active is None:
        del data["activeAccountNumber"]
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", data)))[0] == 0
    pool = saved()
    assert pool["activeIndex"] == 0 and set(pool["activeIndexByFamily"].values()) == {0}
    assert "pinnedAccountIndex" not in pool


def test_a_home_with_accounts_keeps_its_selection_whatever_the_file_names(capsys, tmp_path: Path) -> None:
    write_pool([login(5), login(6)], activeIndexByFamily={"codex": 1})
    before = store.read_pool()
    data = envelope(login(0), login(1), activeAccountNumber=2)
    assert cli(capsys, "import", str(write_file(tmp_path / "b.json", data)))[0] == 0
    after = store.read_pool()
    assert len(after["accounts"]) == 4
    assert selection(after) == {**selection(before), "lastSwitchReason": [None] * 4}
