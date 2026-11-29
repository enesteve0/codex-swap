"""Cadence policy for the read-only usage endpoint: every number in one place.

Ported from Claude Swap's poll_policy.py (realiti4/claude-swap, MIT), whose numbers were measured
against Anthropic's usage endpoint: a budget of about 28-30 requests per trailing hour per
identity, where capacity returns only as old requests age out. The Codex endpoint
(``/wham/usage``) publishes no budget, so Codex Swap keeps the same conservative shape: an average
of at most about one request per account every three minutes, adaptive backoff when a workspace
is idle, and congestion control after a 429.

Plans computed here are stored per account in the usage store (``nextPollAt``/``pollIntervalS``)
by whichever process fetched, so every surface (the dashboard, ``list``, the auto-switch engine)
inherits the same cadence however often it repaints. Times are seconds since the epoch.

Codex reports two windows per account: the five-hour window ("5h") and the weekly window ("7d").
Claude Swap's per-model scoped windows and header-probe pauses have no Codex equivalent.
"""
from __future__ import annotations

import random
from collections.abc import Callable

from .model import Quota

FIVE_HOUR_LABEL = "5h"
WEEKLY_LABEL = "7d"

# Freshness floor shared by every collector: an entry younger than this is served from the store
# without a request, so one account is never asked more than once per SERVE_TTL_S however many
# surfaces are open.
SERVE_TTL_S = 180.0

# Normal cadence floor: movement can halve an interval down to this, never below.
MIN_INTERVAL_S = 180.0

# Urgent mode: the active account, with a window that rose this poll to within
# ESCALATION_MARGIN_PCT of its own switch line (burning toward a limit). Bounded by construction:
# the line is crossed (the engine switches away) or the rise stops (the next poll decays back).
URGENT_INTERVAL_S = 60.0

# Decay ceilings for an account whose usage is not moving: the active account stays reasonably
# fresh, an idle alternate drifts out to ten minutes.
ACTIVE_MAX_INTERVAL_S = 300.0
CANDIDATE_DEFAULT_INTERVAL_S = 300.0
CANDIDATE_MAX_INTERVAL_S = 600.0

# An exhausted account keeps a slow poll rather than sleeping until its reported reset: a quota
# grant can make it usable earlier, and its status must not age into "unknown" meanwhile.
EXHAUSTED_INTERVAL_S = 600.0

# The binding window moved at least this much between polls: the account is in use somewhere,
# so tighten; an unmoved one backs off toward its ceiling.
MOVEMENT_DELTA_PCT = 1.0

# ±fraction applied to each scheduled interval so independent processes drift apart.
JITTER_FRAC = 0.1

# After a 429 with "Retry-After: 0" (a saturated budget), probe at most every five minutes.
EDGE_BACKOFF_S = 300.0
# While a 429 was seen within this window, floor the cadence here so freed capacity accumulates.
POST_429_MIN_INTERVAL_S = 360.0
RECENT_429_WINDOW_S = 3600.0
# While 429s recur, each successful poll grows the interval by this factor up to the wider
# ceiling, so several machines polling one account converge on a combined rate that fits.
POST_429_BACKOFF_MULT = 1.5
POST_429_MAX_INTERVAL_S = 1800.0

# The active account's windows within this margin of their switch line put the engine on alert,
# and drive urgent cadence.
ESCALATION_MARGIN_PCT = 15.0

# Never schedule a poll later than a known window reset (plus slack): the stored reading is
# obsolete the moment the window rolls over.
RESET_SLACK_S = 60.0


Window = tuple[str, float, float | None]  # (label, used percent, reset time in seconds or None)


def relevant_windows(quota: Quota | None) -> list[Window]:
    """Every window that gates the account, as ``(label, pct, reset_ts)``; a missing one is skipped."""
    if quota is None:
        return []
    windows: list[Window] = []
    for label, window in ((FIVE_HOUR_LABEL, quota.five_hour), (WEEKLY_LABEL, quota.weekly)):
        if window is not None:
            reset = window.reset_at_ms / 1000 if window.reset_at_ms is not None else None
            windows.append((label, float(window.used_percent), reset))
    return windows


def account_headroom(quota: Quota | None) -> float | None:
    """Percent left in the binding (fullest) window; ``<= 0`` is at a limit, None is unknown."""
    pcts = [pct for _, pct, _ in relevant_windows(quota)]
    return 100.0 - max(pcts) if pcts else None


def binding_pct(quota: Quota | None) -> float | None:
    headroom = account_headroom(quota)
    return None if headroom is None else 100.0 - headroom


