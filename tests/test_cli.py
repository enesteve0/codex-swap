"""The command line against the real pool layer in a temporary home: Claude Swap's verb table,
messages, prompts and JSON shapes (cli.py, switcher.py), and the error contract (exit 0/1/130, the
JSON envelope)."""
from __future__ import annotations

import base64
import builtins
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import oracle
from codex_swap import cli as cli_module
from codex_swap import data_paths, launcher, sessions, settings, usage_store
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.backend import BackendError, LoginRequest
from codex_swap.cli import GENERIC_ERROR, main
from codex_swap.local import LocalBackend
from codex_swap.model import Quota, Window, key, ref
from codex_swap.pool import paths
from codex_swap.usage import FetchOutcome

FAR = 4102444800000
CLAIM = "https://api.openai.com/auth"


def jwt(payload: dict) -> str:
    return "eyJhbGciOiJub25lIn0." + base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode() + ".sig"


def entry(i: int, email: str = "test@example.test", name: str = "Personal", *, claims: bool = False, **extra: Any) -> dict:
    """A pool row. Without ``claims`` its token names no user, so no usage request is ever made for it."""
    workspace = f"fixture-workspace-{i}"
    token = jwt({CLAIM: {"chatgpt_user_id": f"user-{i}"}}) if claims else f"fixture-sensitive-access-{i}"
    return {"accountId": workspace, "recordId": f"fixture-{i}", "email": email, "accessToken": token,
            "refreshToken": f"fixture-sensitive-refresh-{i}", "expiresAt": FAR, "addedAt": 1 + i, "lastUsed": 0,
            "enabled": True, "workspaces": [{"id": workspace, "name": name, "enabled": True}], **extra}


def write_pool(accounts: list[dict] | None = None, **extra: Any) -> Path:
    accounts = accounts if accounts is not None else [entry(0), entry(1, name="Business")]
    path = Path(paths.pool_path())
    path.write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0, **extra}))
    return path


def saved() -> dict:
    return json.loads(Path(paths.pool_path()).read_text())


def seed_usage(account: dict, five: float | None = None, weekly: float | None = None, *, plan: str | None = None,
               age: float = 30, error: str | None = None, backoff: float | None = None,
               five_reset: float = 7800, weekly_reset: float = 3 * 86400, next_poll: float = 300) -> None:
    """A stored reading for one account, not due for another request."""
    path = data_paths.usage_cache_path()
    data = json.loads(path.read_text()) if path.exists() else {"schemaVersion": 1, "accounts": {}}
    now = time.time()
    good: dict[str, Any] = {}
    if five is not None:
        good["fiveHour"] = {"usedPercent": five, "resetAtMs": (now + five_reset) * 1000, "lengthSeconds": 18000}
    if weekly is not None:
        good["weekly"] = {"usedPercent": weekly, "resetAtMs": (now + weekly_reset) * 1000, "lengthSeconds": 604800}
    if plan:
        good["planType"] = plan
    row: dict[str, Any] = {"lastAttemptAt": now, "nextPollAt": now + next_poll, "pollIntervalS": 600}
    if good:
        row.update(lastGood=good, fetchedAt=now - age)
    if error:
        row.update(consecutiveFailures=1, lastError=error, backoffUntil=now + backoff if backoff else None)
    data["accounts"][key(ref(account))] = row
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class Fetches:
    """Stands in for the usage endpoint behind the store: records which accounts were asked and answers
    each with a reading, or (``offline``) with a network failure."""

    def __init__(self, used: float = 50.0, offline: bool = False) -> None:
        self.asked: list[str] = []
        self.used = used
        self.offline = offline

    def __call__(self, accounts: list[dict], cancel: object, *, stagger: float = 0.0) -> dict[str, FetchOutcome]:
        self.asked += [account["email"] for account in accounts]
        if self.offline:
            return {key(ref(account)): FetchOutcome(error="network") for account in accounts}
        reset = (time.time() + 3600) * 1000
        return {key(ref(account)): FetchOutcome(quota=Quota(observed_at=time.time() * 1000,
                                                            five_hour=Window(self.used, reset, 18000),
                                                            weekly=Window(10.0, reset * 2, 604800), plan_type="plus"))
                for account in accounts}


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> Fetches:
    """No test here reaches a usage endpoint: an account that is due reads as a network failure."""
    fetches = Fetches(offline=True)
    monkeypatch.setattr(usage_store, "fetch_outcomes", fetches)
    return fetches


def cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), LocalBackend())
    out, err = capsys.readouterr()
    return code, out, err


class Tty:
    def isatty(self) -> bool:
        return True


