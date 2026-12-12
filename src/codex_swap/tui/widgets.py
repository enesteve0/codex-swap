"""The dashboard's palette, usage bars, account cards and rows, and the widgets the screens share.

The bar, card and compact-row layout, the header badges (alias, ``th N%``, the plan with its age),
the pace markers and the row flash are ported from Claude Swap's tui/widgets.py and
tui/dashboard.py, and the palette structure from its tui/theme.py (realiti4/claude-swap, MIT),
adapted to Codex rows: two windows (five-hour and weekly), account health instead of usage
sentinels, and the pool's pin. The renderers are pure functions of a row, its quota and a Palette,
so tests need no running app.

Rows never wrap. Claude Swap's fit drops the optional re-login note first and never cuts a usage
figure; Codex has no re-login note, so its fit drops the Codex-only "↳ last routed" note (and on a
card the reading's age) first, then shortens the name, so the usage stays whole.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Callable, Literal

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.geometry import Size
from textual.theme import Theme as TextualTheme
from textual.widgets import ListItem, ListView, Static

from ..backend import Snapshot
from ..format import STALE_MS, age_text, duration_text, reset_parts, reset_passed, whole_percent
from ..json_output import plan_label
from ..model import Quota, Row, Window, key, workspace_tag
from ..pace import compute_pace
from ..switcher import ERROR_NOTES, PLAN_AGE_NOTE_S, auth_note
from ..usage import AUTH_KINDS
from ..usage_store import merge_quota

if TYPE_CHECKING:
    from .app import CodexSwapApp

# Palette: Claude Swap's neutral greys and severity ramp with a Codex blue accent (#2B8FFF; a deeper
# shade of the same blue on the light background, where #2B8FFF text would be too faint).

WARN_PCT, CRIT_PCT = 70.0, 90.0
_TRACK = "#3a3a3a"


@dataclass(frozen=True)
class Palette:
    """Resolved theme colors for Rich renderables, which cannot read Textual's $variables."""
    accent: str
    foreground: str
    muted: str
    sev_ok: str
    sev_warn: str
    sev_crit: str
    track: str

    def severity(self, pct: float | None) -> str:
        """Green below 70%, amber from 70%, red from 90%."""
        if pct is None:
            return self.muted
        if pct >= CRIT_PCT:
            return self.sev_crit
        return self.sev_warn if pct >= WARN_PCT else self.sev_ok

    @classmethod
    def from_theme(cls, theme: TextualTheme) -> Palette:
        return cls(accent=theme.primary, foreground=theme.foreground or "", muted=theme.secondary or "",
                   sev_ok=theme.success or "", sev_warn=theme.warning or "", sev_crit=theme.error or "",
                   track=theme.variables.get("track", _TRACK))


def _theme(name: str, dark: bool, *, accent: str, foreground: str, muted: str, background: str, surface: str,
           panel: str, ok: str, warn: str, crit: str, track: str) -> TextualTheme:
    return TextualTheme(
        name=name, primary=accent, secondary=muted, accent=accent, foreground=foreground, background=background,
        surface=surface, panel=panel, success=ok, warning=warn, error=crit, dark=dark,
        variables={"footer-key-foreground": accent, "block-cursor-background": panel,
                   "block-cursor-foreground": foreground, "block-cursor-text-style": "none", "track": track},
    )


DARK_THEME = _theme("codex-swap-dark", True, accent="#2b8fff", foreground="#e8e4de", muted="#8a8a8a",
                    background="#141414", surface="#1e1e1e", panel="#262626", ok="#87af87", warn="#d7af5f",
                    crit="#d75f5f", track=_TRACK)
LIGHT_THEME = _theme("codex-swap-light", False, accent="#0064d6", foreground="#2b2723", muted="#635d55",
                     background="#faf7f2", surface="#efeae1", panel="#e2dbcf", ok="#3d6b3d", warn="#795911",
                     crit="#ad3128", track="#cec7ba")
DARK = Palette.from_theme(DARK_THEME)
LIGHT = Palette.from_theme(LIGHT_THEME)

# Usage bars

BAR_FILLED, BAR_HALF, BAR_EMPTY, BAR_TICK = "━", "╸", "─", "┃"


