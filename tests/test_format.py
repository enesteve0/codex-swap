"""Quota wording shared by the dashboard and `list` (ported from the TypeScript dashboard helpers)."""
from __future__ import annotations

from datetime import datetime

from codex_swap.format import (age_text, clock_text, duration_text, quota_text, reset_parts, reset_passed,
                               reset_text, whole_percent, window_text)
from codex_swap.model import Quota, Window

MINUTE = 60_000
# Reset times are built from local datetimes so the clock text holds in any timezone.
EVENING = datetime(2026, 11, 29, 21, 50).timestamp() * 1000
DEC_1 = datetime(2026, 12, 1, 9, 30).timestamp() * 1000


def test_reset_text_shows_minutes_hours_and_days_with_the_local_clock_or_date() -> None:
    assert reset_text(EVENING, EVENING - (2 * 60 + 13) * MINUTE) == "resets in 2h 13m (21:50)"
    assert reset_text(EVENING, EVENING - 7 * MINUTE) == "resets in 7m (21:50)"
    assert reset_text(EVENING, EVENING - 60 * MINUTE) == "resets in 1h 0m (21:50)"
    assert reset_text(DEC_1, DEC_1 - (3 * 1440 + 4 * 60 + 5) * MINUTE) == "resets in 3d 4h (Dec 1)"


def test_reset_text_rounds_partial_minutes_up_and_reports_passed_resets() -> None:
    assert reset_text(EVENING, EVENING - 30_000) == "resets in 1m (21:50)"
    assert reset_text(EVENING, EVENING - MINUTE - 1) == "resets in 2m (21:50)"
    assert reset_text(EVENING, EVENING) == "reset time passed"
    assert reset_text(EVENING, EVENING + MINUTE) == "reset time passed"


def test_window_text_uses_whole_percent_rounding_halves_up() -> None:
    assert window_text(Window(12.5)) == "13% used"
    assert window_text(Window(0.5)) == "1% used"
    assert window_text(Window(2.5)) == "3% used"
    assert window_text(Window(12.4)) == "12% used"
    assert window_text(Window(100)) == "100% used"


def test_window_text_marks_missing_or_unusable_windows_not_reported() -> None:
    assert window_text(None) == "Not reported"
    assert window_text(Window(float("nan"))) == "Not reported"
    assert window_text(Window(float("inf"))) == "Not reported"


def test_window_text_adds_the_reset_only_when_one_is_reported() -> None:
    now = EVENING - (2 * 60 + 13) * MINUTE
    assert window_text(Window(42, EVENING), now) == "42% used · resets in 2h 13m (21:50)"
    assert window_text(Window(42, 0), now) == "42% used"
    assert window_text(Window(42, None), now) == "42% used"
    assert window_text(Window(42, float("nan")), now) == "42% used"


def test_quota_text_formats_both_windows_and_marks_stale_readings() -> None:
    now = EVENING - (2 * 60 + 13) * MINUTE
    fresh = Quota(observed_at=now - MINUTE, five_hour=Window(41.6, EVENING), weekly=Window(7))
    assert quota_text(fresh, now) == "5h 42% used · resets in 2h 13m (21:50)   7d 7% used"
    old = Quota(observed_at=now - 300_001, five_hour=Window(12.6))
    assert quota_text(old, now) == "5h 13% used   7d Not reported  (stale)"
    exactly_five_minutes = Quota(observed_at=now - 300_000, weekly=Window(1))
    assert quota_text(exactly_five_minutes, now) == "5h Not reported   7d 1% used"
    kept = Quota(observed_at=now, weekly=Window(1), unavailable=True)
    assert quota_text(kept, now) == "5h Not reported   7d 1% used  (stale)"


def test_quota_text_reports_missing_quota_as_unavailable() -> None:
    assert quota_text(None, EVENING) == "Quota unavailable"
    assert quota_text(Quota(observed_at=EVENING, unavailable=True), EVENING) == "Quota unavailable"


# Dashboard card wording

def test_duration_and_age_use_the_compact_forms() -> None:
    assert [duration_text(seconds) for seconds in (0, 45, 60, 12 * 60 + 59, 3600, 2 * 3600 + 13 * 60, 86400,
                                                   3 * 86400 + 4 * 3600)] == \
        ["0s", "45s", "1m", "12m", "1h", "2h 13m", "1d", "3d 4h"]
    assert duration_text(-5) == "0s"
    assert [age_text(EVENING - ms, EVENING) for ms in (59_999, 12 * MINUTE, 3 * 60 * MINUTE, 2 * 1440 * MINUTE)] == \
        ["just now", "12m ago", "3h ago", "2d ago"]
    assert (whole_percent(12.5), whole_percent(12.4), whole_percent(0.5)) == (13, 12, 1)


def test_reset_parts_give_the_countdown_with_and_without_the_clock() -> None:
    now = EVENING - (2 * 60 + 47) * MINUTE
    assert reset_parts(Window(10, EVENING), now) == ("resets 2h 47m", "resets 2h 47m · 21:50")
    assert reset_parts(Window(10, DEC_1), DEC_1 - (1440 + 15 * 60) * MINUTE) == ("resets 1d 15h", "resets 1d 15h · Dec 1 09:30")
    assert reset_parts(Window(10, EVENING), EVENING + (3 * 60 + 5) * MINUTE) == \
        ("reset 3h 5m ago", f"reset 3h 5m ago · {clock_text(EVENING, EVENING + (3 * 60 + 5) * MINUTE)}")
    assert reset_parts(Window(10), now) is None and reset_parts(None, now) is None
    assert reset_parts(Window(10, float("nan")), now) is None
    assert not reset_passed(Window(10, EVENING), now) and reset_passed(Window(10, EVENING), EVENING)
    assert not reset_passed(Window(10), now)