class Terminal:
    """A person at the terminal: stdin is a tty and `input` answers from a script."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.answers: list[object] = []
        self.prompts: list[str] = []
        monkeypatch.setattr(sys, "stdin", Tty())
        monkeypatch.setattr(builtins, "input", self.ask)

    def ask(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        assert self.answers, f"unexpected prompt: {prompt}"
        answer = self.answers.pop(0)
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer
        return str(answer)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Terminal:
    return Terminal(monkeypatch)


def lines(text: str) -> list[str]:
    return text.splitlines()


def has_line(text: str, pattern: str) -> bool:
    """Whole-line match, so a word elsewhere on screen cannot satisfy it."""
    return any(re.fullmatch(pattern, line) for line in lines(text))


# The error contract (exit statuses, envelope, debug)


def test_empty_home_and_command_errors(capsys) -> None:
    code, out, _ = cli(capsys, "list", "--json")
    assert code == 0 and json.loads(out) == {"schemaVersion": 1, "mode": "automatic", "selected": None,
                                             "lastRouted": None, "reason": "", "activeAccountNumber": None,
                                             "accounts": []}
    assert list(json.loads(out))[0] == "schemaVersion"
    assert json.loads(cli(capsys, "status", "--json")[1]) == {
        "schemaVersion": 1, "mode": "automatic", "selected": None, "lastRouted": None, "reason": "", "accounts": [],
        "active": None}
    assert cli(capsys, "list")[1] == ("No accounts are managed yet.\n"
                                      "Run coswap add to sign in with a ChatGPT account.\n")
    assert cli(capsys, "status")[1] == "Status: No saved accounts\nRun coswap add to sign in with a ChatGPT account.\n"
    assert cli(capsys, "switch", "1")[2] == "Error: No accounts are managed yet\n"
    assert cli(capsys, "switch")[2] == "Error: No accounts are managed yet\n"
    assert cli(capsys, "run")[2] == "Error: Managed Codex requires an interactive terminal.\n"
    assert cli(capsys, "add")[2] == "Error: Sign-in requires an interactive terminal.\n"
    assert cli(capsys, "help")[0] == 0


@pytest.mark.parametrize(("argv", "message"), [
    (["bogus"], "unrecognized arguments: bogus"),
    ([], "no command given — try 'coswap help'"),
    (["list", "extra"], "unrecognized arguments: extra"),
    (["list", "--strategy", "best"], "--strategy can only be used with bare 'switch'"),
    (["switch", "2", "--strategy", "best"], "--strategy can only be used with bare 'switch'"),
    (["status", "--slot", "2"], "--slot can only be used with 'add'"),
    (["list", "--alias", "x"], "--alias can only be used with 'add'"),
    (["switch", "--force"], "--force can only be used with 'import' or 'switch <num|email>'"),
    (["enable", "1", "--json"], "--json can only be used with 'list', 'status', or 'switch'"),
    (["list", "--yes"], "--yes can only be used with 'add', 'remove' or 'purge'"),
    (["remove", " "], "'remove' requires a non-empty NUM|EMAIL"),
    (["theme", "purple"], "theme takes one of: dark, light, auto (system is auto)"),
    (["run", "2", "resume"], "unrecognized arguments: resume (Codex's arguments go after --)"),
    (["run", "resume", "--all"], "unrecognized arguments: --all (Codex's arguments go after --)"),
    (["map", "1", "/work", "extra"], "unrecognized arguments: extra"),
    (["unmap", "/work", "extra"], "unrecognized arguments: extra"),
    (["auto", "off"], "auto takes status, on, or options such as --once (see coswap auto --help)"),
    (["auto", "status", "now"], "auto status takes no arguments"),
    (["auto", "--interval", "soon"], "argument --interval: invalid float value: 'soon'"),
    (["alias", "1"], "NAME is required (or pass --unset to remove the alias)"),
    (["alias", "1", "dev", "--unset"], "--unset does not take a NAME argument"),
    (["alias", "--unset"], "NUM|EMAIL is required with --unset"),
    (["threshold", "1"], "PCT is required (or pass --unset to remove the override)"),
    (["threshold", "1", "80", "--unset"], "--unset does not take a PCT argument"),
    (["threshold", "--unset"], "NUM|EMAIL is required with --unset"),
    (["priority", "1"], "TIER is required (or pass --unset)"),
    (["priority", "1", "2", "--unset"], "--unset does not take a TIER argument"),
    (["priority", "--unset"], "NUM|EMAIL|ALIAS is required with --unset"),
    (["swap", "1"], "the following arguments are required: NUM|EMAIL|ALIAS"),
    (["config", "set", "ui.theme"], "the following arguments are required: VALUE"),
])
def test_usage_errors_exit_1_with_the_usage_line_and_the_message(capsys, argv: list[str], message: str) -> None:
    text = Path(paths.pool_path())
    code, out, err = cli(capsys, *argv)
    assert (code, out) == (1, "")
    assert err.splitlines()[0].startswith("usage: coswap"), err
    assert err.splitlines()[-1] == f"{err.splitlines()[-1].split(': error: ')[0]}: error: {message}"
    assert not text.exists()


def test_help_and_version_exit_0(capsys) -> None:
    code, out, _ = cli(capsys, "--help")
    assert code == 0 and has_line(out, r"  coswap switch <num\|email>\s+switch to a specific account")
    assert has_line(out, r"Aliases: ls=list  rm=remove  update=upgrade")
    for verb in ("alias", "threshold", "priority", "swap", "move", "config"):
        code, out, _ = cli(capsys, verb, "--help")
        assert code == 0 and out.startswith(f"usage: coswap {verb}"), verb
    assert cli(capsys, "--version")[1].startswith("codex-swap ")


def test_unreadable_pool_is_reported_without_details(capsys) -> None:
    Path(paths.pool_path()).write_text("{broken")
    code, out, err = cli(capsys, "list")
    assert code == 1 and out == "" and err == "Error: Saved account storage could not be validated.\n"


@pytest.mark.parametrize("command", ["list", "status", "switch"])
def test_handled_errors_in_json_mode_print_the_envelope_to_stdout(capsys, command: str) -> None:
    Path(paths.pool_path()).write_text("{broken")
    code, out, err = cli(capsys, command, "--json")
    assert (code, err) == (1, "")
    assert json.loads(out) == {"schemaVersion": 1, "error": {"type": "BackendError",
                                                             "message": "Saved account storage could not be validated."}}
    code, out, err = cli(capsys, command, "--json", "extra")
    assert (code, err) == (1, "")
    assert json.loads(out)["error"] == {"type": "UsageError", "message": "unrecognized arguments: extra"}


def test_config_errors_in_json_mode_print_the_envelope(capsys) -> None:
    code, out, err = cli(capsys, "config", "get", "ui.nope", "--json")
    assert (code, err) == (1, "")
    assert json.loads(out)["error"]["type"] == "ConfigError"
    assert json.loads(out)["error"]["message"].startswith("unknown setting 'ui.nope'")
    code, out, err = cli(capsys, "config", "--json", "set", "ui.theme", "dark")
    assert (code, err) == (1, "")
    assert json.loads(out)["error"] == {"type": "UsageError", "message": "--json can only be used with list or get"}
    assert not data_paths.settings_path().exists()


class Failing(LocalBackend):
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def snapshot(self):  # type: ignore[override]
        raise self.error


def test_unexpected_errors_never_show_their_details(capsys) -> None:
    secret = OSError("/private/path/openai-codex-accounts.json: fixture-sensitive-access-0")
    code, out, err = main(["list", "--json"], Failing(secret)), *capsys.readouterr()
    assert (code, err) == (1, "")
    assert json.loads(out) == {"schemaVersion": 1, "error": {"type": "Error", "message": GENERIC_ERROR}}
    code, out, err = main(["list"], Failing(secret)), *capsys.readouterr()
    assert (code, out, err) == (1, "", f"Error: {GENERIC_ERROR}\n")
    log = data_paths.log_path().read_text()
    assert "Unexpected error: OSError" in log and "fixture-sensitive" not in log and "/private/path" not in log


@pytest.mark.parametrize("argv", [["list"], ["list", "--json"], ["switch", "1"], ["switch", "--json"]])
def test_ctrl_c_exits_130_and_keeps_json_stdout_clean(capsys, argv: list[str]) -> None:
    code, out, err = main(argv, Failing(KeyboardInterrupt())), *capsys.readouterr()
    assert code == 130
    if "--json" in argv:
        assert (out, err) == ("", "\nOperation cancelled\n")
    else:
        assert (out, err) == ("\nOperation cancelled\n", "")


def test_debug_is_global_and_logs_to_stderr_and_the_file(capsys) -> None:
    for argv in (["--debug", "status"], ["status", "--debug"]):
        code, out, err = cli(capsys, *argv)
        assert code == 0 and out.startswith("Status: No saved accounts")
        assert err == "DEBUG: command: status\n"
    assert data_paths.log_path().read_text().count("DEBUG - command: status") == 2
    if os.name != "nt":
        assert data_paths.log_path().stat().st_mode & 0o777 == 0o600
    code, out, err = cli(capsys, "list", "--json", "--debug")
    assert code == 0 and json.loads(out)["schemaVersion"] == 1 and "DEBUG" in err


def test_without_debug_nothing_is_logged_or_created(capsys) -> None:
    write_pool()
    for argv in (["status"], ["list"], ["list", "--json"], ["alias"], ["threshold"], ["priority"], ["config"]):
        assert cli(capsys, *argv)[0] == 0, argv
    assert capsys.readouterr().err == ""
    assert not data_paths.data_root().exists(), "reads leave no file behind"


def test_debug_after_the_separator_belongs_to_codex(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(launcher, "launch", lambda args, account=None: seen.append(args) or 0)
    assert cli(capsys, "run", "--debug", "--", "resume", "--debug")[0] == 0
    assert seen == [["resume", "--debug"]]
    assert cli_module.split_debug(["--debug", "run", "--", "--debug"]) == (["run", "--", "--debug"], True)
    assert cli_module.split_debug(["list"]) == (["list"], False)


@pytest.mark.parametrize("argv", [["list"], ["switch", "1"], ["alias", "1", "dev"], ["config", "set", "ui.theme", "dark"],
                                  ["purge", "--yes"], ["swap", "1", "2"]])
def test_the_root_guard_refuses_outside_a_container(capsys, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    write_pool()
    before = Path(paths.pool_path()).read_text()
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cli_module.sys, "platform", "linux")
    monkeypatch.setattr(cli_module, "running_in_container", lambda: False)
    code, out, err = cli(capsys, *argv)
    assert (code, out, err) == (1, "", "Error: Do not run this script as root (unless running in a container)\n")
    assert Path(paths.pool_path()).read_text() == before and not data_paths.data_root().exists()
    monkeypatch.setattr(cli_module, "running_in_container", lambda: True)
    assert cli(capsys, "list")[0] == 0
    assert cli(capsys, "--help")[0] == 0


def test_a_container_is_recognised_by_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("container", "podman")
    assert cli_module.running_in_container()


# list and status


def test_list_shows_aliases_tags_markers_plans_pace_and_states(capsys) -> None:
    accounts = [entry(0, "same@example.test", "Personal", claims=True), entry(1, "same@example.test", "Business", claims=True),
                entry(2, "solo@example.test", "Solo", claims=True), entry(3, "off@example.test", "Off", enabled=False),
                entry(4, "fail@example.test", "Failing", claims=True), entry(5, "nouser@example.test", "Nouser")]
    write_pool(accounts, activeIndexByFamily={"codex": 1})
    seed_usage(accounts[0], 42, 63, plan="plus")
    seed_usage(accounts[1], 12, 90, plan="team", age=600, weekly_reset=5 * 86400)  # 2 days in, 90% used: ahead
    seed_usage(accounts[2], weekly=20, plan="mystery")
    seed_usage(accounts[4], error="http-429", backoff=600)
    seed_usage(accounts[5], 70, 30, age=900)
    AccountsMeta().set_field(key(ref(accounts[1])), "alias", "work")
    out = cli(capsys, "list")[1]
    shown = lines(out)
    assert shown[0] == "Accounts:"
    assert has_line(out, r"  1: same@example.test \[Personal\] · Plus")
    assert has_line(out, r"  2: work \(same@example.test\) \[Business\] \(active\) · Team")
    assert has_line(out, r"  3: solo@example.test · mystery")
    assert has_line(out, r"  4: off@example.test \(disabled\)")
    assert has_line(out, r"     ├ 5h:  42%   resets .{5,12}\s+in 2h 9m")
    assert has_line(out, r"     └ 7d:  90%   resets .{5,12}\s+in 4d 23h  \(ahead\) · 10m ago")
    assert has_line(out, r"     └ 7d:  20%   resets .{5,12}\s+in 2d 23h")
    assert has_line(out, r"     disabled — not read until it is enabled")
    assert has_line(out, r"     usage unavailable \(http-429\)")
    assert has_line(out, r"     the saved token names no user — sign in again: coswap add 6")
    assert has_line(out, r"     └ last seen 70% used · 15m ago")
    assert "(ahead)" not in out.split("  2: ")[0], "the 1st account is on pace"
    assert "Running instances" not in out and "fixture-sensitive" not in out


def test_the_workspace_tag_follows_ui_org_tag(capsys) -> None:
    write_pool([entry(0), entry(1, name="Business"), entry(2, "solo@example.test", "Solo")])
    assert has_line(cli(capsys, "list")[1], r"  3: solo@example.test")
    settings.set_setting("ui.orgTag", "on")
    assert has_line(cli(capsys, "list")[1], r"  3: solo@example.test \[Solo\]")
    settings.set_setting("ui.orgTag", "off")
    assert has_line(cli(capsys, "list")[1], r"  1: test@example.test \(active\)")


def test_list_and_status_draw_a_workspace_label_with_its_id_as_one_tag_and_json_keeps_the_label(capsys) -> None:
    """A label that already ends in its id (auth.claims) is tagged "[Token account · id:9d9b5f]", not
    "[Token account [id:9d9b5f]]". Display only: the pool keeps the label and --json prints it as is."""
    write_pool([entry(0, name="Token account [id:9d9b5f]"), entry(1, name="Research (role:owner) [id:aa11bb]")],
               pinnedAccountIndex=1)
    before = Path(paths.pool_path()).read_bytes()
    out = cli(capsys, "list")[1]
    assert has_line(out, r"  1: test@example\.test \[Token account · id:9d9b5f\]")
    assert has_line(out, r"  2: test@example\.test \[Research \(role:owner\) · id:aa11bb\] \(active\)")
    assert lines(cli(capsys, "status")[1])[0] == "Status: Account-2 (test@example.test [Research (role:owner) · id:aa11bb])"
    listed = json.loads(cli(capsys, "list", "--json")[1])
    assert [row["workspace"] for row in listed["accounts"]] == ["Token account [id:9d9b5f]",
                                                                "Research (role:owner) [id:aa11bb]"]
    status = json.loads(cli(capsys, "status", "--json")[1])
    assert status["active"]["workspace"] == status["selected"]["workspace"] == "Research (role:owner) [id:aa11bb]"
    assert "·" not in json.dumps(listed, ensure_ascii=False) + json.dumps(status, ensure_ascii=False)
    assert Path(paths.pool_path()).read_bytes() == before


def test_list_warns_about_duplicate_logins_and_lockstep_usage(capsys) -> None:
    a, b, c = (entry(0, "a@example.test", claims=True), entry(1, "b@example.test", claims=True),
               entry(2, "c@example.test", claims=True))
    b["refreshToken"] = a["refreshToken"]
    write_pool([a, b, c])
    seed_usage(b, 40, 50)
    seed_usage(c, 40, 50)
    out = cli(capsys, "list")[1]
    assert has_line(out, r"Account-1 and Account-2 hold the same credential \(b@example.test\) — one entry's login was "
                         r"overwritten\. Sign in with the missing account and re-add it: coswap add --slot N")
    assert has_line(out, r"Account-2 and Account-3 report identical usage and matching reset times — they may be the "
                         r"same account\. If it persists, sign in with the missing account and re-add it: coswap add --slot N")
    payload = json.loads(cli(capsys, "list", "--json")[1])
    assert len(payload["duplicateAccountWarnings"]) == 1 and len(payload["lockstepUsageWarnings"]) == 1
    assert "fixture-sensitive" not in out + json.dumps(payload)


def test_two_idle_accounts_are_not_called_the_same_account(capsys) -> None:
    """An unused window may report a rolling reset, so 0% in both windows on two accounts read in one
    pass proves nothing."""
    accounts = [entry(0, "a@example.test", claims=True), entry(1, "b@example.test", claims=True)]
    write_pool(accounts)
    seed_usage(accounts[0], 0, 0)
    seed_usage(accounts[1], 0, 0)
    assert "identical usage" not in cli(capsys, "list")[1]
    assert "lockstepUsageWarnings" not in json.loads(cli(capsys, "list", "--json")[1])


def test_list_names_the_running_coswap_run_sessions(capsys, temp_home: Path) -> None:
    write_pool()
    sessions.register(str(temp_home / "project"))
    sessions.register(str(temp_home / "project"), pid=os.getppid())
    out = cli(capsys, "list")[1]
    assert lines(out)[-2:] == ["Running instances:", f"  ● coswap run   ~{os.sep}project  (2 sessions)"]


def test_list_json_keeps_the_old_fields_and_adds_claude_swaps(capsys) -> None:
    accounts = [entry(0, claims=True), entry(1, name="Business", claims=True, enabled=False), entry(2, "x@example.test")]
    write_pool(accounts, pinnedAccountIndex=0)
    seed_usage(accounts[0], 42, 63, plan="pro")
    seed_usage(accounts[1], 10, 20, age=1200, error="timeout", backoff=300)
    AccountsMeta().set_field(key(ref(accounts[0])), "alias", "dev")
    AccountsMeta().set_field(key(ref(accounts[0])), "threshold", 85.0)
    payload = json.loads(cli(capsys, "list", "--json")[1])
    assert payload["mode"] == "pinned" and payload["selected"]["slot"] == 1 and payload["activeAccountNumber"] == 1
    assert "duplicateAccountWarnings" not in payload and "lockstepUsageWarnings" not in payload
    first, second, third = payload["accounts"]
    assert {k: first[k] for k in ("slot", "number", "email", "workspace", "health", "enabled", "active", "alias",
                                  "threshold", "usageStatus")} == {
        "slot": 1, "number": 1, "email": "test@example.test", "workspace": "Personal", "health": "Ready",
        "enabled": True, "active": True, "alias": "dev", "threshold": 85.0, "usageStatus": "ok"}
    assert first["quota"]["fiveHour"]["usedPercent"] == 42.0
    assert first["plan"]["label"] == "Pro" and first["plan"]["planType"] == "pro"
    assert first["usage"]["fiveHour"]["pct"] == 42.0 and first["usage"]["fiveHour"]["resetsAt"].endswith("Z")
    assert set(first["usage"]["sevenDay"]) >= {"pct", "resetsAt", "countdown", "clock", "expectedPct", "aheadOfPace"}
    assert 29 < first["usageAgeSeconds"] < 40 and first["usageFetchedAt"].endswith("Z")
    assert "disabled" not in first and "lastGoodUsage" not in first
    assert second["disabled"] is True and second["usageStatus"] == "disabled" and second["usage"] is None
    assert second["lastGoodUsage"]["fiveHour"]["pct"] == 10.0 and 1199 < second["lastGoodAgeSeconds"] < 1210
    assert "usageError" not in second, "a disabled entry explains its own null usage"
    assert third["usageStatus"] == "no_credentials" and "alias" not in third and "threshold" not in third
    # Additive (P6): the server-side ids another machine's `import-usage` matches on, never a token or
    # this machine's record id.
    assert [(row["accountId"], row["workspaceId"]) for row in (first, second, third)] == [
        (f"fixture-workspace-{i}", f"fixture-workspace-{i}") for i in range(3)]
    assert "fixture-sensitive" not in json.dumps(payload)
    assert not any(f'"fixture-{i}"' in json.dumps(payload) for i in range(3))


def test_a_failing_account_reports_its_error_and_retry_time(capsys) -> None:
    accounts = [entry(0, claims=True)]
    write_pool(accounts)
    seed_usage(accounts[0], error="http-429", backoff=600)
    row = json.loads(cli(capsys, "list", "--json")[1])["accounts"][0]
    assert row["usageStatus"] == "unavailable" and row["usageError"] == "http-429"
    assert row["usageRetryAt"].endswith("Z") and row["usage"] is None


# The usage endpoint's refusals of a saved login, as it sends them, by account email.
REFUSALS = {
    "b@example.test": (401, {"error": {"message": "Encountered invalidated oauth token for user, failing request",
                                       "type": None, "code": "token_revoked", "param": None}, "status": 401}),
    "c@example.test": (402, {"detail": {"code": "deactivated_workspace"}}),
    "d@example.test": (403, {"error": {"code": "account_deactivated"}}),
    "e@example.test": (401, {}),
}


class Refusing(Fetches):
    """Answers each account in REFUSALS with its refusal, through the real classifier, and every other
    account with a reading."""

    def __call__(self, accounts: list[dict], cancel: object, *, stagger: float = 0.0) -> dict[str, FetchOutcome]:
        from codex_swap.usage import classify_auth
        found = super().__call__(accounts, cancel, stagger=stagger)
        for account in accounts:
            if account["email"] in REFUSALS:
                status, body = REFUSALS[account["email"]]
                kind, code = classify_auth(status, json.dumps(body).encode())
                found[key(ref(account))] = FetchOutcome(error=kind, code=code)
        return found


@pytest.mark.parametrize("kind, note", [
    ("codex-login", "this login is also Codex's own sign-in"),
    ("lease-orphaned", "a refresh was interrupted — sign in again"),
    ("invalid_grant", "the refresh token was refused — sign in again"),
])
def test_an_expired_token_the_engine_could_not_refresh_names_why_in_list_and_on_the_dashboard(
        capsys, kind: str, note: str) -> None:
    """The engine quarantined the login (its refresh failed for good), so its expired token stays
    expired: `list` and the dashboard name that failure, never "token expired … retries automatically".
    A transient refresh failure keeps the expired token's note."""
    import threading
    stuck, waiting = entry(0, expiresAt=1), entry(1, expiresAt=1)
    write_pool([stuck, waiting])
    seed_usage(stuck, 20, 10, error=kind, backoff=3600)
    seed_usage(waiting, 20, 10, error="lease-busy", backoff=3600)
    out = cli(capsys, "list")[1]
    assert note in out
    assert out.count("token expired — refreshed when a router next uses it") == 1, "only the transient one"
    shown = LocalBackend().usage(threading.Event(), store_only=True)
    assert shown[key(ref(stuck))].last_error == kind
    assert shown[key(ref(waiting))].last_error is None