def bar_cells(pct: float | None, width: int, *, stale: bool = False, threshold: float | None = None,
              palette: Palette = DARK) -> Text:
    """Only the bar: a severity-colored fill with a half cell, then the track, and with `threshold` an
    amber tick at the switch line (Claude Swap's tick: one cell, drawn over fill or track)."""
    text = Text()
    if pct is None:
        text.append(BAR_EMPTY * width, style=palette.track)
        return text
    cells = min(max(pct, 0.0), 100.0) / 100.0 * width
    full = int(cells)
    half = cells - full >= 0.5 and full < width
    color = palette.severity(pct)
    fill = f"{color} dim" if stale else color
    tick = None if threshold is None else min(width - 1, max(0, round(threshold / 100.0 * width)))
    for start, end, glyph, style in ((0, full, BAR_FILLED, fill), (full, full + half, BAR_HALF, fill),
                                     (full + half, width, BAR_EMPTY, palette.track)):
        if tick is not None and start <= tick < end:
            text.append(glyph * (tick - start), style=style)
            text.append(BAR_TICK, style=palette.sev_warn)
            text.append(glyph * (end - tick - 1), style=style)
        else:
            text.append(glyph * (end - start), style=style)
    return text


def usage_bar(label: str, pct: float | None, suffix: str | None, width: int, *, stale: bool = False,
              threshold: float | None = None, palette: Palette = DARK) -> Text:
    """One bar line: "5h ━━━━━━╸─────────┃──  47%  resets 2h 13m · 20:39"."""
    text = Text()
    text.append(f"{label} ", style=palette.muted)
    text.append(bar_cells(pct, width, stale=stale, threshold=threshold, palette=palette))
    if pct is None:
        text.append("  usage unknown", style=palette.muted)
    else:
        color = palette.severity(pct)
        text.append(f" {whole_percent(pct):3d}%", style=f"{color} dim" if stale else color)
    if suffix:
        text.append(f"  {suffix}", style=palette.muted)
    return text


# Account cards and compact rows

WINDOWS = (("5h", "five_hour"), ("7d", "weekly"))
# Readings fresher than this carry no age note in the card header (Claude Swap's serve TTL).
AGE_NOTE_MS = 180_000
# Health that replaces the bars: (card line, compact-row label, style role).
HEALTH_NOTES: dict[str, tuple[str, str, Literal["warn", "muted"]]] = {
    "Needs sign-in": ("⚠ re-login needed — choose Add account › Sign in again", "re-login needed", "warn"),
    "Workspace disabled": ("⚠ workspace disabled", "workspace disabled", "warn"),
    "Cooling down": ("cooling down", "cooling down", "muted"),
}


def state_note(row: Row, last_error: str | None = None,
               error_code: str | None = None) -> tuple[str, str, Literal["warn", "muted"]] | None:
    """What replaces an account's usage: its health problem, else the usage endpoint's refusal of its
    login (``last_error`` one of usage.AUTH_KINDS) in `coswap list`'s words with the server's code
    ("⚠ Needs sign-in — coswap add 2 (token_revoked)"), and the state alone for a one-line row."""
    note = HEALTH_NOTES.get(row.health)
    if note is not None or last_error not in AUTH_KINDS:
        return note
    line = auth_note(last_error, error_code, row.slot)
    return f"⚠ {line}", line.split(" — ", 1)[0].lower(), "warn"
LOADING_TEXT = "Reading saved accounts…"
EMPTY_HINT = "No saved accounts. Choose Add account."
# Claude Swap's dashboard.FLASH_S: how long a list row stays highlighted after its reading updates.
FLASH_S = 1.5
# The pace markers (Claude Swap's): the card's 7d bar and the one-line row's weekly figure.
CARD_PACE_MARKER = "(ahead of pace)"
ROW_PACE_MARKER = "(ahead)"
# A plan the stored reading named, and when that reading was fetched (seconds).
Plan = tuple[str, float]


def shown_quota(live: Quota | None, cached: Quota | None) -> Quota | None:
    """The reading to show: the newer of live and cached (live on a tie); a live miss keeps the cached
    reading, marked stale. Cached readings can be newer: codex-multi-auth refreshes its quota cache
    while it routes, even when the Auto-switch view (which makes no usage requests) is open."""
    return merge_quota(live, cached)


def _windows(quota: Quota | None) -> list[Window]:
    return [window for window in (quota.five_hour, quota.weekly) if window is not None] if quota else []


def is_stale(quota: Quota, now_ms: float) -> bool:
    """Older than five minutes, or kept after a failed refresh."""
    return quota.unavailable or now_ms - quota.observed_at > STALE_MS


