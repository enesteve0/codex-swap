"""`coswap run [account]`, `map` and `unmap`, the session registry's account and the run-session guard
on the command line (Claude Swap 1.2.0's cli.py `_run_command`, `_map_command`, `_unmap_command`,
switcher.py `_refuse_session_shell` and `_ensure_no_live_session`).

"Inside a session" is this test process acting as a `coswap run` launcher whose Codex shell the
command runs in: its own registry entry naming an account, and CODEX_SWAP_SESSION naming its pid.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from autoswitch_fixtures import Harness, keyof, pool_bytes, seed
from autoswitch_fixtures import write_pool as write_engine_pool
from codex_swap import autoswitch, data_paths, launcher, sessions
from codex_swap.accounts_meta import AccountsMeta
from codex_swap.fsutil import atomic_write_json
from codex_swap.local import LocalBackend
from codex_swap.mappings import MappingStore, normalize_path
from codex_swap.model import key, ref
from codex_swap.pool import paths
from test_cli import Terminal, cli, entry, has_line, lines, offline, saved, sign_in_as, terminal, write_pool  # noqa: F401

GUARD = sessions.SESSION_SHELL


def three() -> list[dict]:
    accounts = [entry(0, "a@example.test", "A"), entry(1, "b@example.test", "B"), entry(2, "c@example.test", "C")]
    write_pool(accounts)
    return accounts


def identity(account: dict) -> str:
    return key(ref(account))


def inside_session(monkeypatch: pytest.MonkeyPatch, account: str | None) -> Path:
    """Run the rest of the test as a command started from a `coswap run` session's shell."""
    path = sessions.register(os.getcwd(), account, pid=os.getpid())
    monkeypatch.setenv(sessions.SESSION_ENV, str(os.getpid()))
    return path


def own_files() -> dict[str, bytes]:
    """Every file in the data root, for "nothing changed" checks (the log aside)."""
    root = data_paths.data_root()
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and p.name != "codex-swap.log"} if root.exists() else {}


# `run [NUM|EMAIL] [--debug] [-- codex arguments]`


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], str | None]]:
    seen: list[tuple[list[str], str | None]] = []
    monkeypatch.setattr(launcher, "launch", lambda args, account=None: seen.append((args, account)) or 0)
    return seen


@pytest.mark.parametrize(("argv", "expected"), [
    (["run"], ([], None)),
    (["run", "--", "resume", "--all"], (["resume", "--all"], None)),
    (["run", "2"], ([], "2")),
    (["run", "dev", "--", "resume", "--last"], (["resume", "--last"], "dev")),
    (["run", "b@example.test", "--debug", "--", "--", "-x"], (["--", "-x"], "b@example.test")),
    (["--debug", "run", "2", "--", "--debug"], (["--debug"], "2")),
])
def test_run_takes_an_account_then_codex_arguments_after_the_separator(capsys, launches, argv, expected) -> None:
    assert cli(capsys, *argv)[0] == 0
    assert launches == [expected]


def test_run_help_names_the_account_and_the_separator(capsys) -> None:
    code, out, _ = cli(capsys, "run", "--help")
    assert code == 0
    assert lines(out)[0] == "usage: coswap run [-h] [--debug] [NUM|EMAIL] [-- codex arguments]"
    assert "Account to run (number, email, or alias). Omit to use the current directory's mapping" in " ".join(out.split())
    assert has_line(out, r"  coswap run dev -- resume --all      # forward args after '--' to codex")
    main_help = cli(capsys, "help")[1]
    for pattern in (r"  coswap run <num\|email> \[-- \.\.\.\]   run Codex as an account, this terminal only",
                    r"  coswap run \[-- \.\.\.\]               run this dir's mapped account, else the pool",
                    r"  coswap map <num\|email> \[path\]     map a directory to an account",
                    r"  coswap map                        list directory mappings",
                    r"  coswap unmap \[path\]               remove a directory mapping",
                    r"  coswap run 2 -- resume --all             # forward args after '--' to codex"):
        assert has_line(main_help, pattern), pattern


# `map` and `unmap`


