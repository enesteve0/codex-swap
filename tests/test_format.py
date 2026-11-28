"""Quota wording shared by the dashboard and `list` (ports src/dashboard.tsx resetText/windowText/quotaText)."""
from __future__ import annotations

from datetime import datetime

from codex_swap.format import quota_text, reset_text, window_text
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
