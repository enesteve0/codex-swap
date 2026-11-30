"""The System theme's terminal background probe: parsing, skip rules, the reply reader and caching.

No test touches a real terminal; the tty reads and writes are injected.
"""
from __future__ import annotations

from typing import Any

import pytest

from codex_swap.tui import appearance, run_dashboard

BEL, ST = b"\x07", b"\x1b\\"
DA1 = b"\x1b[?62;22c"


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(appearance, "_detected", appearance._UNSET)


@pytest.mark.parametrize(("reply", "expected"), [
    (b"\x1b]11;rgb:ffff/ffff/ffff" + BEL, "light"),
    (b"\x1b]11;rgb:0000/0000/0000" + ST, "dark"),
    (b"\x1b]11;rgb:fa/f7/f2" + BEL + DA1, "light"),  # two-digit channels, then the DA1 answer
    (b"\x1b]11;rgb:1414/1414/1414" + BEL, "dark"),
    (b"\x1b]11;#faf7f2" + BEL, "light"),
    (b"\x1b]11;#141414" + ST, "dark"),
    # Green weighs most: pure green is light, pure blue is dark.
    (b"\x1b]11;rgb:0000/ffff/0000" + BEL, "light"),
    (b"\x1b]11;rgb:0000/0000/ffff" + BEL, "dark"),
])
def test_classify_reads_the_background_luminance(reply: bytes, expected: str) -> None:
    assert appearance.classify(reply) == expected


@pytest.mark.parametrize("reply", [
    b"", DA1,                                   # a terminal without OSC 11 answers only DA1
    b"]11;rgb:ffff/ffff/ffff" + BEL,            # no ESC: echoed input, not a reply
    b"\x1b]11;rgb:ffff/ffff/ffff",              # unterminated
    b"\x1b]11;#fff" + BEL,                      # short hex
    b"\x1b]10;rgb:ffff/ffff/ffff" + BEL,        # the foreground, not the background
])
def test_classify_rejects_anything_but_a_complete_background_reply(reply: bytes) -> None:
    assert appearance.classify(reply) is None


@pytest.mark.parametrize(("environ", "os_name", "interactive", "expected"), [
    ({"TERM": "xterm-256color"}, "posix", True, True),
    ({}, "posix", True, True),
    ({"TERM": "dumb"}, "posix", True, False),
    ({"TERM": "linux"}, "posix", True, False),
    ({"TERM": "xterm", "TMUX": "/tmp/tmux-501/default,1,0"}, "posix", True, False),
    ({"TERM": "screen", "STY": "1234.pts-0"}, "posix", True, False),
    ({"TERM": "xterm"}, "nt", True, False),
    ({"TERM": "xterm"}, "posix", False, False),
])
def test_probe_skips_terminals_that_cannot_answer(environ: dict[str, str], os_name: str, interactive: bool,
                                                  expected: bool) -> None:
    assert appearance.should_probe(environ, os_name, interactive) is expected


class FakeTty:
    """Replays reply chunks; b"" stands for a read that times out."""

    def __init__(self, *chunks: bytes) -> None:
        self.chunks = list(chunks)
        self.written = b""
        self.waits: list[float] = []

    def write(self, data: bytes) -> None:
        self.written += data

    def read(self, seconds: float) -> bytes:
        self.waits.append(seconds)
        if not self.chunks:
            raise AssertionError("read again after the reply was complete")
        return self.chunks.pop(0)


def test_reader_sends_osc11_then_da1_and_stops_at_the_da1_answer() -> None:
    tty = FakeTty(b"\x1b]11;rgb:ff", b"ff/ffff/ffff" + BEL + b"\x1b[?6", b"2;22c")
    assert appearance.read_reply(tty.write, tty.read) == b"\x1b]11;rgb:ffff/ffff/ffff" + BEL + DA1
    assert tty.written == b"\x1b]11;?\x07\x1b[c"
    assert not tty.chunks


def test_a_terminal_without_osc11_answers_at_once_through_da1() -> None:
    tty = FakeTty(DA1)
    reply = appearance.read_reply(tty.write, tty.read)
    assert reply == DA1 and appearance.classify(reply) is None
    assert len(tty.waits) == 1


def test_reader_gives_up_at_the_timeout_on_silence_or_at_the_size_cap() -> None:
    clock = iter([0.0, 0.4, 1.2])
    tty = FakeTty(b"\x1b]11;rgb:0000/0000/0000" + BEL, b"never read")
    assert appearance.read_reply(tty.write, tty.read, clock=lambda: next(clock)) == b"\x1b]11;rgb:0000/0000/0000" + BEL
    assert tty.waits == [pytest.approx(0.6)]
    assert appearance.read_reply(FakeTty(b"").write, FakeTty(b"").read) == b""
    noise = FakeTty(*[b"x" * 64] * 4)
    assert len(appearance.read_reply(noise.write, noise.read)) == appearance.MAX_REPLY


def test_probe_asks_once_per_process_and_fails_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []

    def ask() -> bytes:
        asked.append(1)
        return b"\x1b]11;rgb:ffff/ffff/ffff" + BEL + DA1

    monkeypatch.setattr(appearance, "_ask_terminal", ask)
    monkeypatch.setattr(appearance, "_interactive", lambda: True)
    monkeypatch.setattr(appearance, "_os_name", lambda: "posix")  # CI also runs these on Windows.
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("STY", raising=False)
    assert appearance.probe() == "light"
    assert appearance.probe() == "light"
    assert asked == [1]

    monkeypatch.setattr(appearance, "_detected", appearance._UNSET)
    monkeypatch.setattr(appearance, "_ask_terminal", lambda: None)  # a failed or unanswered query
    assert appearance.probe() is None
    monkeypatch.setattr(appearance, "_detected", appearance._UNSET)
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(appearance, "_ask_terminal", ask)
    assert appearance.probe() is None and asked == [1]


class ThemeOnly:
    def __init__(self, theme: str) -> None:
        self.saved = theme

    def theme(self) -> str:
        return self.saved


@pytest.mark.parametrize("theme", ["dark", "light", "auto"])
def test_run_dashboard_probes_once_per_process_whatever_the_theme(monkeypatch: pytest.MonkeyPatch, theme: str) -> None:
    asked: list[int] = []
    launched: list[dict[str, Any]] = []

    def ask() -> bytes:
        asked.append(1)
        return b"\x1b]11;#faf7f2" + BEL + DA1

    def run(app: Any, **kwargs: Any) -> None:
        launched.append({"theme": app.theme_choice, "background": app.background, **kwargs})

    monkeypatch.setattr(appearance, "_ask_terminal", ask)
    monkeypatch.setattr(appearance, "_interactive", lambda: True)
    monkeypatch.setattr(appearance, "_os_name", lambda: "posix")  # CI also runs these on Windows.
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("STY", raising=False)
    monkeypatch.setattr("codex_swap.tui.CodexSwapApp.run", run)
    backend = ThemeOnly(theme)
    run_dashboard(backend)  # type: ignore[arg-type]
    run_dashboard(backend, "home", "Signed in.")  # type: ignore[arg-type]  # the relaunch after sign-in
    # Asked even for dark or light (like Claude Swap), so cycling to auto later in the session works.
    assert len(asked) == 1
    # The mouse is on (Textual's default), as in Claude Swap's app.run().
    assert launched == [{"theme": theme, "background": "light"}] * 2
    backend.saved = "auto"
    run_dashboard(backend)  # type: ignore[arg-type]
    assert launched[-1]["background"] == "light" and len(asked) == 1
