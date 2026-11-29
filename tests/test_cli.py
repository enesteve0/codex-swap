"""CLI lifecycle against the real pool layer in a temporary home (ported from the TypeScript CLI test)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import oracle
from codex_swap.cli import main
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
    assert json.loads((temp_home / ".config" / "codex-swap" / "preferences.json").read_text()) == {"theme": "Light"}


def test_empty_home_and_command_errors(capsys) -> None:
    code, out, _ = cli(capsys, "list", "--json")
    assert code == 0 and json.loads(out) == {"mode": "automatic", "selected": None, "lastRouted": None, "reason": "", "accounts": []}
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
