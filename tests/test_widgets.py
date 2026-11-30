"""Usage bars, cards, compact rows and the mode badge as pure renderers (no running app)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from rich.style import Style
from rich.text import Text

from codex_swap.backend import Snapshot
from codex_swap.model import AccountRef, Quota, Row, Window, key
from codex_swap.tui.widgets import (DARK, LIGHT, account_card_text, bar_cells, compact_row_text, mode_badge,
                                    mode_summary, panel_text, shown_quota, usage_bar)

MINUTE = 60_000
# Built from a local datetime so the clock text holds in any timezone.
NOW = datetime(2026, 11, 29, 18, 0).timestamp() * 1000
EVENING = datetime(2026, 11, 29, 20, 47).timestamp() * 1000  # 2h 47m after NOW, the same day
ROW = Row(ref=AccountRef("record-1", "ws-1"), slot=2, email="me@example.test", workspace="Business",
          health="Ready", enabled=True)


def fresh(five: float | None = 76, weekly: float | None = 41, *, reset: float | None = EVENING,
          observed: float = NOW - MINUTE, unavailable: bool = False) -> Quota:
    return Quota(observed_at=observed, five_hour=None if five is None else Window(five, reset),
                 weekly=None if weekly is None else Window(weekly), unavailable=unavailable)


def styles(text: Text, glyphs: str) -> set[str]:
    """The styles of every span covering one of `glyphs`."""
    found = set()
    for span in text.spans:
        if any(char in glyphs for char in text.plain[span.start:span.end]):
            found.add(str(span.style))
    return found


def color_of(text: Text, fragment: str) -> Style:
    """The combined style of the spans under the first character of `fragment`."""
    start = text.plain.index(fragment)
    style = Style()
    for span in text.spans:
        if span.start <= start < span.end:
            style += Style.parse(span.style) if isinstance(span.style, str) else span.style
    return style


# Bars

@pytest.mark.parametrize(("pct", "expected"), [
    (0, "─" * 10), (50, "━" * 5 + "─" * 5), (54, "━" * 5 + "─" * 5), (55, "━" * 5 + "╸" + "─" * 4),
    (99, "━" * 9 + "╸"), (100, "━" * 10), (150, "━" * 10), (-5, "─" * 10), (None, "─" * 10),
])
def test_bar_fills_whole_cells_then_a_half_cell_and_always_keeps_its_width(pct: float | None, expected: str) -> None:
    assert bar_cells(pct, 10).plain == expected


@pytest.mark.parametrize(("pct", "severity"), [(69, DARK.sev_ok), (70, DARK.sev_warn), (89, DARK.sev_warn),
                                               (90, DARK.sev_crit), (100, DARK.sev_crit)])
def test_bar_and_figure_take_the_severity_color(pct: float, severity: str) -> None:
    line = usage_bar("5h", pct, None, 20)
    assert styles(line, "━╸") == {severity}
    assert color_of(line, f"{pct}%").color == Style.parse(severity).color
    assert styles(line, "─") <= {DARK.track}


def test_stale_readings_dim_the_fill_and_the_figure_but_not_the_track() -> None:
    line = usage_bar("7d", 76, None, 20, stale=True)
    assert styles(line, "━╸") == {f"{DARK.sev_warn} dim"}
    assert color_of(line, "76%").dim
    assert styles(line, "─") == {DARK.track}
    assert not color_of(usage_bar("7d", 76, None, 20), "76%").dim


def test_usage_bar_pads_the_figure_rounds_halves_up_and_labels_missing_readings() -> None:
    assert usage_bar("5h", 7, "resets 2h 47m", 12).plain == "5h " + "╸" + "─" * 11 + "   7%  resets 2h 47m"
    assert usage_bar("5h", 12.5, None, 12).plain.endswith("  13%")
    assert usage_bar("7d", None, None, 12).plain == "7d " + "─" * 12 + "  usage unknown"


@pytest.mark.parametrize(("pct", "threshold", "expected"), [
    (50, 90, "━" * 5 + "─" * 4 + "┃"),  # round(0.9 * 10) = cell 9, over the track
    (95, 90, "━" * 9 + "┃"),  # over the half cell
    (100, 85, "━" * 8 + "┃" + "━"),  # round(8.5) = cell 8, over the fill
    (30, 0, "┃" + "━" * 2 + "─" * 7),  # cell 0
    (30, 100, "━" * 3 + "─" * 6 + "┃"),  # never past the last cell
    (None, 90, "─" * 10),  # no reading: no tick, as in Claude Swap
])
def test_the_switch_line_tick_is_one_amber_cell_at_the_threshold(pct: float | None, threshold: float,
                                                                  expected: str) -> None:
    bar = bar_cells(pct, 10, threshold=threshold, palette=LIGHT)
    assert bar.plain == expected
    if "┃" in expected:
        assert styles(bar, "┃") == {LIGHT.sev_warn}
    assert "┃" not in bar_cells(pct, 10).plain


def test_the_card_ticks_the_5h_bar_at_the_threshold_and_the_7d_bar_at_the_weekly_line() -> None:
    def tick(text: Text, label: str) -> int:
        line = next(line for line in text.plain.splitlines() if line.lstrip().startswith(label))
        return line.index("┃") - line.index(label) - len(label) - 1

    both = card(fresh(), threshold=90)
    assert (tick(both, "5h"), tick(both, "7d")) == (27, 27)  # 30 cells
    split = card(fresh(), threshold=80, weekly_threshold=97)
    assert (tick(split, "5h"), tick(split, "7d")) == (24, 29)
    assert "┃" not in card(fresh()).plain


def test_the_panel_ticks_only_the_selected_card() -> None:
    other = replace(ROW, ref=AccountRef("record-2", "ws-2"), slot=3, email="you@example.test")
    snapshot = Snapshot(accounts=[ROW, other], selected=ROW, last_routed=None, mode="automatic")
    text = panel_text(snapshot, lambda row: fresh(), 100, now_ms=NOW, threshold=90).plain
    assert text.count("┃") == 2 and "you@example.test" in text


def test_the_light_palette_comes_from_the_light_theme() -> None:
    assert (LIGHT.accent, DARK.accent) == ("#0064d6", "#2b8fff")
    assert (LIGHT.track, DARK.track) == ("#cec7ba", "#3a3a3a")
    assert styles(usage_bar("5h", 95, None, 10, palette=LIGHT), "━╸") == {LIGHT.sev_crit}


# Cards

def card(quota: Quota | None, width: int = 100, **kwargs: object) -> Text:
    return account_card_text(kwargs.pop("row", ROW), quota, width, now_ms=NOW, **kwargs)  # type: ignore[arg-type]


def test_card_header_and_bar_rows_use_the_width_formula_and_the_reset_clock() -> None:
    lines = card(fresh(), active=True).plain.splitlines()
    assert lines[0] == " 2  me@example.test  [Business]   ● active"
    assert lines[1] == "    5h " + "━" * 22 + "╸" + "─" * 7 + "  76%  resets 2h 47m · 20:47"
    assert lines[2] == "    7d " + "━" * 12 + "─" * 18 + "  41%"
    # max(12, min(30, width - 42 - label width 2)) cells.
    for width, cells in ((100, 30), (70, 26), (56, 12), (30, 12)):
        assert len(card(fresh(), width=width).plain.splitlines()[1].split()[1]) == cells


def test_the_reset_clock_is_dropped_per_row_when_it_does_not_fit() -> None:
    # Row overhead with a 12-cell bar is 4 + 2 + 1 + 12 + 5 + 2 = 26; "resets 2h 47m · 20:47" needs 21 more.
    assert card(fresh(), width=47).plain.splitlines()[1].endswith("resets 2h 47m · 20:47")
    assert card(fresh(), width=46).plain.splitlines()[1].endswith("resets 2h 47m")
    other_day = fresh(reset=datetime(2026, 12, 1, 9, 30).timestamp() * 1000)
    assert card(other_day).plain.splitlines()[1].endswith("resets 1d 15h · Dec 1 09:30")


def test_card_marks_active_last_routed_disabled_and_old_readings() -> None:
    disabled = Row(ref=ROW.ref, slot=2, email=ROW.email, workspace=ROW.workspace, health="Disabled", enabled=False)
    header = card(fresh(observed=NOW - 6 * MINUTE), row=disabled, active=True, routed=True).plain.splitlines()[0]
    assert header == " 2  me@example.test  [Business]   ● active   ↳ last routed   (disabled)   · 6m ago"
    assert "ago" not in card(fresh(observed=NOW - 2 * MINUTE)).plain.splitlines()[0]
    styled = card(fresh(), active=True, routed=True)
    assert color_of(styled, "● active").bold and color_of(styled, "● active").color == Style.parse(DARK.accent).color
    assert color_of(styled, "↳ last routed").color == Style.parse(DARK.muted).color


def test_stale_cards_dim_their_bars() -> None:
    old = card(fresh(observed=NOW - 10 * MINUTE))
    assert color_of(old, "76%").dim and "· 10m ago" in old.plain
    kept = card(fresh(unavailable=True))
    assert color_of(kept, "76%").dim and "· 1m ago" in kept.plain
    assert not color_of(card(fresh()), "76%").dim


def test_missing_window_no_reading_and_a_passed_reset_are_told_apart() -> None:
    lines = card(fresh(weekly=None)).plain.splitlines()
    assert lines[2] == "    7d " + "─" * 30 + "  usage unknown"
    assert card(None).plain.splitlines()[1:] == ["    usage unavailable"]
    assert card(Quota(observed_at=NOW, unavailable=True)).plain.splitlines()[1:] == ["    usage unavailable"]
    passed = card(fresh(reset=NOW - (3 * 60 + 5) * MINUTE)).plain.splitlines()[1]
    assert passed == "    5h " + "─" * 30 + "  usage unknown  reset 3h 5m ago · 14:55"


@pytest.mark.parametrize(("health", "line", "role"), [
    ("Needs sign-in", "⚠ re-login needed — choose Add account › Sign in again", "sev_warn"),
    ("Workspace disabled", "⚠ workspace disabled", "sev_warn"),
    ("Cooling down", "cooling down", "muted"),
])
def test_health_problems_replace_the_bars_with_a_warning_and_the_last_reading(health: str, line: str, role: str) -> None:
    row = Row(ref=ROW.ref, slot=2, email=ROW.email, workspace=ROW.workspace, health=health, enabled=True)  # type: ignore[arg-type]
    text = card(fresh(53, 20, observed=NOW - 12 * MINUTE), row=row)
    assert text.plain.splitlines() == [" 2  me@example.test  [Business]", f"    {line}",
                                       "    └ last seen 53% used · 12m ago"]
    assert color_of(text, line).color == Style.parse(getattr(DARK, role)).color
    assert card(None, row=row).plain.splitlines() == [" 2  me@example.test  [Business]", f"    {line}"]


def test_a_narrow_card_header_drops_notes_then_shortens_the_name_but_keeps_its_markers() -> None:
    long = Row(ref=ROW.ref, slot=2, email="firstname.lastname@company-domain.example", workspace="Personal workspace",
               health="Ready", enabled=True)
    old = fresh(observed=NOW - 6 * MINUTE)
    full = " 2  firstname.lastname@company-domain.example  [Personal workspace]   ● active   ↳ last routed   · 6m ago"
    assert card(old, row=long, width=120, active=True, routed=True).plain.splitlines()[0] == full
    assert card(old, row=long, width=90, active=True, routed=True).plain.splitlines()[0] == full.replace("   ↳ last routed", "")
    assert card(old, row=long, width=80, active=True, routed=True).plain.splitlines()[0] == full.split("   ↳")[0]
    narrow = card(old, row=long, width=60, active=True, routed=True).plain.splitlines()[0]
    assert narrow.endswith("…   ● active") and len(narrow) == 60


# Compact rows

def compact(quota: Quota | None, **kwargs: object) -> Text:
    return compact_row_text(kwargs.pop("row", ROW), quota, now_ms=NOW, **kwargs)  # type: ignore[arg-type]


def test_compact_row_shows_both_windows_in_severity_colors_and_never_wraps() -> None:
    text = compact(fresh(92, 63))
    assert text.plain == " 2  me@example.test  [Business]   5h 92% · 7d 63%"
    assert color_of(text, "92%").color == Style.parse(DARK.sev_crit).color
    assert color_of(text, "63%").color == Style.parse(DARK.sev_ok).color
    assert text.no_wrap and text.overflow == "ellipsis"
    assert color_of(compact(fresh(92, 63, observed=NOW - 6 * MINUTE)), "92%").dim


def test_compact_row_marks_missing_readings_disabled_entries_health_and_routing() -> None:
    assert compact(fresh(None, 63)).plain.endswith("5h ? · 7d 63%")
    assert compact(None).plain.endswith("   usage unknown")
    assert compact(fresh(100, 10)).plain.endswith("5h 100% (resets 2h 47m) · 7d 10%")
    disabled = Row(ref=ROW.ref, slot=2, email=ROW.email, workspace=ROW.workspace, health="Disabled", enabled=False)
    assert compact(fresh(), row=disabled).plain == " 2  me@example.test  [Business]  (disabled)   5h 76% · 7d 41%"
    sign_in = Row(ref=ROW.ref, slot=2, email=ROW.email, workspace=ROW.workspace, health="Needs sign-in", enabled=True)
    assert compact(fresh(), row=sign_in).plain.endswith("   re-login needed")
    assert compact(fresh(), routed=True).plain.endswith("7d 41%   ↳ last routed")
    # Too narrow: the routing note goes first, then the name is shortened; the usage stays whole.
    assert compact(fresh(), routed=True, width=50).plain == " 2  me@example.test  [Business]   5h 76% · 7d 41%"
    assert compact(fresh(), routed=True, width=40).plain == " 2  me@example.test  …   5h 76% · 7d 41%"
    assert compact(fresh(), routed=True, width=30).plain == " 2  me@exam…   5h 76% · 7d 41%"


# Data merging, panel and badge

def test_a_live_miss_keeps_the_cached_reading_marked_stale() -> None:
    cached, live = fresh(), fresh(10, 10)
    assert shown_quota(live, cached) is live
    assert shown_quota(None, cached) is cached
    kept = shown_quota(Quota(observed_at=NOW, unavailable=True), cached)
    assert kept is not None and kept.unavailable and kept.five_hour == cached.five_hour
    assert shown_quota(Quota(observed_at=NOW, unavailable=True), None) == Quota(observed_at=NOW, unavailable=True)


def test_a_newer_cached_reading_beats_an_older_live_one() -> None:
    # The routed Codex keeps the cache current while the Auto-switch view makes no usage requests.
    newer = fresh(observed=NOW)
    older_live = fresh(10, 10, observed=NOW - 10 * MINUTE)
    assert shown_quota(older_live, newer) is newer
    assert shown_quota(replace(older_live, unavailable=True), newer) is newer  # a kept, stale live reading
    assert shown_quota(older_live, replace(newer, unavailable=True)) is older_live
    assert shown_quota(older_live, Quota(observed_at=NOW)) is older_live  # a newer cache without windows


def test_panel_expands_the_selected_account_and_fits_a_large_pool() -> None:
    rows = [Row(ref=AccountRef(f"record-{i}", "ws"), slot=i + 1, email=f"u{i}@example.test", workspace="Team",
                health="Ready", enabled=True) for i in range(12)]
    snapshot = Snapshot(accounts=rows, selected=rows[3], last_routed=None, mode="pinned")
    quotas = {key(row.ref): fresh() for row in rows}
    full = panel_text(snapshot, lambda row: quotas[key(row.ref)], 100, now_ms=NOW).plain.splitlines()
    assert full[0] == " 1  u0@example.test  [Team]   5h 76% · 7d 41%" and full[3] == ""
    # Three rows, a blank line, the card's three lines, a blank line, eight rows.
    assert full[4] == " 4  u3@example.test  [Team]   ● active" and len(full) == 3 + 1 + 3 + 1 + 8
    fitted = panel_text(snapshot, lambda row: quotas[key(row.ref)], 100, now_ms=NOW, max_lines=10).plain.splitlines()
    assert len(fitted) == 10 and fitted[-1] == "… 7 more · w watches every account"
    assert panel_text(snapshot, lambda row: quotas[key(row.ref)], 100, now_ms=NOW).no_wrap
    assert any("● active" in line for line in fitted)
    assert panel_text(snapshot, lambda row: None, 100, loading=True).plain == "Reading saved accounts…"
    empty = Snapshot(accounts=[], selected=None, last_routed=None, mode="automatic")
    assert panel_text(empty, lambda row: None, 100).plain == "No saved accounts. Choose Add account."


def test_mode_badge_and_summary() -> None:
    other = Row(ref=AccountRef("record-0", "ws"), slot=1, email="a@example.test", workspace="Team", health="Ready",
                enabled=True)
    pinned = Snapshot(accounts=[other, ROW], selected=ROW, last_routed=other, mode="pinned")
    assert mode_badge(pinned) == (" PINNED ", "pinned")
    assert mode_summary(pinned) == "selected #2 · last routed #1 · 2 accounts"
    automatic = Snapshot(accounts=[ROW], selected=None, last_routed=None, mode="automatic")
    assert mode_badge(automatic) == (" AUTOMATIC ", "automatic")
    assert mode_summary(automatic) == "selected — · last routed — · 1 account"