def test_list_and_status_show_a_refused_login_with_its_fix_and_code(capsys, monkeypatch) -> None:
    fetches = Refusing()
    monkeypatch.setattr(usage_store, "fetch_outcomes", fetches)
    emails = ["a@example.test", "b@example.test", "c@example.test", "d@example.test", "e@example.test"]
    accounts = [entry(i, email, claims=True) for i, email in enumerate(emails)]
    pool_file = write_pool(accounts, pinnedAccountIndex=1)
    for account in accounts[1:]:
        seed_usage(account, 0, 0, age=3000, next_poll=-60)  # Old 0% readings, due for a read.
    before = pool_file.read_bytes()
    out = cli(capsys, "list")[1]
    assert sorted(fetches.asked) == emails
    assert has_line(out, r"  1: a@example\.test · Plus")
    assert has_line(out, r"  2: b@example\.test \(active\)")
    assert has_line(out, r"     Needs sign-in — coswap add 2 \(token_revoked\)")
    assert has_line(out, r"     Workspace disabled — the server reports this workspace deactivated "
                         r"\(deactivated_workspace\)")
    assert has_line(out, r"     Account deactivated — sign in again with coswap add 4 \(account_deactivated\)")
    assert has_line(out, r"     Login refused — retried less often; if it lasts, sign in again: coswap add 5")
    assert len([line for line in lines(out) if line == "     └ last seen 0% used · 50m ago"]) == 4
    payload = json.loads(cli(capsys, "list", "--json")[1])
    found = {row["email"]: row for row in payload["accounts"]}
    assert {email: (found[email]["usageStatus"], found[email]["usageError"], found[email].get("usageErrorCode"))
            for email in emails[1:]} == {
        "b@example.test": ("relogin_required", "auth-revoked", "token_revoked"),
        "c@example.test": ("workspace_deactivated", "workspace-deactivated", "deactivated_workspace"),
        "d@example.test": ("account_deactivated", "account-deactivated", "account_deactivated"),
        "e@example.test": ("unavailable", "auth-unknown", None)}
    assert found["e@example.test"]["usageRetryAt"].endswith("Z"), "an unexplained 401 is retried"
    assert not any("usageRetryAt" in found[email] for email in emails[1:4]), "only a new login lifts these"
    assert found["b@example.test"]["usage"] is None and found["b@example.test"]["lastGoodUsage"]["fiveHour"]["pct"] == 0
    assert found["b@example.test"]["health"] == "Ready", "the pool's own health is unchanged"
    status = json.loads(cli(capsys, "status", "--json")[1])["active"]
    assert (status["number"], status["usageStatus"], status["usageError"], status["usageErrorCode"]) == (
        2, "relogin_required", "auth-revoked", "token_revoked")
    assert has_line(cli(capsys, "status")[1], r"  Needs sign-in — coswap add 2 \(token_revoked\)")
    cli(capsys, "list")
    assert sorted(fetches.asked) == emails, "no refused login was asked again"
    assert pool_file.read_bytes() == before, "polling never writes the pool"
    assert "Encountered" not in data_paths.usage_cache_path().read_text()


