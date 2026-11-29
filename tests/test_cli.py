"""CLI lifecycle against the real pool layer in a temporary home (ported from the TypeScript CLI test)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import oracle
from codex_swap import cli as cli_module
from codex_swap import data_paths, launcher
from codex_swap.cli import GENERIC_ERROR, main
from codex_swap.local import LocalBackend
from codex_swap.pool import paths


def write_pool(**extra) -> Path:
    accounts = [{"accountId": f"fixture-workspace-{i}", "recordId": f"fixture-{i}", "email": "test@example.test",
                 "accessToken": f"fixture-sensitive-access-{i}", "refreshToken": f"fixture-sensitive-refresh-{i}",
                 "expiresAt": 4102444800000, "addedAt": 1 + i, "lastUsed": 0, "enabled": True,
                 "workspaces": [{"id": f"fixture-workspace-{i}", "name": name, "enabled": True}]}
                for i, name in enumerate(["Personal", "Business"])]
    path = Path(paths.pool_path())
    path.write_text(json.dumps({"version": 3, "accounts": accounts, "activeIndex": 0, **extra}))
    return path


def cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), LocalBackend())
    out, err = capsys.readouterr()
    return code, out, err


def test_lifecycle_targets_exact_workspaces(capsys, temp_home: Path) -> None:
    pool = write_pool(activeIndexByFamily={"codex": 1})
    code, out, _ = cli(capsys, "list", "--json")
    listed = json.loads(out)
    assert code == 0 and len(listed["accounts"]) == 2
    assert listed["selected"]["slot"] == 2, "automatic mode shows the router's Codex cursor"
    assert "fixture-sensitive" not in out and "Token" not in out

    code, _, err = cli(capsys, "switch", "test@example.test")
    assert code == 1 and "multiple workspaces" in err
    assert cli(capsys, "switch", "2")[1] == "Pinned #2 test@example.test · Business.\n"
    assert json.loads(pool.read_text())["pinnedAccountIndex"] == 1

    cli(capsys, "disable", "2")
    changed = json.loads(pool.read_text())
    assert "pinnedAccountIndex" not in changed
    assert [a["enabled"] for a in changed["accounts"]] == [True, False]
    cli(capsys, "enable", "2")
    code, _, err = cli(capsys, "remove", "2")
    assert code == 1 and "--yes" in err
    assert cli(capsys, "remove", "2", "--yes")[0] == 0
    assert len(json.loads(pool.read_text())["accounts"]) == 1

    assert cli(capsys, "theme", "light")[1] == "Theme saved: Light\n"
    assert json.loads(data_paths.settings_path().read_text()) == {"schemaVersion": 1, "ui": {"theme": "light"}}


def test_empty_home_and_command_errors(capsys) -> None:
    code, out, _ = cli(capsys, "list", "--json")
    assert code == 0 and json.loads(out) == {"schemaVersion": 1, "mode": "automatic", "selected": None, "lastRouted": None,
                                             "reason": "", "accounts": []}
    assert list(json.loads(out))[0] == "schemaVersion"
    assert json.loads(cli(capsys, "status", "--json")[1])["schemaVersion"] == 1
    assert cli(capsys, "status")[1].endswith("No saved accounts. Run codex-swap add.\n")
    assert cli(capsys, "switch", "1")[2] == "No matching saved account.\n"
    assert cli(capsys, "bogus")[2] == "Unknown command. Run codex-swap --help.\n"
    assert cli(capsys, "theme", "purple")[2] == "Usage: codex-swap theme [system|dark|light]\n"
    assert cli(capsys, "run")[2] == "Managed Codex requires an interactive terminal.\n"
    assert cli(capsys, "run", "resume")[2] == "Usage: codex-swap run [-- codex arguments]\n"
    assert cli(capsys, "add")[2] == "Sign-in requires an interactive terminal.\n"
    assert "codex-swap run" in cli(capsys, "--help")[1]


def test_unreadable_pool_is_reported_without_details(capsys) -> None:
    Path(paths.pool_path()).write_text("{broken")
    code, out, err = cli(capsys, "list")
    assert code == 1 and out == "" and err == "Saved account storage could not be validated.\n"


@pytest.mark.parametrize("command", ["list", "status"])
def test_handled_errors_in_json_mode_print_the_envelope_to_stdout(capsys, command: str) -> None:
    Path(paths.pool_path()).write_text("{broken")
    code, out, err = cli(capsys, command, "--json")
    assert (code, err) == (1, "")
    assert json.loads(out) == {"schemaVersion": 1, "error": {"type": "BackendError",
                                                             "message": "Saved account storage could not be validated."}}
    code, out, err = cli(capsys, command, "--json", "extra")
    assert (code, err) == (1, "")
    assert json.loads(out)["error"] == {"type": "UsageError", "message": f"Usage: codex-swap {command} [--json]"}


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
    assert (code, out, err) == (1, "", GENERIC_ERROR + "\n")
    log = data_paths.log_path().read_text()
    assert "Unexpected error: OSError" in log and "fixture-sensitive" not in log and "/private/path" not in log


@pytest.mark.parametrize("argv", [["list"], ["list", "--json"], ["switch", "1"]])
def test_ctrl_c_exits_130_and_keeps_json_stdout_clean(capsys, argv: list[str]) -> None:
    code, out, err = main(argv, Failing(KeyboardInterrupt())), *capsys.readouterr()
    assert code == 130
    if "--json" in argv:
        assert (out, err) == ("", "\nOperation cancelled.\n")
    else:
        assert (out, err) == ("\nOperation cancelled.\n", "")


def test_debug_is_global_and_logs_to_stderr_and_the_file(capsys) -> None:
    for argv in (["--debug", "status"], ["status", "--debug"]):
        code, out, err = cli(capsys, *argv)
        assert code == 0 and out.startswith("Mode: Automatic")
        assert err == "DEBUG: command: status\n"
    assert data_paths.log_path().read_text().count("DEBUG - command: status") == 2
    if os.name != "nt":
        assert data_paths.log_path().stat().st_mode & 0o777 == 0o600
    code, out, err = cli(capsys, "list", "--json", "--debug")
    assert code == 0 and json.loads(out)["schemaVersion"] == 1 and "DEBUG" in err


def test_without_debug_nothing_is_logged_or_created(capsys) -> None:
    assert cli(capsys, "status")[0] == 0
    assert capsys.readouterr().err == ""
    assert not data_paths.data_root().exists(), "the log is created on its first record only"


def test_debug_after_the_separator_belongs_to_codex(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(launcher, "launch", lambda args: seen.append(args) or 0)
    assert cli(capsys, "run", "--debug", "--", "resume", "--debug")[0] == 0
    assert seen == [["resume", "--debug"]]
    assert cli_module.split_debug(["--debug", "run", "--", "--debug"]) == (["run", "--", "--debug"], True)
    assert cli_module.split_debug(["list"]) == (["list"], False)


@oracle.requires_oracle
def test_upstream_sees_a_python_pin_and_generation(capsys, temp_home: Path) -> None:
    write_pool(affinityGeneration=4)
    cli(capsys, "switch", "2")
    loaded = oracle.call("load", temp_home)["result"]
    assert loaded["pinnedAccountIndex"] == 1 and loaded["affinityGeneration"] == 5


def test_installed_entry_point_runs(temp_home: Path) -> None:
    done = subprocess.run([sys.executable, "-m", "codex_swap", "--version"], capture_output=True, text=True,
                          env={**os.environ}, cwd=temp_home, timeout=60)
    assert done.returncode == 0 and done.stdout.startswith("codex-swap ")
