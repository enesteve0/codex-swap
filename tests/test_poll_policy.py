"""Poll cadence: Claude Swap's numbers on Codex's five-hour and weekly windows."""
from __future__ import annotations

import pytest

from codex_swap import poll_policy as pp
from codex_swap.model import Quota, Window

NOW = 1_800_000_000.0
FAR_MS = (NOW + 3 * 86400) * 1000  # A reset far enough away not to bind.


def quota(five: float | None = None, week: float | None = None, *, five_reset_ms: float | None = FAR_MS,
          week_reset_ms: float | None = FAR_MS) -> Quota:
    return Quota(observed_at=NOW * 1000, five_hour=None if five is None else Window(five, five_reset_ms),
                 weekly=None if week is None else Window(week, week_reset_ms))


def plan(prev: Quota | None, new: Quota | None, *, base: float | None = None, active: bool = False,
         recent_429: bool = False, threshold: float = 90.0, weekly: float | None = None, rng: float = 0.5) -> tuple[float, float]:
    return pp.plan_after_fetch(prev_interval_s=base, prev_quota=prev, new_quota=new, is_active=active,
                               threshold=threshold, weekly_threshold=weekly, recent_429=recent_429, now=NOW,
                               rng=lambda: rng)


def test_the_numbers_match_claude_swap() -> None:
    assert (pp.SERVE_TTL_S, pp.MIN_INTERVAL_S, pp.URGENT_INTERVAL_S) == (180.0, 180.0, 60.0)
    assert (pp.ACTIVE_MAX_INTERVAL_S, pp.CANDIDATE_DEFAULT_INTERVAL_S, pp.CANDIDATE_MAX_INTERVAL_S) == (300.0, 300.0, 600.0)
    assert (pp.EXHAUSTED_INTERVAL_S, pp.MOVEMENT_DELTA_PCT, pp.JITTER_FRAC) == (600.0, 1.0, 0.1)
    assert (pp.POST_429_MIN_INTERVAL_S, pp.POST_429_BACKOFF_MULT, pp.POST_429_MAX_INTERVAL_S) == (360.0, 1.5, 1800.0)
    assert (pp.RECENT_429_WINDOW_S, pp.EDGE_BACKOFF_S, pp.ESCALATION_MARGIN_PCT, pp.RESET_SLACK_S) == (3600.0, 300.0, 15.0, 60.0)


def test_an_unknown_reading_uses_the_default_cadence() -> None:
    assert plan(None, quota(10, 10)) == (NOW + 300, 300.0)  # Others start at 300 s.
    assert plan(None, quota(10, 10), active=True) == (NOW + 180, 180.0)
    assert plan(quota(10, 10), Quota(observed_at=0), base=600) == (NOW + 300, 300.0)


def test_movement_halves_down_to_the_floor() -> None:
    assert plan(quota(30, 20), quota(31, 20), base=600)[1] == 300.0
    assert plan(quota(10, 20), quota(10, 21), base=300)[1] == 180.0  # 150 is below the floor.
    assert plan(quota(30, 20), quota(30.5, 20), base=600)[1] == 600.0  # Under 1 pt is no movement.
    assert plan(quota(10, 20), quota(15, 20), base=600)[1] == 600.0  # Only the binding (fullest) window counts.


def test_no_movement_backs_off_by_half_again_up_to_each_ceiling() -> None:
    assert [plan(quota(10, 20), quota(10, 20), base=b)[1] for b in (300, 450, 600)] == [450.0, 600.0, 600.0]
    assert [plan(quota(10, 20), quota(10, 20), base=b, active=True)[1] for b in (180, 270)] == [270.0, 300.0]


def test_urgent_cadence_for_the_active_account_rising_toward_its_line() -> None:
    assert plan(quota(70, 20), quota(76, 20), base=180, active=True)[1] == 60.0  # 76 >= 90 - 15, rose 6.
    assert plan(quota(70, 20), quota(74, 20), base=180, active=True)[1] == 180.0  # Rising, not in the band yet.
    assert plan(quota(70, 20), quota(76, 20), base=180)[1] == 180.0  # Only the active account.
    assert plan(quota(80, 20), quota(76, 20), base=180, active=True)[1] == 180.0  # Falling into the band.
    assert plan(quota(70, 20), quota(76, 20), base=180, active=True, recent_429=True)[1] == 360.0
    # The weekly window is judged against its own line when one is set.
    assert plan(quota(10, 70), quota(10, 78), base=180, active=True, weekly=95.0)[1] == 180.0
    assert plan(quota(10, 70), quota(10, 81), base=180, active=True, weekly=95.0)[1] == 60.0
    # Per window: the five-hour window closing on its line under a fuller, flat weekly window.
    assert plan(quota(70, 95), quota(76, 95), base=180, active=True)[1] == 60.0
    assert pp.rising_in_band(quota(70, 20), quota(76, 20), 90.0)


def test_urgent_snaps_straight_back_to_the_floor_when_movement_stops() -> None:
    assert plan(quota(76, 20), quota(76, 20), base=60, active=True)[1] == 180.0


def test_after_a_429_the_floor_is_360_and_grows_by_half_up_to_1800() -> None:
    assert plan(quota(10, 20), quota(10, 20), base=180, recent_429=True)[1] == 360.0
    assert plan(quota(10, 20), quota(10, 20), base=360, recent_429=True)[1] == 540.0
    assert plan(quota(10, 20), quota(10, 20), base=1500, recent_429=True)[1] == 1800.0


def test_an_exhausted_account_keeps_a_ten_minute_poll() -> None:
    assert plan(quota(100, 40), quota(100, 40), base=180) == (NOW + 600, 600.0)
    # Polled no later than the reset that frees it, plus slack.
    reset_ms = (NOW + 200) * 1000
    assert plan(quota(100, 40), quota(100, 40, five_reset_ms=reset_ms), base=180) == (NOW + 260, 600.0)


def test_jitter_is_ten_percent_either_way() -> None:
    assert plan(None, quota(10, 10), rng=0.0)[0] == pytest.approx(NOW + 270)
    assert plan(None, quota(10, 10), rng=0.999999)[0] == pytest.approx(NOW + 330, abs=0.01)


def test_never_later_than_the_next_reset_plus_a_minute() -> None:
    soon_ms = (NOW + 100) * 1000  # Milliseconds in the reading, seconds in the plan.
    assert plan(None, quota(10, 10, five_reset_ms=soon_ms)) == (NOW + 160, 300.0)
    past_ms = (NOW - 100) * 1000  # A reset already passed does not pull the poll earlier.
    assert plan(None, quota(10, 10, five_reset_ms=past_ms, week_reset_ms=None)) == (NOW + 300, 300.0)


def test_window_helpers() -> None:
    reading = quota(30, 100, five_reset_ms=(NOW + 50) * 1000, week_reset_ms=(NOW + 900) * 1000)
    assert pp.relevant_windows(reading) == [("5h", 30.0, NOW + 50), ("7d", 100.0, NOW + 900)]
    assert (pp.account_headroom(reading), pp.binding_pct(reading)) == (0.0, 100.0)
    assert pp.limiting_reset_ts(reading) == NOW + 900
    assert pp.earliest_future_reset_ts(reading, NOW) == NOW + 50
    assert pp.account_headroom(Quota(observed_at=0)) is None and pp.relevant_windows(None) == []
    assert [pp.window_line(label, 90.0, 95.0) for label in ("5h", "7d")] == [90.0, 95.0]
    assert pp.window_line("7d", 90.0, None) == 90.0
