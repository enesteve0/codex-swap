"""Console styling for the command line: one warm accent, dim secondary text, bold for structure.

Ported from Claude Swap's printer.py (realiti4/claude-swap, MIT). Plain text when colors are off:
``NO_COLOR`` is set, stdout is not a terminal, or ``TERM=dumb``; ``FORCE_COLOR`` turns them on.
The palette follows ``ui.theme`` (dark or light). Claude Swap resolves ``auto`` by asking the
terminal for its background before each command; Codex Swap's CLI does not ask, and ``auto``
uses the dark palette (the dashboard still asks; see docs/PYTHON-PORT.md).
"""
from __future__ import annotations

import os
import sys

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"

_PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "accent": "\033[38;5;173m",  # warm salmon/terracotta (xterm 173)
        "muted": "\033[38;5;250m",  # soft gray: readable, quieter than normal
        "red": "\033[31m",
        "yellow": "\033[33m",
    },
    "light": {
        "accent": "\033[38;2;149;76;42m",  # #954c2a burnt sienna
        "muted": "\033[38;2;99;93;85m",  # #635d55
        "red": "\033[38;2;173;49;40m",  # #ad3128
        "yellow": "\033[38;2;121;89;17m",  # #795911 deep ochre
    },
}

_colors_enabled: bool | None = None  # Decided on first use.
_theme = "dark"


def set_theme(name: str) -> None:
    """Select the palette; anything but ``light`` (``auto`` included) is dark."""
    global _theme
    _theme = name if name in _PALETTES else "dark"


def reset() -> None:
    """Forget the color decision and theme (tests; each CLI run starts fresh)."""
    global _colors_enabled, _theme
    _colors_enabled = None
    _theme = "dark"


def _pal(name: str) -> str:
    return _PALETTES[_theme][name]


def _enable_windows_vt() -> bool:
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return True
    except Exception:  # noqa: BLE001 - a console without VT support prints plain text
        return False


def _detect_color_support() -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("FORCE_COLOR") is not None:
        return True
    try:
        if not sys.stdout.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if sys.platform == "win32":
        return _enable_windows_vt()
    return os.environ.get("TERM", "") != "dumb"


def colors_enabled() -> bool:
    global _colors_enabled
    if _colors_enabled is None:
        _colors_enabled = _detect_color_support()
    return _colors_enabled


def force_utf8_output() -> None:
    """Make stdout and stderr encode UTF-8 so the tree glyphs never crash a legacy console."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _style(text: str, *codes: str) -> str:
    if not colors_enabled():
        return text
    return f"{''.join(codes)}{text}{_RESET}"


def accent(text: str) -> str:
    return _style(text, _pal("accent"))


def muted(text: str) -> str:
    return _style(text, _pal("muted"))


def dimmed(text: str) -> str:
    return _style(text, _DIM)


def bolded(text: str) -> str:
    return _style(text, _BOLD)


def bold_accent(text: str) -> str:
    return _style(text, _BOLD, _pal("accent"))


def yellowed(text: str) -> str:
    return _style(text, _pal("yellow"))


def error(message: str) -> None:
    """An error line (red) on stderr."""
    print(_style(message, _pal("red")), file=sys.stderr)


def warning(message: str, *, file: object = None) -> None:
    """A warning line (yellow), on stdout unless ``file`` says otherwise."""
    print(_style(message, _pal("yellow")), file=file)  # type: ignore[arg-type]


def abbreviate_path(path: str) -> str:
    """Replace the home directory prefix with ~."""
    home = os.path.expanduser("~")
    if path.startswith(home):
        return "~" + path[len(home):]
    return path