def test_map_lists_maps_by_identity_and_unmaps(capsys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = three()
    AccountsMeta().set_field(identity(accounts[1]), "alias", "dev")
    assert lines(cli(capsys, "map")[1]) == ["No directory mappings yet.", "Map one with: coswap map <NUM|EMAIL> [PATH]"]
    work = tmp_path / "work"
    work.mkdir()
    shown = normalize_path(work)
    assert cli(capsys, "map", "2", str(work))[1] == f"Mapped {shown} → Account-2 (b@example.test)\n"
    assert cli(capsys, "map", "dev", str(work))[1] == f"Mapped {shown} → Account-2 (b@example.test)\n"
    assert cli(capsys, "map", "c@example.test", str(work))[1] == (
        f"Mapped {shown} → Account-3 (c@example.test) (was b@example.test)\n")
    stored = json.loads(data_paths.mappings_path().read_text())
    assert stored["schemaVersion"] == 1 and stored["mappings"][shown]["account"] == identity(accounts[2])
    monkeypatch.chdir(work)
    assert cli(capsys, "map", "1")[1] == f"Mapped {shown} → Account-1 (a@example.test) (was c@example.test)\n"
    missing = tmp_path / "later"
    out = cli(capsys, "map", "3", str(missing))[1]
    assert lines(out) == [f"Warning: {missing} is not an existing directory (mapping it anyway)",
                          f"Mapped {normalize_path(missing)} → Account-3 (c@example.test)"]
    # The account, not its slot: after a swap the listing shows each one's new slot.
    assert cli(capsys, "swap", "1", "3")[0] == 0
    assert lines(cli(capsys, "map")[1]) == ["Directory mappings:", *sorted([
        f"  {normalize_path(missing)} → 1: c@example.test", f"  {shown} → 3: a@example.test"])]
    assert cli(capsys, "unmap")[1] == f"Unmapped {shown}\n"
    assert cli(capsys, "unmap")[1] == f"No mapping for {shown}\n"
    assert cli(capsys, "unmap", str(missing))[1] == f"Unmapped {normalize_path(missing)}\n"
    assert MappingStore().all() == {}


def test_map_shows_a_removed_account_and_the_workspace_tag(capsys, tmp_path: Path) -> None:
    accounts = [entry(0, "same@example.test", "Personal"), entry(1, "same@example.test", "Business")]
    write_pool(accounts)
    MappingStore().set(tmp_path / "x", identity(accounts[1]), "same@example.test")
    MappingStore().set(tmp_path / "y", '["record-gone", "ws-gone"]', "gone@example.test")
    assert lines(cli(capsys, "map")[1]) == ["Directory mappings:",
                                            f"  {normalize_path(tmp_path / 'x')} → 2: same@example.test [Business]",
                                            f"  {normalize_path(tmp_path / 'y')} → gone@example.test (account removed)"]


def test_map_resolves_deterministically(capsys, tmp_path: Path) -> None:
    write_pool([entry(0, "same@example.test"), entry(1, "same@example.test", "Business")])
    code, _, err = cli(capsys, "map", "same@example.test", str(tmp_path))
    assert code == 1 and err.startswith("Error: Email 'same@example.test' is ambiguous — matches accounts: 1 [Personal], "
                                        "2 [Business].")
    assert cli(capsys, "map", "9", str(tmp_path))[2] == "Error: Account-9 does not exist\n"
    assert not data_paths.mappings_path().exists()


# The run-session guard: Claude Swap's nine call sites, mapped to Codex Swap's verbs

REFUSED = {
    "switch NUM (_perform_switch)": ["switch", "2"],
    "bare switch (_perform_switch)": ["switch"],
    "switch --strategy (_perform_switch)": ["switch", "--strategy", "best"],
    "auto on (Codex: the selection)": ["auto", "on"],
    "auto --once live (engine switches)": ["auto", "--once"],
    "auto loop live (engine switches)": ["auto"],
    "add (add_account)": ["add"],
    "add NUM, sign in again (add_account)": ["add", "1"],
    "remove (remove_account)": ["remove", "2", "--yes"],
    "swap (swap_accounts)": ["swap", "1", "2"],
    "move (move_account)": ["move", "2", "1"],
    "alias set (set_alias)": ["alias", "1", "dev"],
    "alias unset (unset_alias)": ["alias", "1", "--unset"],
    "purge (purge)": ["purge", "--yes"],
}

ALLOWED = {
    "list": ["list"], "status": ["status"], "auto status": ["auto", "status"], "dry run": ["auto", "--once", "--dry-run"],
    "threshold": ["threshold", "1", "80"], "priority": ["priority", "1", "3"], "disable": ["disable", "3"],
    "enable": ["enable", "3"], "map": ["map", "1"], "unmap": ["unmap"], "config": ["config", "set", "ui.orgTag", "on"],
    "theme": ["theme", "dark"], "aliases": ["alias"], "thresholds": ["threshold"],
}


@pytest.mark.parametrize("argv", REFUSED.values(), ids=REFUSED.keys())
def test_account_changes_are_refused_inside_a_session(capsys, monkeypatch, terminal: Terminal, argv: list[str]) -> None:
    accounts = three()
    AccountsMeta().set_field(identity(accounts[0]), "alias", "keep")
    inside_session(monkeypatch, identity(accounts[1]))
    before, files = pool_bytes(), own_files()
    code, out, err = cli(capsys, *argv)
    assert (code, out, err) == (1, "", f"Error: {GUARD}\n")
    assert terminal.prompts == [], "refused before any prompt"
    assert pool_bytes() == before and own_files() == files


# Each verb refuses before its own checks, so a command that would otherwise answer differently (or ask)
# shows the switcher's own guard, not only the backend's.
FIRST = {
    "bare switch, one account (Only one account)": (["switch"], 1),
    "switch to the pinned account (Already on)": (["switch", "1"], 3),
    "add with a bad alias (alias error)": (["add", "--alias", "9"], 3),
    "remove at a terminal (the prompt)": (["remove", "2"], 3),
    "alias with a bad name (alias error)": (["alias", "1", "9"], 3),
    "swap with itself (Cannot swap)": (["swap", "1", "1"], 3),
    "move to its own slot (Already in)": (["move", "1", "1"], 3),
}


@pytest.mark.parametrize(("argv", "count"), FIRST.values(), ids=FIRST.keys())
def test_each_verb_refuses_before_its_own_checks(capsys, monkeypatch, terminal: Terminal, argv: list[str],
                                                 count: int) -> None:
    accounts = [entry(i, f"{'abc'[i]}@example.test", "ABC"[i]) for i in range(count)]
    write_pool(accounts, pinnedAccountIndex=0)
    inside_session(monkeypatch, identity(accounts[-1]))
    assert cli(capsys, *argv) == (1, "", f"Error: {GUARD}\n")
    assert terminal.prompts == []


BACKEND_EDITS = {
    "change switch": lambda backend, rows: backend.change("switch", ref(rows[1])),
    "change auto": lambda backend, rows: backend.change("auto", None),
    "change remove": lambda backend, rows: backend.change("remove", ref(rows[1])),
    "remove": lambda backend, rows: backend.remove(ref(rows[1])),
    "swap": lambda backend, rows: backend.swap(ref(rows[0]), ref(rows[1])),
    "move": lambda backend, rows: backend.move(ref(rows[0]), 2),
    "replace": lambda backend, rows: backend.replace(ref(rows[1]), ref(rows[0]), 2),
    "set alias": lambda backend, rows: backend.set_alias(ref(rows[0]), "dev"),
    "unset alias": lambda backend, rows: backend.set_alias(ref(rows[0]), None),
    "sign in": lambda backend, rows: backend.sign_in(None),
}


@pytest.mark.parametrize("edit", BACKEND_EDITS.values(), ids=BACKEND_EDITS.keys())
def test_the_backend_refuses_every_guarded_edit_inside_a_session(monkeypatch, terminal: Terminal, edit: Any) -> None:
    """The check every surface shares (the dashboard, the CLI, later the menu bar)."""
    accounts = three()
    inside_session(monkeypatch, identity(accounts[2]))
    before, files = pool_bytes(), own_files()
    with pytest.raises(autoswitch.BackendError) as refused:
        edit(LocalBackend(), accounts)
    assert str(refused.value) == GUARD
    assert pool_bytes() == before and own_files() == files


def test_the_backend_leaves_claude_swaps_unguarded_setters_alone(monkeypatch) -> None:
    accounts = three()
    inside_session(monkeypatch, identity(accounts[2]))
    backend = LocalBackend()
    backend.set_threshold(ref(accounts[0]), 80)
    backend.set_priority(ref(accounts[0]), 3)
    backend.change("disable", ref(accounts[1]))
    backend.change("enable", ref(accounts[1]))
    meta = backend.metadata([backend.snapshot().accounts[0]])[identity(accounts[0])]
    assert (meta.policy.threshold, meta.policy.priority) == (80, 3)


def test_switch_json_inside_a_session_is_the_error_envelope(capsys, monkeypatch) -> None:
    accounts = three()
    inside_session(monkeypatch, identity(accounts[1]))
    code, out, _ = cli(capsys, "switch", "2", "--json")
    assert code == 1 and json.loads(out)["error"] == {"type": "BackendError", "message": GUARD}


@pytest.mark.parametrize("argv", ALLOWED.values(), ids=ALLOWED.keys())
def test_reads_and_the_setters_claude_swap_leaves_unguarded_still_work(capsys, monkeypatch, argv: list[str]) -> None:
    accounts = three()
    inside_session(monkeypatch, identity(accounts[1]))
    code, _, err = cli(capsys, *argv)
    assert GUARD not in err
    assert code in (0, 2), err  # `auto --once --dry-run` exits 2: no action needed


@pytest.mark.parametrize("session", ["follows the pool", "ended", "stale variable", "another pid"])
def test_only_a_live_session_with_an_account_guards(capsys, monkeypatch, session: str) -> None:
    accounts = three()
    if session == "follows the pool":
        inside_session(monkeypatch, None)
    elif session == "ended":
        sessions.unregister(inside_session(monkeypatch, identity(accounts[1])))
    elif session == "stale variable":
        monkeypatch.setenv(sessions.SESSION_ENV, "999999999")
    else:
        sessions.register(os.getcwd(), identity(accounts[1]), pid=os.getppid())
        monkeypatch.setenv(sessions.SESSION_ENV, str(os.getpid()))
    assert cli(capsys, "switch", "2")[0] == 0
    assert saved()["pinnedAccountIndex"] == 1


def test_dead_owner_recovery_still_runs_inside_a_session(capsys, monkeypatch) -> None:
    """Every command's start hands back the pin of an auto-switch loop that died, the guard
    notwithstanding: even a command the guard then refuses."""
    write_engine_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    inside_session(monkeypatch, keyof("c"))
    stale = time.time() - 1201
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "owner": {
        "id": "another-engine", "pid": os.getppid(), "startedAt": stale, "heartbeatAt": stale,
        "heartbeatMaxGapS": 1200.0, "account": keyof("b"), "pending": None, "before": {"mode": "automatic"}}})
    code, out, err = cli(capsys, "swap", "1", "2")
    assert code == 1 and err == ("Automatic selection restored: a stopped auto-switch loop had pinned Account-2.\n"
                                 f"Error: {GUARD}\n")
    pool = saved()
    assert "pinnedAccountIndex" not in pool and pool["activeIndex"] == 1
    assert "owner" not in json.loads(data_paths.autoswitch_state_path().read_text())


