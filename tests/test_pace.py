"""Weekly pace: expected share of the window, the ahead marker, and the projections."""
from __future__ import annotations

import pytest

from codex_swap import pace
from codex_swap.model import Quota, Window

DAY = 86400.0
NOW = 1_800_000_000.0


def weekly(used: float, elapsed_days: float, *, length: float | None = None) -> Window:
    """A weekly window ``elapsed_days`` into its cycle at NOW."""
    period = length or 7 * DAY
    return Window(used, (NOW + period - elapsed_days * DAY) * 1000, length)


def test_expected_is_the_elapsed_share_and_ahead_needs_fifteen_points() -> None:
    result = pace.compute_pace(weekly(40, 1.4), fetched_at=NOW)
    assert result is not None
    assert result.expected_pct == pytest.approx(20.0) and result.actual_pct == 40.0
    assert result.elapsed_s == pytest.approx(1.4 * DAY) and result.period_s == 7 * DAY and result.ahead
    assert not pace.compute_pace(weekly(34.9, 1.4), fetched_at=NOW).ahead  # type: ignore[union-attr]
    assert pace.compute_pace(weekly(35, 1.4), fetched_at=NOW).ahead  # type: ignore[union-attr]


def test_hidden_for_a_day_after_a_reset() -> None:
    assert pace.compute_pace(weekly(90, 0.99), fetched_at=NOW) is None
    assert pace.compute_pace(weekly(90, 1.0), fetched_at=NOW) is not None


def test_the_reported_length_sets_the_period_and_a_passed_reset_rolls_forward() -> None:
    result = pace.compute_pace(weekly(50, 5, length=10 * DAY), fetched_at=NOW)
    assert result is not None and result.period_s == 10 * DAY and result.expected_pct == pytest.approx(50.0)
    stale = Window(30, (NOW - 2 * 7 * DAY + 3 * DAY) * 1000)  # Two cycles old: still four days in.
    assert pace.compute_pace(stale, fetched_at=NOW).elapsed_s == pytest.approx(4 * DAY)  # type: ignore[union-attr]


def test_measured_at_the_readings_own_time() -> None:
    reading = Quota(observed_at=(NOW - DAY) * 1000, weekly=weekly(40, 3))
    result = pace.weekly_pace(reading)
    assert result is not None and result.elapsed_s == pytest.approx(2 * DAY)
    assert pace.weekly_pace(Quota(observed_at=NOW * 1000, five_hour=Window(99, NOW * 1000))) is None
    assert pace.weekly_pace(None) is None
    assert pace.compute_pace(Window(40), fetched_at=NOW) is None  # No reset reported.
    assert pace.compute_pace(weekly(40, 3), fetched_at=None) is None


def test_straight_line_projection_and_will_last() -> None:
    result = pace.compute_pace(weekly(50, 2), fetched_at=NOW)
    assert result is not None
    assert pace.projected_exhaustion_ts(result, fetched_at=NOW) == pytest.approx(NOW + 2 * DAY)
    assert pace.will_last_to_reset(result) is False
    slow = pace.compute_pace(weekly(10, 3.5), fetched_at=NOW)
    assert slow is not None and pace.will_last_to_reset(slow) is True and not slow.ahead
    on_schedule = pace.compute_pace(weekly(50, 3.5), fetched_at=NOW)
    assert on_schedule is not None and pace.will_last_to_reset(on_schedule) is True
    idle = pace.compute_pace(weekly(0, 3), fetched_at=NOW)
    assert idle is not None and pace.will_last_to_reset(idle) is True
    assert pace.projected_exhaustion_ts(idle, fetched_at=NOW) is None
    full = pace.compute_pace(weekly(100, 3), fetched_at=NOW)
    assert full is not None and pace.projected_exhaustion_ts(full, fetched_at=NOW) == NOW