def window_line(label: str, threshold: float, weekly_threshold: float | None) -> float:
    """The switch line of one window (Claude Swap's lines.window_line): ``weekly_threshold`` for the
    weekly window when set, ``threshold`` otherwise."""
    if weekly_threshold is None or label == FIVE_HOUR_LABEL:
        return threshold
    return weekly_threshold


def limiting_reset_ts(quota: Quota | None) -> float | None:
    """When the last of the windows at or over 100% resets (the account is usable again)."""
    resets = [reset for _, pct, reset in relevant_windows(quota) if pct >= 100.0 and reset is not None]
    return max(resets) if resets else None


def earliest_future_reset_ts(quota: Quota | None, now: float) -> float | None:
    """The next window reset after ``now``, whatever the window's use."""
    resets = [reset for _, _, reset in relevant_windows(quota) if reset is not None and reset > now]
    return min(resets) if resets else None


def rising_in_band(prev: Quota | None, new: Quota | None, threshold: float,
                   weekly_threshold: float | None = None) -> bool:
    """The urgent-cadence trigger: some window rose by at least MOVEMENT_DELTA_PCT since the last
    poll and now sits within ESCALATION_MARGIN_PCT of its own line. Judged per window, rising only:
    the five-hour window can be closing on its line under a flat, fuller weekly window, and a
    window that dropped into the band just rolled over."""
    before = {label: pct for label, pct, _ in relevant_windows(prev)}
    return any(
        label in before and pct - before[label] >= MOVEMENT_DELTA_PCT
        and pct >= window_line(label, threshold, weekly_threshold) - ESCALATION_MARGIN_PCT
        for label, pct, _ in relevant_windows(new)
    )


def plan_after_fetch(*, prev_interval_s: float | None, prev_quota: Quota | None, new_quota: Quota | None,
                     is_active: bool, threshold: float, recent_429: bool, now: float,
                     weekly_threshold: float | None = None,
                     rng: Callable[[], float] = random.random) -> tuple[float, float]:
    """``(next_poll_at, interval_s)`` for an account just read successfully.

    Movement of the binding window (at least MOVEMENT_DELTA_PCT) halves the interval, floored at
    MIN_INTERVAL_S, or drops it to URGENT_INTERVAL_S for the active account rising into its band.
    No movement backs off ×1.5 toward the account's ceiling; an unknown reading uses the default.
    A recent 429 floors the cadence at POST_429_MIN_INTERVAL_S and grows it ×1.5 up to
    POST_429_MAX_INTERVAL_S (no urgent mode then). An exhausted account polls every
    EXHAUSTED_INTERVAL_S. The time gets ±JITTER_FRAC and is never later than the next window reset
    plus RESET_SLACK_S.
    """
    default = MIN_INTERVAL_S if is_active else CANDIDATE_DEFAULT_INTERVAL_S
    ceiling = ACTIVE_MAX_INTERVAL_S if is_active else CANDIDATE_MAX_INTERVAL_S
    base = prev_interval_s or default
    prev_pct, new_pct = binding_pct(prev_quota), binding_pct(new_quota)
    if prev_pct is None or new_pct is None:
        interval = default
    elif abs(new_pct - prev_pct) >= MOVEMENT_DELTA_PCT:
        interval = max(MIN_INTERVAL_S, base / 2)
    else:
        # Floored, so a sub-floor base (urgent mode's 60 s) snaps straight back to the normal cadence.
        interval = min(ceiling, max(MIN_INTERVAL_S, base * 1.5))
    if is_active and not recent_429 and rising_in_band(prev_quota, new_quota, threshold, weekly_threshold):
        interval = URGENT_INTERVAL_S
    if recent_429:
        increased = max(base * POST_429_BACKOFF_MULT, POST_429_MIN_INTERVAL_S)
        interval = min(POST_429_MAX_INTERVAL_S, max(interval, increased))

    headroom = account_headroom(new_quota)
    exhausted = headroom is not None and headroom <= 0
    if exhausted:
        interval = max(interval, EXHAUSTED_INTERVAL_S)

    next_poll = now + interval * (1.0 + JITTER_FRAC * (2.0 * rng() - 1.0))
    reset_ts = limiting_reset_ts(new_quota) if exhausted else earliest_future_reset_ts(new_quota, now)
    if reset_ts is not None and reset_ts > now:
        next_poll = min(next_poll, reset_ts + RESET_SLACK_S)
    return next_poll, interval