def test_a_live_engine_cannot_claim_the_pins_inside_a_session(monkeypatch) -> None:
    """engine.claim() is the guard for every live loop that claims (the dashboard's go-live, the
    menu bar later); `auto --once` never claims, so the CLI guards it too."""
    write_engine_pool("abc")
    inside_session(monkeypatch, keyof("c"))
    harness = Harness()
    with pytest.raises(autoswitch.BackendError) as refused:
        harness.engine.claim()
    assert str(refused.value) == GUARD
    assert not harness.engine.owns_pins and not data_paths.autoswitch_state_path().exists()


# `remove` and a live session's account (Claude Swap's _ensure_no_live_session)


def test_remove_refuses_an_account_a_live_session_holds_before_the_prompt(capsys, terminal: Terminal, tmp_path) -> None:
    accounts = three()
    MappingStore().set(tmp_path / "one", identity(accounts[1]), "b@example.test")
    MappingStore().set(tmp_path / "two", identity(accounts[1]), "b@example.test")
    MappingStore().set(tmp_path / "three", identity(accounts[2]), "c@example.test")
    session = sessions.register(str(tmp_path), identity(accounts[1]))
    sessions.register(str(tmp_path), identity(accounts[1]), pid=os.getppid())
    before = pool_bytes()
    refusal = (f"Error: Account-2 (b@example.test) has a live session-mode Codex instance (PID {os.getpid()}, "
               f"{os.getppid()}). Exit it first, then retry remove.\n")
    assert cli(capsys, "remove", "2")[2] == refusal
    assert terminal.prompts == [], "checked before the prompt"
    assert cli(capsys, "remove", "b@example.test", "--yes")[2] == refusal
    assert pool_bytes() == before and len(MappingStore().all()) == 3
    # A session that follows the shared pool, or holds another account, holds nothing back.
    sessions.unregister(session)
    sessions.unregister(sessions.session_path(os.getppid()))
    sessions.register(str(tmp_path))
    terminal.answers = ["y"]
    out = cli(capsys, "remove", "2")[1]
    assert lines(out)[-2:] == ["Removed Account-2 (b@example.test)", "Removed 2 directory mapping(s) for this account"]
    assert [entry["account"] for entry in MappingStore().all().values()] == [identity(accounts[2])]


