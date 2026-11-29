"""Quota and reset wording shared by the dashboard and `codex-swap list` (ported from the TypeScript dashboard)."""
from __future__ import annotations

import math
import time
from datetime import datetime

from .model import Quota, Window

STALE_MS = 300_000


def _now_ms() -> float:
    return time.time() * 1000


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def reset_text(reset_at_ms: float, now_ms: float | None = None) -> str:
    """Time left until a reset, with the local clock time (or date when a day or more away)."""
    now_ms = _now_ms() if now_ms is None else now_ms
    minutes = math.ceil((reset_at_ms - now_ms) / 60_000)
    if minutes <= 0:
        return "reset time passed"
    days, hours, mins = minutes // 1440, minutes % 1440 // 60, minutes % 60
    left = f"{days}d {hours}h" if days else f"{hours}h {mins}m" if hours else f"{mins}m"
    try:
        at = datetime.fromtimestamp(reset_at_ms / 1000)
    except (OverflowError, OSError, ValueError):
        return f"resets in {left}"
    return f"resets in {left} ({f'{at:%b} {at.day}' if days else f'{at:%H:%M}'})"


def whole_percent(value: float) -> int:
    """Whole-percent use, rounding halves up like the TypeScript Math.round (round() gives 12 for 12.5)."""
    return math.floor(value + 0.5)


def window_text(window: Window | None, now_ms: float | None = None) -> str:
    """One usage window as whole-percent use plus its reset, or "Not reported"."""
    if window is None or not _finite(window.used_percent):
        return "Not reported"
    text = f"{whole_percent(window.used_percent)}% used"
    if window.reset_at_ms and _finite(window.reset_at_ms):
        text += " · " + reset_text(window.reset_at_ms, now_ms)
    return text


def quota_text(quota: Quota | None, now_ms: float | None = None) -> str:
    """Both windows on one line, marked stale when old or kept after a failed refresh."""
    if quota is None or (quota.unavailable and not quota.five_hour and not quota.weekly):
        return "Quota unavailable"
    now_ms = _now_ms() if now_ms is None else now_ms
    stale = quota.unavailable or now_ms - quota.observed_at > STALE_MS
    return (f"5h {window_text(quota.five_hour, now_ms)}   7d {window_text(quota.weekly, now_ms)}"
            f"{'  (stale)' if stale else ''}")


# Dashboard card wording (the compact forms Claude Swap's TUI uses: "resets 2h 13m · 21:50").

def duration_text(seconds: float) -> str:
    """A compact duration: "45s", "12m", "2h 13m", "3d 4h"."""
    whole = int(max(0, seconds))
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m"
    if whole < 86400:
        hours, minutes = divmod(whole // 60, 60)
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(whole // 3600, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def age_text(observed_ms: float, now_ms: float | None = None) -> str:
    """How long ago a reading was taken: "just now", "12m ago", "3h ago", "2d ago"."""
    now_ms = _now_ms() if now_ms is None else now_ms
    seconds = int(max(0, now_ms - observed_ms) // 1000)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def clock_text(at_ms: float, now_ms: float | None = None) -> str | None:
    """The local clock time of a reset: "21:50" on the same day, otherwise "Dec 1 09:30"."""
    now_ms = _now_ms() if now_ms is None else now_ms
    try:
        at, now = datetime.fromtimestamp(at_ms / 1000), datetime.fromtimestamp(now_ms / 1000)
    except (OverflowError, OSError, ValueError):
        return None
    return f"{at:%H:%M}" if at.date() == now.date() else f"{at:%b} {at.day} {at:%H:%M}"


def reset_passed(window: Window | None, now_ms: float | None = None) -> bool:
    """Whether a window's reported reset has come, so its percentage describes a window that has ended."""
    if window is None or not window.reset_at_ms or not _finite(window.reset_at_ms):
        return False
    return window.reset_at_ms <= (_now_ms() if now_ms is None else now_ms)


def reset_parts(window: Window | None, now_ms: float | None = None) -> tuple[str, str] | None:
    """The reset countdown and the same text with the clock, or None when no reset is reported.

    ("resets 2h 13m", "resets 2h 13m · 21:50") before the reset;
    ("reset 3h 5m ago", "reset 3h 5m ago · Nov 26 03:42") once it has passed.
    """
    if window is None or not window.reset_at_ms or not _finite(window.reset_at_ms):
        return None
    now_ms = _now_ms() if now_ms is None else now_ms
    left = (window.reset_at_ms - now_ms) / 1000
    short = f"resets {duration_text(left)}" if left > 0 else f"reset {duration_text(-left)} ago"
    clock = clock_text(window.reset_at_ms, now_ms)
    return short, f"{short} · {clock}" if clock else short


# Command-line wording (Claude Swap's oauth.format_countdown and reset_clock_string, realiti4/claude-swap, MIT)

def countdown_text(seconds: float) -> str:
    """"5d 12h" / "1h 59m" / "45m": the grammar of every countdown `list` and `status` show."""
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def reset_strings(reset_at_ms: float, now_ms: float | None = None) -> tuple[str, str] | None:
    """``(countdown, clock)`` for a window's reset, recomputed at render time; None when unusable."""
    if not _finite(reset_at_ms):
        return None
    now_ms = _now_ms() if now_ms is None else now_ms
    clock = clock_text(reset_at_ms, now_ms)
    if clock is None:
        return None
    return countdown_text((reset_at_ms - now_ms) / 1000), clock