def last_seen_text(quota: Quota | None, now_ms: float) -> str | None:
    """"last seen 53% used · 12m ago" from the busiest window of a reading."""
    windows = _windows(quota)
    if quota is None or not windows:
        return None
    worst = max(window.used_percent for window in windows)
    return f"last seen {whole_percent(worst)}% used · {age_text(quota.observed_at, now_ms)}"


def display_name(row: Row) -> str:
    """Claude Swap's account name: "dev (me@example.test)" for an aliased account, else the email."""
    return f"{row.alias} ({row.email})" if row.alias else row.email


def row_name(row: Row, show_tag: bool = True) -> str:
    """The way the menus list an account (Claude Swap's remove entries): "2  dev (me@example.test)",
    with "  [Business]" when ``ui.orgTag`` shows the workspace tag."""
    return f"{row.slot}  {display_name(row)}" + (f"  {workspace_tag(row.workspace)}" if show_tag else "")


def _name(row: Row, palette: Palette, show_tag: bool) -> Text:
    """The alias in bold accent with the email after it, or the email; then the workspace tag."""
    name = Text()
    if row.alias:
        name.append(row.alias, style=f"bold {palette.accent}")
        name.append(f" ({row.email})", style=palette.foreground)
    else:
        name.append(row.email, style=palette.foreground)
    if show_tag:
        name.append(f"  {workspace_tag(row.workspace)}", style=palette.muted)
    return name


def _badges(row: Row, plan: Plan | None, gap: str, palette: Palette, now_ms: float) -> Text:
    """Claude Swap's badges after the name, in its order: ``th N%`` for an account's own switch line
    (``:g``, so 82.5 keeps its fraction), then the plan (``_append_plan``): "· Plus", with the plan's
    age once it has gone PLAN_AGE_NOTE_S without a newer reading."""
    text = Text()
    if row.threshold is not None:
        text.append(f"{gap}th {row.threshold:g}%", style=palette.muted)
    label = plan_label(plan[0]) if plan is not None else None
    if plan is not None and label:
        text.append(f"{gap}· ", style=palette.muted)
        text.append(label, style=palette.muted)
        if now_ms / 1000 - plan[1] >= PLAN_AGE_NOTE_S:
            text.append(f" ({age_text(plan[1] * 1000, now_ms)})", style=palette.muted)
    return text


def _card_header(row: Row, palette: Palette, *, active: bool, routed: bool, age: str | None,
                 width: int | None = None, show_tag: bool = True, plan: Plan | None = None,
                 now_ms: float = 0.0) -> Text:
    """" 2  dev (me@example.test)  [Business]   ● active   ↳ last routed   (disabled)   th 85%   · Plus
    · 6m ago": Claude Swap's header and badge order, with Codex's routing note after "● active".

    With `width`, the name and tag are shortened so the markers after them stay whole.
    """
    slot = Text(f"{row.slot:>2}  ", style=f"bold {palette.foreground}")
    name = _name(row, palette, show_tag)
    marks = Text()
    if active:
        marks.append("   ● active", style=f"bold {palette.accent}")
    if routed:
        marks.append("   ↳ last routed", style=palette.muted)
    if not row.enabled:
        marks.append("   (disabled)", style=palette.muted)
    marks.append(_badges(row, plan, "   ", palette, now_ms))
    if age:
        marks.append(f"   · {age} ago", style=palette.muted)
    if width is not None and slot.cell_len + name.cell_len + marks.cell_len > width:
        name.truncate(max(8, width - slot.cell_len - marks.cell_len), overflow="ellipsis")
    return Text.assemble(slot, name, marks)


def _pace_marker(window: Window | None, quota: Quota) -> bool:
    """Whether a weekly window is well ahead of the week's pace (pace.py), judged at its reading's time."""
    result = compute_pace(window, fetched_at=quota.observed_at / 1000)
    return bool(result and result.ahead)


