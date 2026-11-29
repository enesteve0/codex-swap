"""Weekly usage pace: is an account using its weekly window faster than the week is passing?

Ported from Claude Swap's pace.py (realiti4/claude-swap, MIT). A weekly window is "ahead of pace"
when its use is at least AHEAD_THRESHOLD_PCT points above the share of the window that has
elapsed, for example 40% used 20% of the way through the week. The five-hour window is excluded:
it resets too fast for pace to mean anything. Pure functions of a stored reading: elapsed time is
measured at the reading's own observation time, so a reading served stale is judged against the
clock it was taken at. The window's period is the length the workspace reported, else seven days.
"""
from __future__ import annotations

from dataclasses import dataclass

from .model import Quota, Window

WEEKLY_PERIOD_S = 7 * 86400.0
# Right after a reset almost any use reads as far ahead (expected is near zero), so the marker
# stays hidden for this long.
SUPPRESS_AFTER_RESET_S = 24 * 3600.0
# Below this gap "ahead" is ordinary variance.
AHEAD_THRESHOLD_PCT = 15.0


@dataclass(frozen=True)
class PaceResult:
    """One weekly window's pace at the moment its reading was taken."""

    expected_pct: float  # where on-schedule use would be
    actual_pct: float
    elapsed_s: float  # since the window's current cycle started
    period_s: float
    ahead: bool  # actual - expected >= AHEAD_THRESHOLD_PCT


def compute_pace(window: Window | None, *, fetched_at: float | None, period_s: float | None = None,
                 suppress_after_reset_s: float = SUPPRESS_AFTER_RESET_S,
                 ahead_threshold_pct: float = AHEAD_THRESHOLD_PCT) -> PaceResult | None:
    """Pace for one weekly window (``fetched_at`` in seconds), or None when it is not computable or
    within ``suppress_after_reset_s`` of a reset.

    The window reports its next reset, not its start: the start is that reset rolled back by whole
    periods to at or before ``fetched_at``, which also holds for a reset that has already passed.
    """
    if window is None or fetched_at is None or window.reset_at_ms is None:
        return None
    period = period_s or window.length_seconds or WEEKLY_PERIOD_S
    if period <= 0:
        return None
    remaining = (window.reset_at_ms / 1000 - fetched_at) % period
    elapsed = 0.0 if remaining == 0 else period - remaining
    if elapsed < suppress_after_reset_s:
        return None
    expected = min(100.0, elapsed / period * 100.0)
    actual = float(window.used_percent)
    return PaceResult(expected_pct=expected, actual_pct=actual, elapsed_s=elapsed, period_s=period,
                      ahead=actual - expected >= ahead_threshold_pct)


def weekly_pace(quota: Quota | None) -> PaceResult | None:
    """Pace of a reading's weekly window, measured when the reading was taken."""
    if quota is None:
        return None
    return compute_pace(quota.weekly, fetched_at=quota.observed_at / 1000)


def projected_exhaustion_ts(pace: PaceResult, *, fetched_at: float) -> float | None:
    """Straight-line projection of when use reaches 100% (seconds), or None without a measurable
    rate. Wide error bars against bursty use: for JSON output, not for the screen."""
    if pace.elapsed_s <= 0 or pace.actual_pct <= 0:
        return None
    rate = pace.actual_pct / pace.elapsed_s
    remaining = 100.0 - pace.actual_pct
    if remaining <= 0:
        return fetched_at
    return fetched_at + remaining / rate


def will_last_to_reset(pace: PaceResult) -> bool | None:
    """Whether use stays at or under 100% through the reset at the current rate; None without a
    rate. At a constant rate this is False exactly when use is above expected at all: the
    sensitive signal for scripts, where the screen's marker adds the threshold."""
    if pace.actual_pct <= 0:
        return True
    if pace.elapsed_s <= 0:
        return None
    rate = pace.actual_pct / pace.elapsed_s
    return pace.actual_pct + rate * (pace.period_s - pace.elapsed_s) <= 100.0