def test_switch_strategies_skip_a_login_the_server_refused(capsys, monkeypatch) -> None:
    """The auto-switch engine never picks a login the usage endpoint refused, and neither does `switch`:
    rotation and next-available skip it with its fix, and best leaves it out of the comparison."""
    monkeypatch.setattr(usage_store, "fetch_outcomes", Refusing())
    accounts = [entry(0, "a@example.test", claims=True), entry(1, "b@example.test", claims=True),
                entry(2, "f@example.test", claims=True)]
    write_pool(accounts, activeIndexByFamily={"codex": 0})
    seed_usage(accounts[0], 50, 10)
    seed_usage(accounts[1], 0, 0, age=3000, next_poll=-60)
    seed_usage(accounts[2], 70, 10)
    cli(capsys, "list")  # Reads b: 401 token_revoked.
    best = json.loads(cli(capsys, "switch", "--strategy", "best", "--json")[1])
    assert (best["switched"], best["reason"]) == (False, "already-best")
    assert lines(cli(capsys, "switch")[1])[:2] == ["Skipping Account-2 (needs sign-in, sign in again with coswap add 2)",
                                                  "Switched to Account-3 (f@example.test)"]
    write_pool(accounts, activeIndexByFamily={"codex": 0})
    payload = json.loads(cli(capsys, "switch", "--strategy", "next-available", "--json")[1])
    assert payload["warnings"] == ["Skipped Account-2 (needs sign-in)"] and payload["to"]["number"] == 3


def test_list_fetches_only_what_is_due_and_status_only_the_selected_account(capsys, monkeypatch) -> None:
    fetches = Fetches()
    monkeypatch.setattr(usage_store, "fetch_outcomes", fetches)
    accounts = [entry(0, "a@example.test", claims=True), entry(1, "b@example.test", claims=True),
                entry(2, "c@example.test", claims=True), entry(3, "d@example.test")]
    write_pool(accounts, activeIndexByFamily={"codex": 1})
    seed_usage(accounts[2], 5, 5)  # fresh: served from the store
    cli(capsys, "status")
    assert fetches.asked == ["b@example.test"]
    out = cli(capsys, "list")[1]
    assert fetches.asked == ["b@example.test", "a@example.test"], "fresh, sentinel and just-read accounts are not asked"
    assert has_line(out, r"  1: a@example.test · Plus")
    cli(capsys, "list")
    assert len(fetches.asked) == 2


def test_status_shows_the_selected_account_mode_and_last_routing(capsys) -> None:
    accounts = [entry(0, claims=True), entry(1, name="Business", claims=True)]
    write_pool(accounts, pinnedAccountIndex=1)
    seed_usage(accounts[1], 42, 63)
    AccountsMeta().set_field(key(ref(accounts[1])), "alias", "biz")
    out = cli(capsys, "status")[1]
    assert lines(out)[:3] == ["Status: Account-2 (test@example.test [Business])", "  Mode: Pinned",
                              "  Total managed accounts: 2"]
    assert has_line(out, r"  ├ 5h:  42%   resets .{5,12}\s+in 2h 9m")
    payload = json.loads(cli(capsys, "status", "--json")[1])
    assert payload["active"]["number"] == 2 and payload["active"]["alias"] == "biz"
    assert payload["active"]["usageStatus"] == "ok" and payload["active"]["usage"]["fiveHour"]["pct"] == 42.0
    assert payload["totalManagedAccounts"] == 2 and payload["selected"]["slot"] == 2
    assert [row["slot"] for row in payload["accounts"]] == [1, 2]


def test_auto_status_and_auto_on_keep_their_codex_forms(capsys) -> None:
    write_pool(pinnedAccountIndex=1)
    assert cli(capsys, "auto", "status")[1] == ("Mode: Pinned\nSelected: #2 test@example.test · Business\n"
                                                "Last routed: —\nAuto-switch loop: not running\n")
    assert cli(capsys, "auto", "on")[1] == "Automatic selection is on.\n"
    assert "pinnedAccountIndex" not in saved()


# switch


def test_a_direct_switch_pins_the_exact_workspace_and_lists_the_accounts(capsys) -> None:
    write_pool(activeIndexByFamily={"codex": 1}, affinityGeneration=4)
    code, _, err = cli(capsys, "switch", "test@example.test")
    assert code == 1 and err == ("Error: Email 'test@example.test' is ambiguous — matches accounts: 1 [Personal], "
                                 "2 [Business]. Use account number instead (e.g., coswap switch 1).\n")
    code, out, _ = cli(capsys, "switch", "2")
    assert code == 0 and lines(out)[0] == "Pinned Account-2 (test@example.test)"
    assert lines(out)[1] == "Accounts:" and has_line(out, r"  2: test@example.test \[Business\] \(active\)")
    assert has_line(out, r"Managed Codex sessions use the new account from their next request — no restart needed\.")
    pool = saved()
    assert pool["pinnedAccountIndex"] == 1 and pool["affinityGeneration"] == 5
    assert lines(cli(capsys, "switch", "1")[1])[0] == "Switched to Account-1 (test@example.test)"


def test_switching_to_the_pinned_account_is_a_no_op_unless_forced(capsys) -> None:
    write_pool([entry(0), entry(1, name="Business", rateLimitResetTimes={"codex": FAR})], pinnedAccountIndex=1,
               affinityGeneration=4)
    before = Path(paths.pool_path()).read_text()
    out = cli(capsys, "switch", "2")[1]
    assert out == ("Already on Account-2 (test@example.test)\n"
                   "To pin it again and clear its rate-limit markers, run: coswap switch 2 --force\n")
    assert Path(paths.pool_path()).read_text() == before
    payload = json.loads(cli(capsys, "switch", "2", "--json")[1])
    assert (payload["switched"], payload["reason"], payload["strategy"]) == (False, "already-active", "direct")
    assert payload["from"] == payload["to"] == {"number": 2, "email": "test@example.test"}
    out = cli(capsys, "switch", "2", "--force")[1]
    assert lines(out)[0] == "Activated Account-2 (test@example.test)"
    pool = saved()
    assert pool["affinityGeneration"] == 5 and "rateLimitResetTimes" not in pool["accounts"][1]
    payload = json.loads(cli(capsys, "switch", "2", "--force", "--json")[1])
    assert (payload["switched"], payload["reason"]) == (False, "activated")


def test_ready_is_a_floor_even_force_cannot_bypass(capsys) -> None:
    write_pool([entry(0), entry(1, name="Business", authInvalidatedAt=1), entry(2, "x@example.test", enabled=False)])
    before = Path(paths.pool_path()).read_text()
    for argv in (["switch", "2"], ["switch", "2", "--force"], ["switch", "3", "--force"]):
        code, _, err = cli(capsys, *argv)
        assert (code, err) == (1, "Error: That account is unavailable. Check its login or enable it first.\n"), argv
    assert Path(paths.pool_path()).read_text() == before


def test_direct_switch_json_reports_from_and_to(capsys) -> None:
    write_pool([entry(0), entry(1, "b@example.test", "B")], activeIndexByFamily={"codex": 0})
    payload = json.loads(cli(capsys, "switch", "b@example.test", "--json")[1])
    assert payload == {"schemaVersion": 1, "switched": True, "from": {"number": 1, "email": "test@example.test"},
                       "to": {"number": 2, "email": "b@example.test"}, "strategy": "direct", "reason": "switched",
                       "message": "Switched to Account-2 (b@example.test)", "warnings": []}
    payload = json.loads(cli(capsys, "switch", "1", "--json")[1])
    assert payload["reason"] == "switched"
    cli(capsys, "auto", "on")
    payload = json.loads(cli(capsys, "switch", "1", "--json")[1])
    assert (payload["switched"], payload["reason"], payload["message"]) == (False, "pinned",
                                                                            "Pinned Account-1 (test@example.test)")


