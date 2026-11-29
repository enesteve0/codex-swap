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


def window_text(window: Window | None, now_ms: float | None = None) -> str:
    """One usage window as whole-percent use plus its reset, or "Not reported"."""
    if window is None or not _finite(window.used_percent):
        return "Not reported"
    # Math.round rounds halves up; Python's round() would round 12.5 down to 12.
    text = f"{math.floor(window.used_percent + 0.5)}% used"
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