def account_card_text(row: Row, quota: Quota | None, width: int, *, now_ms: float | None = None,
                      palette: Palette = DARK, active: bool = False, routed: bool = False,
                      threshold: float | None = None, weekly_threshold: float | None = None,
                      show_tag: bool = True, plan: Plan | None = None, last_error: str | None = None,
                      error_code: str | None = None) -> Text:
    """The full card: a header line, then the 5h and 7d bars, or a state line in their place.

    The header carries Claude Swap's badges (the alias, the workspace tag when ``show_tag``,
    ``th N%``, the plan with its age). A header too wide for `width` drops the routing note, then
    the age, then shortens the name; the stylesheet keeps every line from wrapping. Each bar's tick
    is the switch line that window is judged against, as in Claude Swap: `threshold` on the 5h bar,
    and on the 7d bar too unless `weekly_threshold` is set. A weekly window well ahead of the week's
    pace ends its line with "(ahead of pace)". Without a reading, the line says "usage unavailable"
    and, with `last_error` (the usage store's last failure kind), why, in `coswap list`'s words. A
    health problem, or the usage endpoint's refusal of the login (`last_error` one of
    usage.AUTH_KINDS, with the server's `error_code`), replaces the bars, whatever the last reading
    said (``state_note``).
    """
    now_ms = time.time() * 1000 if now_ms is None else now_ms
    note = state_note(row, last_error, error_code)
    usable = quota is not None and bool(_windows(quota))
    stale = quota is not None and is_stale(quota, now_ms)
    age = None
    if quota is not None and usable and note is None and (stale or now_ms - quota.observed_at >= AGE_NOTE_MS):
        age = duration_text((now_ms - quota.observed_at) / 1000)
    options = {"show_tag": show_tag, "plan": plan, "now_ms": now_ms}
    for keep_routed, keep_age in ((routed, age), (False, age), (False, None)):
        header = _card_header(row, palette, active=active, routed=keep_routed, age=keep_age, **options)  # type: ignore[arg-type]
        if header.cell_len <= width:
            break
    else:
        header = _card_header(row, palette, active=active, routed=False, age=None, width=width, **options)  # type: ignore[arg-type]
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(header)
    if note is not None:
        line, _, role = note
        text.append("\n    ")
        text.append(line, style=palette.sev_warn if role == "warn" else palette.muted)
        seen = last_seen_text(quota, now_ms)
        if seen:
            text.append("\n    ")
            text.append(f"└ {seen}", style=palette.muted)
        return text
    if quota is None or not usable:
        text.append("\n    ")
        text.append("usage unavailable", style=palette.muted)
        if last_error:
            # Claude Swap's note: the same words as `coswap list`'s detail line (switcher.ERROR_NOTES).
            text.append(f" · {ERROR_NOTES.get(last_error, last_error)}", style=palette.muted)
        return text
    label_width = max(len(label) for label, _ in WINDOWS)
    bar_width = max(12, min(30, width - 42 - label_width))
    for label, field in WINDOWS:
        window: Window | None = getattr(quota, field)
        pct = None if window is None or reset_passed(window, now_ms) else window.used_percent
        suffix, suffix_full = reset_parts(window, now_ms) or ("", "")
        if field == "weekly" and pct is not None and _pace_marker(window, quota):
            suffix = f"{suffix}  {CARD_PACE_MARKER}" if suffix else CARD_PACE_MARKER
            suffix_full = f"{suffix_full}  {CARD_PACE_MARKER}" if suffix_full else CARD_PACE_MARKER
        # Everything on the row but the suffix: indent, label, bar, " NNN%" or "  usage unknown", gap.
        overhead = 4 + label_width + 1 + bar_width + (15 if pct is None else 5) + 2
        # The clock goes per row, only where it fits.
        if suffix_full != suffix and overhead + len(suffix_full) <= width:
            suffix = suffix_full
        line = weekly_threshold if weekly_threshold is not None and label != "5h" else threshold
        text.append("\n    ")
        text.append(usage_bar(f"{label:<{label_width}}", pct, suffix or None, bar_width, stale=stale,
                              threshold=line, palette=palette))
    return text


def _usage_summary(row: Row, quota: Quota | None, now_ms: float, palette: Palette,
                   last_error: str | None = None) -> Text:
    """"5h 92% · 7d 63%", "?" for a window without a reading, or the state's label (``state_note``)."""
    text = Text()
    note = state_note(row, last_error)
    if note is not None:
        _, label, role = note
        text.append(label, style=palette.sev_warn if role == "warn" else palette.muted)
        return text
    if quota is None or not _windows(quota):
        text.append("usage unknown", style=palette.muted)
        return text
    stale = is_stale(quota, now_ms)
    for index, (label, field) in enumerate(WINDOWS):
        window: Window | None = getattr(quota, field)
        if index:
            text.append(" · ", style=palette.track)
        text.append(f"{label} ", style=palette.muted)
        if window is None or reset_passed(window, now_ms):
            text.append("?", style=palette.muted)
            continue
        color = palette.severity(window.used_percent)
        text.append(f"{whole_percent(window.used_percent)}%", style=f"{color} dim" if stale else color)
        parts = reset_parts(window, now_ms)
        if window.used_percent >= 100:
            if parts:
                text.append(f" ({parts[0]})", style=palette.muted)
        elif field == "weekly" and _pace_marker(window, quota):
            text.append(f" {ROW_PACE_MARKER}", style=palette.sev_warn)
    return text


