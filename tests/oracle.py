"""Run operations of the pinned codex-multi-auth release (compat/) as a test oracle.

Every Node process starts from a minimal environment rooted in a temporary home, with
codex-multi-auth's side effects switched off. Its one-time install setup depends on the
working directory, so the child also runs inside the temporary home.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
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


class Session:
    """A running oracle operation driven one command at a time (driver.mjs `router_session`).

    Each command is one JSON line on stdin and gets one JSON line back. Reader threads drain
    stdout and stderr, so neither pipe can fill up and stall the child, and every read has a
    deadline, so a stuck oracle fails the test instead of hanging it.
    """

    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._errors: list[str] = []
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=lambda: self._errors.extend(process.stderr or ()), daemon=True).start()

    def _pump_stdout(self) -> None:
        for line in self.process.stdout or ():
            self._lines.put(line)
        self._lines.put(None)  # end of output

    def read(self, timeout: float = 60) -> dict:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(f"oracle session timed out:\n{''.join(self._errors)[-2000:]}") from None
        if line is None:
            self.process.wait(timeout)
            raise AssertionError(f"oracle session ended ({self.process.returncode}):\n{''.join(self._errors)[-2000:]}")
        return json.loads(line)

    def send(self, timeout: float = 60, **command) -> dict:
        assert self.process.stdin
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()
        return self.read(timeout)

    def close(self, timeout: float = 60) -> dict:
        """End the session and return the operation's result."""
        result = self.send(timeout, cmd="close")
        assert self.process.stdin
        self.process.stdin.close()
        self.process.wait(timeout)
        return result

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_: object) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(10)


def session(op: str, home: Path, env: dict[str, str] | None = None, **payload) -> Session:
    """Start an oracle operation that reads further commands from stdin."""
    command, child_env = _command(home, env)
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        cwd=home, env=child_env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
    )
    assert process.stdin
    process.stdin.write(json.dumps({"op": op, **payload}) + "\n")
    process.stdin.flush()
    return Session(process)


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