def test_an_alias_and_an_invalid_identifier(capsys) -> None:
    accounts = [entry(0), entry(1, "b@example.test")]
    write_pool(accounts)
    AccountsMeta().set_field(key(ref(accounts[1])), "alias", "dev")
    assert lines(cli(capsys, "switch", "DEV")[1])[0] == "Switched to Account-2 (b@example.test)"
    assert cli(capsys, "switch", "nobody")[2] == "Error: Invalid account identifier: nobody\n"
    assert cli(capsys, "switch", "no@example.test")[2] == "Error: No account found with identifier: no@example.test\n"
    assert cli(capsys, "switch", "7")[2] == "Error: Account-7 does not exist\n"


def test_an_ambiguous_email_asks_which_workspace_at_a_terminal(capsys, terminal: Terminal) -> None:
    write_pool()
    terminal.answers = ["2"]
    out = cli(capsys, "switch", "test@example.test")[1]
    assert lines(out)[:3] == ["Multiple accounts found for 'test@example.test':", "  1: test@example.test [Personal]",
                              "  2: test@example.test [Business]"]
    assert terminal.prompts == ["Enter account number to switch to: "] and saved()["pinnedAccountIndex"] == 1
    terminal.answers = ["9"]
    out = cli(capsys, "switch", "test@example.test")[1]
    assert lines(out)[-1] == "Cancelled" and saved()["pinnedAccountIndex"] == 1
    code, out, _ = cli(capsys, "switch", "test@example.test", "--json")
    assert code == 1 and json.loads(out)["error"]["message"].startswith("Email 'test@example.test' is ambiguous")


def test_bare_switch_rotates_past_unusable_accounts_and_wraps(capsys) -> None:
    write_pool([entry(0, "a@example.test"), entry(1, "b@example.test", enabled=False),
                entry(2, "c@example.test", authInvalidatedAt=5), entry(3, "d@example.test")],
               activeIndexByFamily={"codex": 0})
    out = cli(capsys, "switch")[1]
    assert lines(out)[:3] == ["Skipping Account-2 (disabled)",
                              "Skipping Account-3 (needs sign-in, sign in again with coswap add 3)",
                              "Switched to Account-4 (d@example.test)"]
    assert saved()["pinnedAccountIndex"] == 3
    payload = json.loads(cli(capsys, "switch", "--json")[1])
    assert payload["to"] == {"number": 1, "email": "a@example.test"} and payload["strategy"] == "rotation"
    assert payload["from"] == {"number": 4, "email": "d@example.test"} and payload["warnings"] == []


def test_bare_switch_with_nothing_to_rotate_to(capsys) -> None:
    write_pool([entry(0)])
    assert cli(capsys, "switch")[1] == "Only one account is managed. Add more accounts to switch between.\n"
    assert json.loads(cli(capsys, "switch", "--json")[1])["reason"] == "only-one-account"
    write_pool([entry(0), entry(1, "b@example.test", enabled=False)])
    before = Path(paths.pool_path()).read_text()
    out = cli(capsys, "switch")[1]
    assert lines(out) == ["Skipping Account-2 (disabled)", "No other accounts are ready to switch to.",
                          "Sign in again to a skipped account with: coswap add <number>"]
    payload = json.loads(cli(capsys, "switch", "--json")[1])
    assert payload["reason"] == "no-valid-target" and payload["warnings"] == ["Skipped Account-2 (disabled)"]
    assert Path(paths.pool_path()).read_text() == before


def three_with_usage(current_five: float, others: tuple[float | None, float | None]) -> list[dict]:
    accounts = [entry(0, "a@example.test", claims=True), entry(1, "b@example.test", claims=True),
                entry(2, "c@example.test", claims=True)]
    write_pool(accounts, activeIndexByFamily={"codex": 0})
    if data_paths.usage_cache_path().exists():
        data_paths.usage_cache_path().unlink()
    seed_usage(accounts[0], current_five, 10)
    for account, used in zip(accounts[1:], others):
        if used is not None:
            seed_usage(account, used, 10)
    return accounts


def test_strategy_best_switches_only_to_strictly_more_headroom(capsys) -> None:
    three_with_usage(80, (30, 30))
    out = cli(capsys, "switch", "--strategy", "best")[1]
    assert lines(out)[0] == "Switched to Account-2 (b@example.test)", "ties go to the earliest slot"
    three_with_usage(30, (30, 80))
    out = cli(capsys, "switch", "--strategy", "best")[1]
    assert out == "Already on the account with the most remaining quota (Account-1).\n"
    assert json.loads(cli(capsys, "switch", "--strategy", "best", "--json")[1])["reason"] == "already-best"
    three_with_usage(30, (None, 80))
    assert cli(capsys, "switch", "--strategy", "best")[1] == (
        "No account with known usage has more remaining quota; some usage is unavailable — staying on Account-1.\n")
    three_with_usage(100, (100, 100))
    assert cli(capsys, "switch", "--strategy", "best")[1] == "All accounts are at their 5h/7d limit — staying on Account-1.\n"


def test_strategy_best_without_a_measurable_current_account_stays(capsys) -> None:
    accounts = three_with_usage(10, (None, None))
    data_paths.usage_cache_path().unlink()
    seed_usage(accounts[1], 10, 10)
    before = Path(paths.pool_path()).read_text()
    assert cli(capsys, "switch", "--strategy", "best")[1] == (
        "Current account usage is unavailable — staying on Account-1. Run coswap switch to rotate.\n")
    payload = json.loads(cli(capsys, "switch", "--strategy", "best", "--json")[1])
    assert (payload["switched"], payload["reason"]) == (False, "usage-unavailable")
    assert Path(paths.pool_path()).read_text() == before


def test_strategy_next_available_skips_exhausted_accounts(capsys) -> None:
    three_with_usage(50, (100, 20))
    out = cli(capsys, "switch", "--strategy", "next-available")[1]
    assert lines(out)[:2] == ["Skipping Account-2 (at 5h limit)", "Switched to Account-3 (c@example.test)"]
    three_with_usage(50, (100, 100))
    out = cli(capsys, "switch", "--strategy", "next-available")[1]
    assert lines(out)[-1] == "All other accounts are at their 5h/7d limit — staying on Account-1."
    payload = json.loads(cli(capsys, "switch", "--strategy", "next-available", "--json")[1])
    assert payload["reason"] == "candidates-exhausted" and len(payload["warnings"]) == 2


def test_a_switch_pulls_the_new_accounts_poll_plan_forward(capsys) -> None:
    accounts = [entry(0, claims=True), entry(1, "b@example.test", claims=True)]
    write_pool(accounts)
    seed_usage(accounts[1], 10, 10, age=100, next_poll=500)
    cli(capsys, "switch", "2")
    row = json.loads(data_paths.usage_cache_path().read_text())["accounts"][key(ref(accounts[1]))]
    assert row["pollIntervalS"] == 180 and row["nextPollAt"] - row["fetchedAt"] == pytest.approx(180, abs=1)


@oracle.requires_oracle
def test_upstream_sees_a_python_pin_and_generation(capsys, temp_home: Path) -> None:
    write_pool(affinityGeneration=4)
    cli(capsys, "switch", "2")
    loaded = oracle.call("load", temp_home)["result"]
    assert loaded["pinnedAccountIndex"] == 1 and loaded["affinityGeneration"] == 5


# remove, enable, disable


