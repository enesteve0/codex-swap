"""Run operations of the pinned codex-multi-auth release (compat/) as a test oracle.

Every Node process starts from a minimal environment rooted in a temporary home, with
codex-multi-auth's side effects switched off. Its one-time install setup depends on the
working directory, so the child also runs inside the temporary home.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
COMPAT = REPO / "compat"
DRIVER = COMPAT / "driver.mjs"
NODE = shutil.which("node")

available = bool(NODE) and (COMPAT / "node_modules" / "codex-multi-auth" / "package.json").is_file()
requires_oracle = pytest.mark.skipif(
    not available, reason="oracle needs Node and `npm ci --ignore-scripts --prefix compat`"
)


def safe_env(home: Path, **extra: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR") if key in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CODEX_HOME=str(home / ".codex"),
        CODEX_MULTI_AUTH_DIR=str(home / ".codex" / "multi-auth"),
        CODEX_MULTI_AUTH_SYNC_CODEX_CLI="0",
        npm_config_ignore_scripts="true",
        CODEX_MULTI_AUTH_APP_BIND="0",
        CODEX_MULTI_AUTH_APP_LAUNCHER_INSTALL="0",
        CODEX_MULTI_AUTH_ENFORCE_CLI_FILE_AUTH_STORE="0",
    )
    env.update(extra)
    return env


def _command(home: Path, env: dict[str, str] | None) -> tuple[list[str], dict[str, str]]:
    assert NODE, "Node is required for oracle calls"
    return [NODE, str(DRIVER)], env if env is not None else safe_env(home)


def call(op: str, home: Path, env: dict[str, str] | None = None, timeout: float = 60, **payload) -> dict:
    """Run one oracle operation to completion and return its JSON result."""
    command, child_env = _command(home, env)
    done = subprocess.run(
        command, input=json.dumps({"op": op, **payload}), capture_output=True, text=True, encoding="utf-8",
        cwd=home, env=child_env, timeout=timeout,
    )
    if done.returncode != 0:
        raise AssertionError(f"oracle {op} failed ({done.returncode}):\n{done.stderr[-2000:]}")
    # Split on "\n" only: str.splitlines also breaks inside JSON strings at U+0085/U+2028/U+2029.
    return json.loads(done.stdout.rstrip("\n").split("\n")[-1])


def spawn(op: str, home: Path, env: dict[str, str] | None = None, **payload) -> subprocess.Popen[str]:
    """Start an oracle operation and return the running process (stdin already sent)."""
    command, child_env = _command(home, env)
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        cwd=home, env=child_env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
    )
    assert process.stdin
    process.stdin.write(json.dumps({"op": op, **payload}))
    process.stdin.close()
    # Python 3.12's communicate() flushes a closed stdin and raises; 3.13+ skips it.
    process.stdin = None
    return process