def test_the_backend_refuses_for_every_surface(tmp_path) -> None:
    accounts = three()
    sessions.register(str(tmp_path), identity(accounts[2]))
    before = pool_bytes()
    with pytest.raises(Exception) as refused:
        LocalBackend().change("remove", ref(accounts[2]))
    assert str(refused.value) == (f"Account-3 (c@example.test) has a live session-mode Codex instance "
                                  f"(PID {os.getpid()}). Exit it first, then retry remove.")
    with pytest.raises(Exception) as displaced:
        LocalBackend().replace(ref(accounts[2]), ref(accounts[0]), 3)
    assert str(displaced.value).endswith("Exit it first, then retry the operation.")
    assert pool_bytes() == before


def test_add_slot_over_a_live_sessions_account_is_refused_before_the_browser(capsys, sign_in_as: Any, tmp_path) -> None:
    accounts = three()
    sessions.register(str(tmp_path), identity(accounts[1]))
    calls = sign_in_as("ws-new", "new@example.test")
    assert cli(capsys, "add", "--slot", "2", "--yes")[2] == (
        f"Error: Account-2 (b@example.test) has a live session-mode Codex instance (PID {os.getpid()}). "
        "Exit it first, then retry the operation.\n")
    assert calls == []
    # Signing in again to the slot's own account displaces nothing.
    sign_in_as("fixture-workspace-1", "b@example.test")
    assert cli(capsys, "add", "2", "--slot", "2")[1].startswith("Updated credentials for Account 2 ")