def compact_row_text(row: Row, quota: Quota | None, *, now_ms: float | None = None, palette: Palette = DARK,
                     routed: bool = False, width: int | None = None, show_tag: bool = True,
                     plan: Plan | None = None, last_error: str | None = None) -> Text:
    """One line that never wraps: " 2  dev (me@example.test)  [Business]  th 85%  · Plus   5h 92% · 7d 63%".

    Claude Swap's mini row: the alias, the workspace tag when ``show_tag``, "(disabled)", the badges,
    then the usage, with "(ahead)" on a weekly figure well ahead of the week's pace, or the state
    that replaces it ("needs sign-in" for a login the usage endpoint refused, `last_error`). With
    `width`, a row too wide drops the routing note, then shortens the name, so the usage stays whole.
    """
    now_ms = time.time() * 1000 if now_ms is None else now_ms
    slot = Text(f"{row.slot:>2}  ", style=f"bold {palette.muted}")
    name = _name(row, palette, show_tag)
    tail = Text()
    if not row.enabled:
        tail.append("  (disabled)", style=palette.muted)
    tail.append(_badges(row, plan, "  ", palette, now_ms))
    tail.append("   ")
    tail.append(_usage_summary(row, quota, now_ms, palette, last_error))
    routing = Text("   ↳ last routed", style=palette.muted) if routed else Text()
    if width is not None and slot.cell_len + name.cell_len + tail.cell_len + routing.cell_len > width:
        routing = Text()
        if slot.cell_len + name.cell_len + tail.cell_len > width:
            name.truncate(max(8, width - slot.cell_len - tail.cell_len), overflow="ellipsis")
    text = Text.assemble(slot, name, tail, routing, no_wrap=True, overflow="ellipsis")
    return text


def _is(row: Row | None, other: Row) -> bool:
    return row is not None and key(row.ref) == key(other.ref)


def _join(blocks: list[Text]) -> Text:
    # The joined text sets the wrapping, so it keeps the blocks' promise never to wrap.
    text = Text(no_wrap=True, overflow="ellipsis")
    previous_card = False
    for index, block in enumerate(blocks):
        card = "\n" in block.plain
        if index:
            # A blank line around the expanded card.
            text.append("\n\n" if card or previous_card else "\n")
        text.append(block)
        previous_card = card
    return text


def panel_text(snapshot: Snapshot | None, quota_of: Callable[[Row], Quota | None], width: int, *,
               loading: bool = False, now_ms: float | None = None, palette: Palette = DARK,
               compact: bool = True, max_lines: int | None = None, threshold: float | None = None,
               weekly_threshold: float | None = None, show_tag: Callable[[Row], bool] = lambda row: True,
               plan_of: Callable[[Row], Plan | None] = lambda row: None,
               last_error_of: Callable[[Row], str | None] = lambda row: None,
               error_code_of: Callable[[Row], str | None] = lambda row: None) -> Text:
    """The accounts panel: the selected account as a card (its bars ticked at the switch lines), the
    others (when `compact`) as one-line rows. `show_tag` is ``ui.orgTag``'s rule for each row,
    `last_error_of` each row's last failure kind and `error_code_of` the code the server named.

    With `max_lines`, rows that do not fit are left out (never the card) and a last line counts them.
    """
    if loading:
        return Text(LOADING_TEXT, style=palette.muted)
    if snapshot is None or not snapshot.accounts:
        return Text(EMPTY_HINT, style=palette.muted)
    now_ms = time.time() * 1000 if now_ms is None else now_ms
    blocks: list[Text] = []
    for row in snapshot.accounts:
        routed = _is(snapshot.last_routed, row)
        if _is(snapshot.selected, row):
            blocks.append(account_card_text(row, quota_of(row), width - 2, now_ms=now_ms, palette=palette,
                                            active=True, routed=routed, threshold=threshold,
                                            weekly_threshold=weekly_threshold, show_tag=show_tag(row),
                                            plan=plan_of(row), last_error=last_error_of(row),
                                            error_code=error_code_of(row)))
        elif compact:
            blocks.append(compact_row_text(row, quota_of(row), now_ms=now_ms, palette=palette, routed=routed,
                                           width=width, show_tag=show_tag(row), plan=plan_of(row),
                                           last_error=last_error_of(row)))
    if not blocks:
        return Text("no account selected", style=palette.muted)
    text = _join(blocks)
    if max_lines is None or len(text.plain.splitlines()) <= max_lines:
        return text
    # Keep the card, then as many rows in slot order as leave room for the count line.
    kept = {index for index, block in enumerate(blocks) if "\n" in block.plain}
    for index in range(len(blocks)):
        if index in kept:
            continue
        trial = _join([block for i, block in enumerate(blocks) if i in kept or i == index])
        if len(trial.plain.splitlines()) + 1 > max_lines:
            break
        kept.add(index)
    text = _join([block for index, block in enumerate(blocks) if index in kept])
    text.append(f"\n… {len(blocks) - len(kept)} more · w watches every account", style=palette.muted)
    return text


