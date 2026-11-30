"""A recording stand-in for launchd (`launchctl`), `sfltool` and `ps`, for launch_agent.RUNNER.

launchctl addresses the user's real login session (`gui/<uid>`) whatever HOME says, so no test may
start it: conftest installs a FakeLaunchd that refuses every change in each test, and the tests of the
service layer install one of their own that simulates a job (loaded, running, its pid). The outputs
follow launchctl's shapes: `print` nests sub-dictionaries one tab deeper, which repeat keys such as
`state`; `print-disabled` lists `"label" => disabled`.
"""
from __future__ import annotations

import subprocess
from collections.abc import Sequence

CHANGES = ("bootstrap", "bootout", "kickstart", "enable", "disable")


def _done(argv: Sequence[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


class FakeLaunchd:
    """One simulated job. ``allow_changes`` False (conftest's default) makes any change an error."""

    def __init__(self, *, allow_changes: bool = True, label: str = "com.codexswap.menubar") -> None:
        self.allow_changes = allow_changes
        self.label = label
        self.calls: list[list[str]] = []
        self.timeouts: list[float | None] = []
        self.loaded = False
        self.pid: int | None = None
        self.state: str | None = None
        self.disabled = False
        self.disabled_spelling = "disabled"
        self.btm = ""
        self.btm_returncode = 0
        self.btm_error: BaseException | None = None
        self.etime: dict[int, str] = {}
        self.ps_error: BaseException | None = None
        self.failures: dict[str, tuple[int, str]] = {}
        self.unload_lag = 0  # how many `print` calls a bootout leaves the job loaded for
        self._pending_unload = 0
        self.spawn_on_bootstrap = True
        self.next_pid = 4242
        self.bootstrapped: list[str] = []
        self.violations: list[list[str]] = []

    # State helpers for tests

    def running(self, pid: int = 4242, state: str = "running") -> "FakeLaunchd":
        self.loaded, self.pid, self.state = True, pid, state
        return self

    def stopped(self) -> "FakeLaunchd":
        self.loaded, self.pid, self.state = True, None, "not running"
        return self

    def verbs(self) -> list[str]:
        """The launchctl calls as `verb [flags]` strings, without their targets."""
        out = []
        for argv in self.calls:
            if argv[0] == "launchctl":
                out.append(" ".join(part for part in argv[1:] if not part.startswith(("gui/", "/"))))
            else:
                out.append(argv[0])
        return out

    def changes(self) -> list[list[str]]:
        return [argv for argv in self.calls if argv[0] == "launchctl" and argv[1] in CHANGES]

    # The runner

    def __call__(self, argv: Sequence[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        self.timeouts.append(timeout)
        program = argv[0]
        if program == "launchctl":
            return self._launchctl(argv)
        if program == "sfltool":
            if self.btm_error is not None:
                raise self.btm_error
            return _done(argv, self.btm_returncode, self.btm if self.btm_returncode == 0 else "")
        if program == "ps":
            if self.ps_error is not None:
                raise self.ps_error
            pid = int(argv[2])
            if pid in self.etime:
                return _done(argv, 0, f"{self.etime[pid]}\n")
            return _done(argv, 1)
        raise AssertionError(f"unexpected command in a fake launchd: {argv}")

    def _launchctl(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        verb = argv[1]
        if verb in CHANGES and not self.allow_changes:
            self.violations.append(argv)
            raise AssertionError(f"a test reached `launchctl {verb}` without a fake launchd of its own")
        if verb in self.failures:
            code, message = self.failures[verb]
            return _done(argv, code, "", message)
        target = argv[-1]
        if verb == "print":
            if not self.loaded:
                return _done(argv, 113, "", f'Could not find service "{self.label}" in domain for user gui: 501\n')
            # A nested dictionary first, repeating `state` and `pid` one tab deeper, then the job's own.
            text = [f"gui/501/{self.label} = {{", "\tactive count = 1", "\tendpoints = {", "\t\tstate = waiting",
                    "\t\tpid = 1", "\t}", f"\tpath = /fixture/{self.label}.plist", ""]
            if self.pid is not None:
                text.insert(7, f"\tpid = {self.pid}")
            if self.state is not None:  # launchctl names the state; None leaves it out
                text.insert(7, f"\tstate = {self.state}")
            text += ["\tenvironment = {", "\t\tpid = 1", "\t}", "}"]
            if self._pending_unload > 0:
                self._pending_unload -= 1
                if self._pending_unload == 0:
                    self.loaded, self.pid, self.state = False, None, None
            return _done(argv, 0, "\n".join(text) + "\n")
        if verb == "print-disabled":
            lines = ["disabled services = {", '\t"com.apple.example" => enabled']
            if self.disabled:
                lines.append(f'\t"{self.label}" => {self.disabled_spelling}')
            lines += ["}", "login item associations = {", "}"]
            return _done(argv, 0, "\n".join(lines) + "\n")
        if verb == "bootstrap":
            if self.loaded:
                return _done(argv, 5, "", "Bootstrap failed: 5: Input/output error\n")
            self.bootstrapped.append(target)
            self.loaded, self.state = True, "not running"
            if self.spawn_on_bootstrap:
                self.pid, self.state = self.next_pid, "running"
            return _done(argv)
        if verb == "bootout":
            if not self.loaded:
                return _done(argv, 3, "", "Boot-out failed: 3: No such process\n")
            if self.unload_lag:
                self._pending_unload = self.unload_lag
            else:
                self.loaded, self.pid, self.state = False, None, None
            return _done(argv)
        if verb == "kickstart":
            if not self.loaded:
                return _done(argv, 113, "", "Could not find service\n")
            if "-k" in argv or self.pid is None:
                self.next_pid += 1
                self.pid, self.state = self.next_pid, "running"
            return _done(argv)
        if verb in ("enable", "disable"):
            self.disabled = verb == "disable"
            return _done(argv)
        raise AssertionError(f"unexpected launchctl verb: {argv}")
