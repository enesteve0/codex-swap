"""The System theme's light or dark guess: ask the terminal for its background before Textual starts.

A port of Claude Swap's appearance.py (realiti4/claude-swap, MIT). The probe writes OSC 11 (the
background color query) followed by DA1 (primary device attributes). Terminals answer in order and
nearly all answer DA1, so its reply marks the end of any OSC 11 reply, and a terminal without OSC 11
answers at once instead of costing the one-second timeout. Pending input is discarded afterwards, so
a late reply never reaches the dashboard or the sign-in prompt as keystrokes.

The query must run while this process owns the terminal in cooked mode, before Textual's driver
starts. Windows, TERM=dumb or linux, tmux, GNU screen, a pipe and any failure give no answer, which
the dashboard treats as dark. The answer is cached for the process, including the sign-in relaunches.
"""
from __future__ import annotations

import os
import re
import sys
import time
from typing import Callable, Literal, Mapping

Background = Literal["light", "dark"]

QUERY = b"\x1b]11;?\x07" + b"\x1b[c"  # OSC 11 (BEL-terminated), then DA1 as the ordered end marker
TIMEOUT_S = 1.0
MAX_REPLY = 256
# The full ESC ] 11 ; opener is required so echoed or interleaved input is not taken for a reply.
_RGB = re.compile(rb"\x1b\]11;rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)(?:\x07|\x1b\\)")
_HEX = re.compile(rb"\x1b\]11;#([0-9a-fA-F]{6})(?:\x07|\x1b\\)")
# A DA1 reply is CSI ? Ps c; requiring the ? keeps an echoed query (CSI c) from looking like one.
_DA1_REPLY = re.compile(rb"(?:\x1b\[|\x9b)\?[0-9;:]*c")

_UNSET = object()
_detected: object = _UNSET


def classify(reply: bytes) -> Background | None:
    """Light or dark from an OSC 11 reply by perceived luminance, or None when the reply has no color."""
    match = _RGB.search(reply)
    if match:
        red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in match.groups())
    elif match := _HEX.search(reply):
        digits = match.group(1)
        red, green, blue = (int(digits[i:i + 2], 16) / 255 for i in (0, 2, 4))
    else:
        return None
    luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue
    return "light" if luminance > 0.5 else "dark"


def should_probe(environ: Mapping[str, str], os_name: str, interactive: bool) -> bool:
    """False where the query cannot be answered or passed through: Windows, dumb and Linux consoles,
    tmux, GNU screen, or input and output that are not both a terminal."""
    if os_name == "nt" or not interactive:
        return False
    if environ.get("TERM") in ("dumb", "linux"):
        return False
    return not (environ.get("TMUX") or environ.get("STY"))


def read_reply(write: Callable[[bytes], None], read: Callable[[float], bytes], *, timeout: float = TIMEOUT_S,
               clock: Callable[[], float] = time.monotonic) -> bytes:
    """Send the query, then collect the reply until the DA1 answer, the timeout, silence or MAX_REPLY bytes.

    `read(seconds)` returns what arrives within that wait, or b"" when nothing does.
    """
    write(QUERY)
    deadline = clock() + timeout
    reply = b""
    while len(reply) < MAX_REPLY:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        chunk = read(remaining)
        if not chunk:
            break
        reply += chunk
        # Stop at the DA1 answer, not the color: it proves no reply bytes are still in flight.
        if _DA1_REPLY.search(reply):
            break
    return reply


def _os_name() -> str:
    """os.name, as a seam so tests of the probe run the same on Windows."""
    return os.name


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (ValueError, OSError):  # A closed stream.
        return False


def _ask_terminal() -> bytes | None:
    """The terminal's raw reply, read in cbreak mode; the old mode is restored and stale input dropped."""
    try:
        import select
        import termios
        import tty
    except ImportError:
        return None
    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
    except (termios.error, OSError, ValueError):
        return None

    def write(data: bytes) -> None:
        sys.stdout.write(data.decode("latin-1"))
        sys.stdout.flush()

    def read(seconds: float) -> bytes:
        ready, _, _ = select.select([fd], [], [], max(0.0, seconds))
        return os.read(fd, 64) if ready else b""

    try:
        # TCSANOW: draining output first can block under flow control, and nothing is pending.
        tty.setcbreak(fd, termios.TCSANOW)
        return read_reply(write, read)
    except (termios.error, OSError, ValueError):
        return None
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
            # Drop a late reply so it never reaches the dashboard as keystrokes.
            termios.tcflush(fd, termios.TCIFLUSH)
        except (termios.error, OSError):
            pass


def probe() -> Background | None:
    """Ask the terminal once per process; later calls return the first answer without asking again."""
    global _detected
    if _detected is _UNSET:
        reply = _ask_terminal() if should_probe(os.environ, _os_name(), _interactive()) else None
        _detected = classify(reply) if reply else None
    return _detected  # type: ignore[return-value]