def mode_badge(snapshot: Snapshot | None) -> tuple[str, str]:
    """The badge text and its CSS class."""
    return (" PINNED ", "pinned") if snapshot is not None and snapshot.mode == "pinned" else (" AUTOMATIC ", "automatic")


def mode_summary(snapshot: Snapshot | None) -> str:
    """"selected #2 · last routed #1 · 11 accounts"."""
    def slot(row: Row | None) -> str:
        return f"#{row.slot}" if row is not None else "—"

    count = len(snapshot.accounts) if snapshot is not None else 0
    selected = snapshot.selected if snapshot is not None else None
    routed = snapshot.last_routed if snapshot is not None else None
    return f"selected {slot(selected)} · last routed {slot(routed)} · {count} account{'' if count == 1 else 's'}"


# Widgets. They read the app's state and are redrawn by their screen whenever it changes.

class ModeRow(Horizontal):
    """The mode badge and the selection summary."""

    def compose(self) -> ComposeResult:
        yield Static("", id="mode-badge", markup=False)
        yield Static("", id="mode-summary", markup=False)

    def show(self, snapshot: Snapshot | None) -> None:
        label, mode = mode_badge(snapshot)
        badge = self.query_one("#mode-badge", Static)
        badge.update(label)
        badge.set_classes(mode)
        self.query_one("#mode-summary", Static).update(mode_summary(snapshot))


class AccountsPanel(Static):
    """The always-visible monitor (the Auto-switch view shows only its card). The card's ticks are the
    app's switch lines, as in Claude Swap's panel."""

    def __init__(self, *, compact: bool = True, id: str | None = None) -> None:
        super().__init__(id=id)
        self._compact = compact

    def _text(self, width: int, max_lines: int | None) -> Text:
        app: CodexSwapApp = self.app  # type: ignore[assignment]
        return panel_text(app.snapshot, app.quota, width, loading=app.loading, max_lines=max_lines,
                          palette=Palette.from_theme(app.current_theme), compact=self._compact,
                          threshold=app.threshold_pct, weekly_threshold=app.weekly_threshold_pct,
                          show_tag=app.tag_shown, plan_of=app.plan, last_error_of=app.last_error,
                          error_code_of=app.error_code)

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        # Ask for the whole panel; the CSS max-height caps it and render() fits what is left.
        return len(self._text(width, None).wrap(self.app.console, max(1, width)))

    def render(self) -> Text:
        return self._text(self.size.width or 80, self.size.height or None)


class AccountCard(Static):
    """One account full-size (the Switch and Watch lists)."""

    def __init__(self, row: Row) -> None:
        super().__init__()
        self.row = row

    def render(self) -> Text:
        app: CodexSwapApp = self.app  # type: ignore[assignment]
        snapshot = app.snapshot
        return account_card_text(self.row, app.quota(self.row), self.size.width or 80,
                                 palette=Palette.from_theme(app.current_theme),
                                 active=snapshot is not None and _is(snapshot.selected, self.row),
                                 routed=snapshot is not None and _is(snapshot.last_routed, self.row),
                                 show_tag=app.tag_shown(self.row), plan=app.plan(self.row),
                                 last_error=app.last_error(self.row), error_code=app.error_code(self.row))