def test_add_slot_overwrite_prunes_the_occupants_mappings(capsys, sign_in_as: Any, terminal: Terminal, tmp_path) -> None:
    accounts = three()
    MappingStore().set(tmp_path, identity(accounts[1]), "b@example.test")
    sign_in_as("ws-new", "new@example.test")
    out = cli(capsys, "add", "--slot", "2", "--yes")[1]
    assert "Removed 1 directory mapping(s) for this account" in lines(out)
    assert MappingStore().all() == {}


def test_purge_takes_mappings_with_the_data_root(capsys, tmp_path) -> None:
    three()
    MappingStore().set(tmp_path, '["record-a", "ws-a"]', "a@example.test")
    assert cli(capsys, "purge", "--yes")[0] == 0
    assert not data_paths.mappings_path().exists() and not data_paths.data_root().exists()


# `list`: running sessions with their account (Claude Swap's "Running instances" lines)


@pytest.fixture
def live_pid() -> Iterator[int]:
    """A third live process id, besides this process and its parent (pid 1 is live only on POSIX)."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield process.pid
    finally:
        process.kill()
        process.wait()


def test_list_names_each_running_sessions_account(capsys, temp_home: Path, live_pid: int) -> None:
    accounts = three()
    sessions.register(str(temp_home / "project"))
    sessions.register(str(temp_home / "project"), identity(accounts[1]), pid=os.getppid())
    sessions.register(str(temp_home / "work"), identity(accounts[1]), pid=live_pid)
    out = cli(capsys, "list")[1]
    tail = lines(out)[lines(out).index("Running instances:"):]
    assert sorted(tail[1:]) == sorted([f"  ● coswap run   ~{os.sep}project  (1 session)",
                                       f"  ● coswap run → Account-2 (b@example.test)   ~{os.sep}project  (1 session)",
                                       f"  ● coswap run → Account-2 (b@example.test)   ~{os.sep}work  (1 session)"])
    assert "sessions" not in json.loads(cli(capsys, "list", "--json")[1]), "Claude Swap's list --json carries none"


def test_list_says_when_a_sessions_account_was_removed(capsys, temp_home: Path) -> None:
    three()
    sessions.register(str(temp_home / "x"), '["record-gone", "ws-gone"]')
    assert lines(cli(capsys, "list")[1])[-1] == f"  ● coswap run → (account removed)   ~{os.sep}x  (1 session)"


def test_no_running_sessions_no_section(capsys) -> None:
    three()
    assert "Running instances" not in cli(capsys, "list")[1]
    assert not re.search("coswap run", cli(capsys, "status")[1])