def test_remove_asks_at_a_terminal_and_refuses_without_one(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = [entry(0), entry(1, "b@example.test")]
    write_pool(accounts, pinnedAccountIndex=1)
    AccountsMeta().set_field(key(ref(accounts[1])), "alias", "dev")
    before = Path(paths.pool_path()).read_text()
    code, _, err = cli(capsys, "remove", "2")
    assert (code, err) == (1, "Error: remove asks for confirmation; run it in a terminal or add --yes\n")
    terminal = Terminal(monkeypatch)
    terminal.answers = ["yes", EOFError]
    for _ in range(2):
        out = cli(capsys, "remove", "dev")[1]
        assert lines(out) == ["Warning: Account-2 (b@example.test) is currently active", "Cancelled"]
    assert terminal.prompts == ["Are you sure you want to permanently remove Account-2 (b@example.test)? [y/N] "] * 2
    assert Path(paths.pool_path()).read_text() == before
    terminal.answers = ["Y"]
    assert lines(cli(capsys, "remove", "2")[1])[-1] == "Removed Account-2 (b@example.test)"
    assert len(saved()["accounts"]) == 1 and "pinnedAccountIndex" not in saved()
    assert json.loads(data_paths.accounts_path().read_text())["accounts"] == {}, "its alias went with it"


def test_remove_yes_skips_the_prompt(capsys) -> None:
    write_pool()
    assert cli(capsys, "remove", "1", "--yes")[1] == ("Warning: Account-1 (test@example.test) is currently active\n"
                                                     "Removed Account-1 (test@example.test)\n")
    assert [a["recordId"] for a in saved()["accounts"]] == ["fixture-1"]
    assert cli(capsys, "rm", "1", "--yes")[0] == 0 and saved()["accounts"] == []


def test_enable_and_disable_messages_and_no_op_writes(capsys) -> None:
    write_pool([entry(0), entry(1, "b@example.test")], pinnedAccountIndex=1, affinityGeneration=2)
    out = cli(capsys, "disable", "2")[1]
    assert lines(out) == ["Disabled Account-2 (b@example.test).",
                          "  It was the active account — routing moves to another account on the next request. "
                          "The pin is released."]
    assert saved()["accounts"][1]["enabled"] is False and "pinnedAccountIndex" not in saved()
    before = Path(paths.pool_path()).read_text()
    assert cli(capsys, "disable", "2")[1] == "Account-2 (b@example.test) is already disabled.\n"
    assert Path(paths.pool_path()).read_text() == before, "no write, so no generation bump"
    out = cli(capsys, "disable", "1")[1]
    assert lines(out)[-1] == ("  No accounts remain in rotation — auto-switch and bare switch have nothing to pick. "
                              "Re-enable one with coswap enable <num|email>.")
    assert lines(cli(capsys, "enable", "b@example.test")[1]) == ["Enabled Account-2 (b@example.test).",
                                                                   "  It is back in the rotation."]
    assert cli(capsys, "enable", "2")[1] == "Account-2 (b@example.test) is already enabled.\n"


# add (browser sign-in stubbed at the OAuth step; the real login write and its transaction run)


@pytest.fixture
def sign_in_as(monkeypatch: pytest.MonkeyPatch, terminal: Terminal) -> Any:
    from codex_swap.auth import login, oauth
    calls: list[str] = []

    def use(account_id: str, email: str, refresh: str = "rt-new") -> list[str]:
        tokens = oauth.Tokens(access=jwt({CLAIM: {"chatgpt_account_id": account_id}}), refresh=refresh,
                              expires=int(time.time() * 1000) + 3_600_000, id_token=jwt({"email": email}))

        def authorize(**_: Any) -> Any:
            calls.append(email)
            return tokens

        monkeypatch.setattr(login, "_authorize", authorize)
        monkeypatch.setattr(login, "resolve_login", lambda *_, **__: login.Selection())
        return calls

    return use


def test_add_appends_and_sets_an_alias(capsys, sign_in_as: Any) -> None:
    write_pool()
    sign_in_as("ws-new", "new@example.test")
    out = cli(capsys, "add", "--alias", "Fresh")[1]
    assert out == "Added Account 3: new@example.test [Workspace …ws-new]\n"
    assert [row.alias for row in LocalBackend().snapshot().accounts] == ["", "", "fresh"]
    pool = saved()
    assert "pinnedAccountIndex" not in pool and pool["activeIndex"] == 0, "a login never changes the selection"


def test_add_alias_is_checked_before_the_browser_and_inside_the_login_write(capsys, sign_in_as: Any) -> None:
    accounts = [entry(0), entry(1, "b@example.test")]
    write_pool(accounts)
    AccountsMeta().set_field(key(ref(accounts[0])), "alias", "dev")
    calls = sign_in_as("ws-new", "new@example.test")
    assert cli(capsys, "add", "--alias", "9")[2] == "Error: alias '9' cannot be purely numeric (reserved for slot numbers)\n"
    assert cli(capsys, "add", "2", "--alias", "dev")[2] == "Error: Alias 'dev' is already used by account 1\n"
    assert calls == []
    before = Path(paths.pool_path()).read_text()
    assert cli(capsys, "add", "--alias", "dev")[2] == "Error: Alias 'dev' is already used by account 1\n"
    assert calls == ["new@example.test"] and Path(paths.pool_path()).read_text() == before, "the login saved nothing"
    sign_in_as("fixture-workspace-0", "test@example.test")
    assert cli(capsys, "add", "--alias", "dev")[1].startswith("Updated credentials for Account 1 ")


def test_add_slot_is_checked_before_the_browser(capsys, sign_in_as: Any) -> None:
    write_pool()
    calls = sign_in_as("ws-new", "new@example.test")
    assert cli(capsys, "add", "--slot", "0")[2] == "Error: Slot number must be >= 1\n"
    assert cli(capsys, "add", "--slot", "4")[2] == "Error: Choose a slot from 1 to 3.\n"
    assert calls == []
    assert cli(capsys, "add", "--slot", "3")[1] == "Added Account 3: new@example.test [Workspace …ws-new]\n"


def test_add_slot_overwrites_the_occupant_only_after_a_yes(capsys, sign_in_as: Any, terminal: Terminal) -> None:
    accounts = [entry(0, "a@example.test"), entry(1, "b@example.test", "B"), entry(2, "c@example.test", "C")]
    write_pool(accounts, pinnedAccountIndex=2, affinityGeneration=5)
    AccountsMeta().set_field(key(ref(accounts[1])), "alias", "bee")
    sign_in_as("ws-new", "new@example.test")
    terminal.answers = ["n"]
    out = cli(capsys, "add", "--slot", "2")[1]
    assert lines(out) == ["Slot 2 already occupied", "b@example.test [B]", "Cancelled; the sign-in stays in slot 4.",
                          "Added Account 4: new@example.test [Workspace …ws-new]"]
    assert terminal.prompts == ["Overwrite slot 2? [y/N] "]
    assert [a["email"] for a in saved()["accounts"]] == ["a@example.test", "b@example.test", "c@example.test",
                                                         "new@example.test"]
    terminal.answers = ["y"]
    out = cli(capsys, "add", "--slot", "2")[1]
    assert lines(out)[-1] == "Updated credentials for Account 2 (new@example.test [Workspace …ws-new])."
    pool = saved()
    assert [a["email"] for a in pool["accounts"]] == ["a@example.test", "new@example.test", "c@example.test"]
    assert pool["accounts"][pool["pinnedAccountIndex"]]["email"] == "c@example.test"
    assert pool["affinityGeneration"] == 5, "the occupant sat above the pin: no bump"
    assert json.loads(data_paths.accounts_path().read_text())["accounts"] == {}, "the occupant's alias went with it"


def test_add_slot_takes_over_the_alias_of_the_account_it_replaces(capsys, sign_in_as: Any, terminal: Terminal) -> None:
    accounts = [entry(0, "a@example.test"), entry(1, "b@example.test", "B")]
    write_pool(accounts)
    AccountsMeta().set_field(key(ref(accounts[1])), "alias", "bee")
    sign_in_as("ws-new", "new@example.test")
    terminal.answers = ["n"]
    out = cli(capsys, "add", "--slot", "2", "--alias", "bee")[1]
    assert lines(out)[-2:] == ["Alias not set: Alias 'bee' is already used by account 2",
                               "Added Account 3: new@example.test [Workspace …ws-new]"]
    terminal.answers = ["y"]
    cli(capsys, "add", "--slot", "2", "--alias", "bee")
    assert [(row.email, row.alias) for row in LocalBackend().snapshot().accounts] == [("a@example.test", ""),
                                                                                       ("new@example.test", "bee")]


def test_add_slot_without_a_terminal_answer_refuses_but_keeps_the_sign_in(capsys, sign_in_as: Any,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()
    sign_in_as("ws-new", "new@example.test")
    monkeypatch.setattr(cli_module.sys.stdin, "isatty", lambda: True)
    from codex_swap import switcher
    monkeypatch.setattr(switcher, "_confirmable", lambda: False)
    code, out, err = cli(capsys, "add", "--slot", "1")
    assert code == 1 and err == ("Error: Slot 1 is taken; run add in a terminal to confirm, or add --yes. "
                                 "The sign-in was saved in slot 3.\n")
    assert len(saved()["accounts"]) == 3
    assert cli(capsys, "add", "--slot", "1", "--yes")[1].endswith("Updated credentials for Account 1 "
                                                                   "(new@example.test [Workspace …ws-new]).\n")
    assert [a["email"] for a in saved()["accounts"]] == ["new@example.test", "test@example.test"]


def test_add_slot_moves_an_existing_account(capsys, sign_in_as: Any, terminal: Terminal) -> None:
    accounts = [entry(0, "a@example.test"), entry(1, "b@example.test", "B"), entry(2, "c@example.test", "C")]
    write_pool(accounts)
    sign_in_as("fixture-workspace-0", "a@example.test")
    terminal.answers = ["y"]
    out = cli(capsys, "add", "--slot", "3")[1]
    assert lines(out)[-2:] == ["Moved from slot 1 → 2", "Updated credentials for Account 2 (a@example.test [Personal])."]
    assert [a["email"] for a in saved()["accounts"]] == ["b@example.test", "a@example.test"]
    sign_in_as("fixture-workspace-1", "b@example.test")
    out = cli(capsys, "add", "--slot", "3")[1]
    assert lines(out) == ["Moved from slot 1 → 2", "Updated credentials for Account 2 (b@example.test [B])."]
    assert [a["email"] for a in saved()["accounts"]] == ["a@example.test", "b@example.test"]


# Several logins in a row: codex-multi-auth's "Add another account?" after each sign-in that saved one


ANOTHER = "Add another account? [y/N] "


@pytest.fixture
def sign_ins(monkeypatch: pytest.MonkeyPatch, terminal: Terminal) -> Any:
    """Browser sign-ins stubbed at the OAuth step, one script step per sign-in: an email signs in that
    login (workspace ws-<name>, or the one given as (email, workspace)), an exception is raised there
    instead. Returns each sign-in's force_new_login (prompt=login)."""
    from codex_swap.auth import login, oauth
    script: list[Any] = []
    forced: list[bool] = []

    def authorize(*, force_new_login: bool, **_: Any) -> Any:
        assert script, "a sign-in the test did not script"
        forced.append(force_new_login)
        step = script.pop(0)
        if isinstance(step, BaseException):
            raise step
        email, workspace = step if isinstance(step, tuple) else (step, f"ws-{step.split('@')[0]}")
        return oauth.Tokens(access=jwt({CLAIM: {"chatgpt_account_id": workspace}}), refresh=f"rt-{email}",
                            expires=int(time.time() * 1000) + 3_600_000, id_token=jwt({"email": email}))

    monkeypatch.setattr(login, "_authorize", authorize)
    monkeypatch.setattr(login, "resolve_login", lambda *_, **__: login.Selection())

    def use(*steps: Any) -> list[bool]:
        script[:] = steps
        return forced

    return use


def stdout_is_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """stdout is a terminal too (called in the test, once capsys holds it), printing plain text."""
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)


def emails() -> list[str]:
    return [account["email"] for account in saved()["accounts"]]


def test_add_asks_for_another_account_until_the_answer_is_no(capsys, sign_ins: Any, terminal: Terminal,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    forced = sign_ins("a@example.test", "b@example.test", "c@example.test")
    stdout_is_a_terminal(monkeypatch)
    terminal.answers = ["y", "yes", "n"]
    code, out, err = cli(capsys, "add")
    assert (code, err) == (0, "")
    assert lines(out) == ["Added Account 1: a@example.test [Workspace …ws-a]",
                          "Added Account 2: b@example.test [Workspace …ws-b]",
                          "Added Account 3: c@example.test [Workspace …ws-c]"]
    assert terminal.prompts == [ANOTHER] * 3
    assert emails() == ["a@example.test", "b@example.test", "c@example.test"]
    assert forced == [False, True, True], "each sign-in after the first starts from a fresh login (prompt=login)"


def test_add_without_a_terminal_on_stdout_adds_one_and_never_asks(capsys, sign_ins: Any, terminal: Terminal) -> None:
    sign_ins("a@example.test", "b@example.test")
    # stdin is a terminal (sign-in needs one); stdout is captured, as in a pipe.
    assert cli(capsys, "add") == (0, "Added Account 1: a@example.test [Workspace …ws-a]\n", "")
    code, out, err = cli(capsys, "add", "--json")
    assert (code, out) == (1, "") and err.endswith("error: --json can only be used with 'list', 'status', or 'switch'\n")
    assert terminal.prompts == [] and emails() == ["a@example.test"]


def test_add_target_slot_and_alias_name_the_first_sign_in_only(capsys, sign_ins: Any, terminal: Terminal,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool([entry(0, "old@example.test"), entry(1, "b@example.test", "B")])
    # Account 2 signs in again, then a new login: kept, the target would refuse it as another account.
    sign_ins(("b@example.test", "fixture-workspace-1"), "c@example.test")
    stdout_is_a_terminal(monkeypatch)
    terminal.answers = ["y", "n"]
    code, out, _ = cli(capsys, "add", "2", "--slot", "1", "--alias", "first", "--yes")
    assert code == 0 and lines(out)[-2:] == ["Updated credentials for Account 1 (b@example.test [B]).",
                                             "Added Account 2: c@example.test [Workspace …ws-c]"]
    assert terminal.prompts == [ANOTHER] * 2, "--yes answers the slot's question, never this one"
    assert [(row.email, row.alias) for row in LocalBackend().snapshot().accounts] == [
        ("b@example.test", "first"), ("c@example.test", "")]


@pytest.mark.parametrize("ending", ["cancelled", "failed"])
def test_a_cancelled_or_failed_sign_in_ends_the_add_loop(capsys, sign_ins: Any, terminal: Terminal,
                                                         monkeypatch: pytest.MonkeyPatch, ending: str) -> None:
    from codex_swap.auth import login
    forced = sign_ins("a@example.test", login._Cancelled() if ending == "cancelled" else BackendError(login.FAILED),
                      "b@example.test")
    stdout_is_a_terminal(monkeypatch)
    terminal.answers = ["y"]
    code, out, err = cli(capsys, "add")
    if ending == "cancelled":
        assert (code, lines(out)[-1], err) == (0, "Sign-in cancelled.", "")
    else:
        assert (code, err) == (1, "Error: Sign-in did not complete.\n")
    assert terminal.prompts == [ANOTHER], "asked after the saved login only"
    assert len(forced) == 2 and emails() == ["a@example.test"]


@pytest.mark.parametrize(("answer", "status"), [(KeyboardInterrupt, 130), (EOFError, 0)])
def test_ctrl_c_at_add_another_ends_add_with_130_and_end_of_input_means_no(
        capsys, sign_ins: Any, terminal: Terminal, monkeypatch: pytest.MonkeyPatch, answer: type, status: int) -> None:
    sign_ins("a@example.test", "b@example.test")
    stdout_is_a_terminal(monkeypatch)
    terminal.answers = [answer]
    code, out, _ = cli(capsys, "add")
    assert code == status and terminal.prompts == [ANOTHER]
    assert lines(out)[0] == "Added Account 1: a@example.test [Workspace …ws-a]"
    assert lines(out)[1:] == (["", "Operation cancelled"] if answer is KeyboardInterrupt else [])
    assert emails() == ["a@example.test"], "the saved login stays"


def scripted_dashboard(monkeypatch: pytest.MonkeyPatch, terminal: Terminal, *requests: Any) -> list[tuple[str, str, int]]:
    """The dashboard as `coswap tui` opens it: each opening returns the next request (a LoginRequest, or
    None to quit) and records its view, its notice and how many questions the terminal had asked."""
    from codex_swap import tui
    queue = list(requests)
    opened: list[tuple[str, str, int]] = []

    def run_dashboard(backend: Any, view: str = "home", notice: str = "") -> Any:
        opened.append((view, notice, len(terminal.prompts)))
        return queue.pop(0)

    monkeypatch.setattr(tui, "run_dashboard", run_dashboard)
    return opened


def test_the_dashboard_asks_to_add_another_account_before_it_comes_back(capsys, sign_ins: Any, terminal: Terminal,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_swap.auth import login
    write_pool([entry(0, "old@example.test")])
    forced = sign_ins("a@example.test", "b@example.test", login._Cancelled())
    stdout_is_a_terminal(monkeypatch)
    opened = scripted_dashboard(monkeypatch, terminal, LoginRequest(None), LoginRequest(None), None)
    terminal.answers = ["y", "n"]
    code, out, _ = cli(capsys, "tui")
    assert code == 0 and lines(out) == ["Account added.", "Account added."]
    # Two sign-ins and both questions before the dashboard came back; a cancelled sign-in asks nothing.
    assert opened == [("home", "", 0), ("home", "Account added.", 2), ("home", "Sign-in cancelled.", 2)]
    assert terminal.prompts == [ANOTHER] * 2
    assert emails() == ["old@example.test", "a@example.test", "b@example.test"] and forced == [True] * 3


def test_ctrl_c_at_the_dashboards_add_another_ends_with_130(capsys, sign_ins: Any, terminal: Terminal,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    sign_ins("a@example.test")
    stdout_is_a_terminal(monkeypatch)
    opened = scripted_dashboard(monkeypatch, terminal, LoginRequest(None))
    terminal.answers = [KeyboardInterrupt]
    code, out, _ = cli(capsys, "tui")
    assert (code, lines(out)) == (130, ["Account added.", "", "Operation cancelled"])
    assert opened == [("home", "", 0)] and emails() == ["a@example.test"]


# Per-account settings


def test_alias_verb(capsys) -> None:
    write_pool([entry(0), entry(1, "b@example.test")])
    assert cli(capsys, "alias")[1] == "No aliases set\n"
    assert cli(capsys, "alias", "2", "Dev")[1] == "Set alias 'dev' for Account 2\n"
    assert cli(capsys, "alias", "1", "dev")[2] == "Error: Alias 'dev' is already used by account 2\n"
    assert cli(capsys, "alias", "dev", "ops")[1] == "Set alias 'ops' for Account 2\n"
    assert cli(capsys, "alias", "1", "a b")[2] == "Error: alias 'a b' may only contain letters, digits, '-', '_', and '.'\n"
    assert cli(capsys, "alias")[1] == "Aliases:\n  2: ops (b@example.test)\n"
    assert cli(capsys, "alias", "ops", "--unset")[1] == "Removed alias for Account 2\n"
    assert cli(capsys, "alias", "2", "--unset")[1] == "Removed alias for Account 2\n"


def test_threshold_verb(capsys) -> None:
    write_pool([entry(0), entry(1, "b@example.test")])
    assert cli(capsys, "threshold")[1] == "Switch-away thresholds:\n  global default  90%\n  No per-account overrides set\n"
    assert cli(capsys, "threshold", "2", "85")[1] == "Set Account-2 (b@example.test) threshold to 85%.\n"
    assert cli(capsys, "threshold", "2", "85.0")[1] == "Account-2 (b@example.test) is already at 85%.\n"
    before = data_paths.accounts_path().read_text()
    assert cli(capsys, "threshold", "2", "150")[2] == "Error: threshold must be between 50 and 99.9, got 150\n"
    assert cli(capsys, "threshold", "2", "x")[2] == "Error: threshold must be between 50 and 99.9, got 'x'\n"
    assert data_paths.accounts_path().read_text() == before
    settings.set_setting("autoswitch.threshold", "80")
    assert cli(capsys, "threshold")[1] == "Switch-away thresholds:\n  global default  80%\n  Account-2  85%\n"
    assert cli(capsys, "threshold", "2", "--unset")[1] == ("Cleared threshold for Account-2 (b@example.test) — now "
                                                           "using the global default.\n")
    assert cli(capsys, "threshold", "2", "--unset")[1] == ("Account-2 (b@example.test) has no threshold override — "
                                                           "already using the global default.\n")


def test_priority_verb(capsys) -> None:
    write_pool([entry(0), entry(1, "b@example.test")])
    assert cli(capsys, "priority", "2", "7")[1] == "Account-2 (b@example.test) priority: 7 (used by priority-consume-first).\n"
    assert cli(capsys, "priority", "2", "1001")[2] == "Error: priority must be an integer between 0 and 1000\n"
    assert cli(capsys, "priority")[1] == ("Account priorities (higher first; default 0):\n"
                                          "  Account-1  test@example.test  0\n  Account-2  b@example.test  7\n"
                                          "Used only by the priority-consume-first auto-switch strategy "
                                          "(autoswitch.strategy)\n")
    assert cli(capsys, "priority", "2", "--unset")[1] == ("Account-2 (b@example.test) priority: 0 "
                                                          "(used by priority-consume-first).\n")
    assert json.loads(data_paths.accounts_path().read_text())["accounts"] == {}


# swap and move


def test_swap_and_move_reorder_the_pool_and_keep_the_selection(capsys) -> None:
    accounts = [entry(0, "a@example.test"), entry(1, "b@example.test"), entry(2, "c@example.test")]
    write_pool(accounts, pinnedAccountIndex=0, affinityGeneration=5)
    AccountsMeta().set_field(key(ref(accounts[2])), "alias", "cee")
    assert cli(capsys, "swap", "1", "cee")[1] == "Swapped Account 1 and Account 3:\n  1: c@example.test\n  3: a@example.test\n"
    pool = saved()
    assert pool["accounts"][pool["pinnedAccountIndex"]]["email"] == "a@example.test" and pool["affinityGeneration"] == 5
    assert cli(capsys, "move", "a@example.test", "2")[1] == ("Swapped Account 3 and Account 2:\n"
                                                             "  2: a@example.test\n  3: b@example.test\n")
    assert [a["email"] for a in saved()["accounts"]] == ["c@example.test", "a@example.test", "b@example.test"]
    # Not adjacent: a move trades places with the occupant (Claude Swap), it does not shift the rows between.
    assert cli(capsys, "move", "cee", "3")[1] == "Swapped Account 1 and Account 3:\n  1: b@example.test\n  3: c@example.test\n"
    assert [a["email"] for a in saved()["accounts"]] == ["b@example.test", "a@example.test", "c@example.test"]
    assert cli(capsys, "move", "2", "2")[1] == "Already in slot 2: a@example.test\n"
    assert cli(capsys, "move", "2", "4")[2] == "Error: Choose a slot from 1 to 3.\n"
    assert cli(capsys, "move", "2", "x")[2] == ("Error: Target slot must be a positive slot number, got: 'x' "
                                                "(use `swap` to trade two accounts by identifier)\n")
    assert cli(capsys, "swap", "2", "a@example.test")[2] == "Error: Cannot swap an account with itself\n"
    assert saved()["affinityGeneration"] == 5
    pool = saved()
    assert pool["accounts"][pool["pinnedAccountIndex"]]["email"] == "a@example.test"
    assert [row.alias for row in LocalBackend().snapshot().accounts] == ["", "", "cee"]


# config and theme


def test_config_verbs(capsys) -> None:
    out = cli(capsys, "config")[1]
    assert has_line(out, r"autoswitch\.threshold\s+90\s+\(default\)")
    assert cli(capsys, "config", "set", "autoswitch.threshold", "80")[1] == "autoswitch.threshold = 80\n"
    assert has_line(cli(capsys, "config", "list")[1], r"autoswitch\.threshold\s+80\s*")
    assert cli(capsys, "config", "get", "autoswitch.threshold")[1] == "80\n"
    payload = json.loads(cli(capsys, "config", "get", "autoswitch.threshold", "--json")[1])
    assert payload == {"schemaVersion": 1, "key": "autoswitch.threshold", "value": 80.0, "isSet": True}
    payload = json.loads(cli(capsys, "config", "--json")[1])
    assert payload["path"] == str(data_paths.settings_path()) and payload["unrecognized"] == []
    assert cli(capsys, "config", "set", "autoswitch.threshold", "200")[2] == (
        "Error: autoswitch.threshold must be between 50 and 99.9\n")
    assert cli(capsys, "config", "unset", "autoswitch.threshold")[1] == "autoswitch.threshold unset (default: 90)\n"
    assert cli(capsys, "config", "unset", "autoswitch.threshold")[2] == "autoswitch.threshold is not set; nothing to do\n"
    assert cli(capsys, "config", "path")[1] == f"{data_paths.settings_path()}\n"


def test_theme_is_a_shortcut_for_config_set_ui_theme(capsys) -> None:
    assert cli(capsys, "theme", "light")[1] == "ui.theme = light\n"
    assert cli(capsys, "theme", "System")[1] == "ui.theme = auto\n"
    assert json.loads(data_paths.settings_path().read_text()) == {"schemaVersion": 1, "ui": {"theme": "auto"}}
    assert LocalBackend().theme() == "auto"


# purge


def test_purge_removes_only_codex_swaps_own_data(capsys, temp_home: Path, terminal: Terminal) -> None:
    write_pool()
    settings.set_setting("ui.theme", "dark")
    AccountsMeta().set_field("k", "alias", "dev")
    legacy = settings.legacy_preferences_path()
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"theme": "Light"}')
    pool_before = Path(paths.pool_path()).read_text()
    terminal.answers = ["n"]
    out = cli(capsys, "purge")[1]
    assert lines(out)[0] == "This will remove ALL codex-swap data from your system:" and lines(out)[-1] == "Cancelled"
    assert terminal.prompts == ["Are you sure you want to purge all data? [y/N] "] and data_paths.data_root().exists()
    terminal.answers = ["y"]
    out = cli(capsys, "--debug", "purge")[1]
    assert has_line(out, rf"  - Directory: {re.escape(str(data_paths.data_root()))}")
    assert lines(out)[-1] == "Purge complete."
    assert not data_paths.data_root().exists() and not legacy.exists() and not legacy.parent.exists()
    assert Path(paths.pool_path()).read_text() == pool_before
    assert (temp_home / ".codex").is_dir()


def test_purge_refuses_without_confirmation_a_live_session_or_an_overlap(capsys, temp_home: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    settings.set_setting("ui.theme", "dark")
    code, _, err = cli(capsys, "purge")
    assert (code, err) == (1, "Error: purge asks for confirmation; run it in a terminal or add --yes\n")
    entry_path = sessions.register(str(temp_home))
    code, _, err = cli(capsys, "purge", "--yes")
    assert (code, err) == (1, f"Error: Live coswap run session(s) found (PID {os.getpid()}). Exit them first, then retry purge.\n")
    sessions.unregister(entry_path)
    monkeypatch.setenv("CODEX_MULTI_AUTH_DIR", str(data_paths.data_root() / "pool"))
    code, _, err = cli(capsys, "purge", "--yes")
    assert code == 1 and err.startswith("Error: The data directory ") and "overlaps the account pool" in err
    assert data_paths.settings_path().exists()
    monkeypatch.setenv("CODEX_MULTI_AUTH_DIR", str(temp_home / ".codex" / "multi-auth"))
    assert cli(capsys, "purge", "--yes")[0] == 0 and not data_paths.data_root().exists()
    assert cli(capsys, "purge", "--yes")[1].endswith("No codex-swap data found to remove.\n\nPurge complete.\n")


@pytest.mark.parametrize("platform", [
    pytest.param("darwin", marks=pytest.mark.skipif(sys.platform != "darwin", reason="launchd is macOS-only")),
    "elsewhere"])
def test_purge_refuses_while_another_live_auto_switch_engine_runs(capsys, platform: str, request: pytest.FixtureRequest,
                                                                  no_real_menubar_service: Any) -> None:
    """Codex: purge deletes a live engine's ownership record, after which that engine no longer hands
    its pin back. A live `coswap auto` loop (or the dashboard's live view, or a foreground menu bar)
    refuses the purge before the prompt; on macOS launchd is asked once, since only the launchd menu
    bar is one that purge stops itself."""
    from autoswitch_fixtures import pinned_name, write_pool
    from test_autoswitch_owner import owner_record, write_owner
    if platform == "elsewhere":
        request.getfixturevalue("off_macos")
    write_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    write_owner(owner_record("b", before={"mode": "automatic"}, pid=os.getppid(), beat=time.time()))
    code, out, err = cli(capsys, "purge", "--yes")
    assert (code, out) == (1, "")
    assert err == (f"Error: A live auto-switch engine is running (PID {os.getppid()}): a `coswap auto` loop, the "
                   "dashboard's Auto-switch view or `coswap menubar --foreground`. Stop it first (it returns its pin "
                   "when it stops), then retry purge.\n")
    assert data_paths.autoswitch_state_path().exists() and pinned_name() == "b"
    assert no_real_menubar_service.verbs() == (["print"] if platform == "darwin" else [])


def test_installed_entry_point_runs(temp_home: Path) -> None:
    done = subprocess.run([sys.executable, "-m", "codex_swap", "--version"], capture_output=True, text=True,
                          env={**os.environ}, cwd=temp_home, timeout=60)
    assert done.returncode == 0 and done.stdout.startswith("codex-swap ")