class AccountItem(ListItem):
    """A list row holding its account, so Enter acts on the row the user saw."""

    def __init__(self, row: Row) -> None:
        super().__init__(AccountCard(row))
        self.row = row

    @property
    def key(self) -> str:
        return key(self.row.ref)

    def set_row(self, row: Row) -> None:
        self.row = row
        card = self.query_one(AccountCard)
        card.row = row
        card.refresh(layout=True)


def fit_label(head: str, tail: str, width: int) -> Text:
    """One menu row cut to `width` without wrapping: the head (an account's name) is shortened with
    an ellipsis so the tail (what choosing the row does, such as "   → disable") stays whole."""
    text = Text(head + tail, no_wrap=True, overflow="ellipsis")
    if width > 0 and text.cell_len > width:
        name = Text(head)
        name.truncate(max(1, width - Text(tail).cell_len), overflow="ellipsis")
        text = Text.assemble(name, tail, no_wrap=True, overflow="ellipsis")
    return text


class MenuLabel(Static):
    """A menu row's text, fitted to its width on every render (fit_label). ``content`` keeps the
    whole label."""

    def __init__(self, head: str, tail: str = "") -> None:
        super().__init__(head + tail, markup=False)
        self.head, self.tail = head, tail

    def render(self) -> Text:
        return fit_label(self.head, self.tail, self.size.width)


class MenuItem(ListItem):
    """One menu row: a label, the kind of choice and its target (a view, a Row or a theme). A label
    given as (head, tail) keeps its tail whole when the row is too narrow."""

    def __init__(self, label: str | tuple[str, str], kind: str, target: object = None, *, muted: bool = False) -> None:
        head, tail = label if isinstance(label, tuple) else (label, "")
        content = MenuLabel(head, tail)
        if muted:
            content.add_class("menu-item-muted")
        super().__init__(content)
        self.kind, self.target = kind, target

    @property
    def ident(self) -> tuple[str, object]:
        """What the row stands for, stable across refreshes: accounts by model.key, never by slot."""
        return self.kind, key(self.target.ref) if isinstance(self.target, Row) else self.target


class AccountList(ListView):
    """Account cards whose highlight follows the account (model.key) across refreshes, never the position.
    A plain ListView, as in Claude Swap: the cursor stops at the first and last rows.

    A row whose reading has just updated flashes for FLASH_S (Claude Swap's ``_flash_updated``).
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id, initial_index=None)
        self._lock = asyncio.Lock()
        # Each account's shown reading time (model.key → observed_at), from the last redraw.
        self._stamps: dict[str, float | None] = {}

    async def show(self, rows: list[Row], *, armed: bool, home: str | None = None,
                   stamps: dict[str, float | None] | None = None) -> None:
        """Show `rows`. With `armed`, keep the highlighted account, else stay near its place, else go to `home`.

        `stamps` (model.key → the shown reading's time) flashes each row whose reading changed since
        the last call; the first call sets the baseline, so opening the list flashes nothing.
        """
        async with self._lock:
            await self._show(rows, armed=armed, home=home)
            if stamps is not None:
                self._flash_updated(stamps)

    def _flash_updated(self, stamps: dict[str, float | None]) -> None:
        """Briefly highlight the rows whose reading just advanced."""
        if self._stamps:
            changed = {id_ for id_, stamp in stamps.items() if stamp is not None and stamp != self._stamps.get(id_)}
            for item in self.query(AccountItem):
                if item.key in changed and not item.has_class("flash"):
                    item.add_class("flash")
                    self.set_timer(FLASH_S, partial(item.remove_class, "flash"))
        self._stamps = dict(stamps)

    async def _show(self, rows: list[Row], *, armed: bool, home: str | None) -> None:
        items = [node for node in self.children if isinstance(node, AccountItem)]
        keys = [key(row.ref) for row in rows]
        if keys == [item.key for item in items]:
            for item, row in zip(items, rows):
                item.set_row(row)
            return
        current = self.highlighted_child
        kept = current.key if isinstance(current, AccountItem) else None
        previous = self.index
        await self.clear()
        await self.extend(AccountItem(row) for row in rows)
        if not armed or not rows:
            self.index = None
        elif kept in keys:
            self.index = keys.index(kept)
        elif previous is not None:
            # The highlighted entry changed (a stale selection): stay at its place so the user can choose again.
            self.index = min(previous, len(rows) - 1)
        else:
            self.index = keys.index(home) if home in keys else 0
