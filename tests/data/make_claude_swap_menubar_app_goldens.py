"""Golden outputs from Claude Swap 1.2.0's PURE menu bar display helpers, for Codex Swap's P8b tests
(tests/data/claude_swap_1.2.0_menubar_app.json; read by test_menubar_app.py).

Claude Swap is MIT-licensed (realiti4/claude-swap). Run with its own installed interpreter, isolated,
with a synthetic HOME that cannot be created:

    CLAUDE_SWAP_PY=~/.local/share/uv/tools/claude-swap/bin/python
    env -i HOME=/golden-home PATH=/usr/bin:/bin TZ=UTC "$CLAUDE_SWAP_PY" -I
        tests/data/make_claude_swap_menubar_app_goldens.py tests/data/claude_swap_1.2.0_menubar_app.json

(one command; the second line continues the first).

Only pure functions of their arguments are called, every clock given: ``tightest_pct``,
``_window_pct``, ``_live_countdown``, ``_rolled_weekly_window``, ``_age_text``,
``active_usage_age``, ``health_label``, ``menu_note``, ``usage_summary``,
``format_account_label``, ``_local_part``, ``format_title``, ``format_usage_log`` (windows without a
reset clock: Claude Swap's clock string is its own format), ``_usage_log_key``,
``should_surface_engine_error``, ``parse_switch_history`` and ``engine_exit_applies``. Usage
windows are Claude Swap's dicts (``pct``, ``resets_at``); the test turns each into Codex Swap's
``Quota`` and compares the text.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

assert os.environ.get("HOME") == "/golden-home", "run with HOME=/golden-home"

from claude_swap import menubar as mb  # noqa: E402

out = Path(sys.argv[1])
NOW = 1_900_000_000.0


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def window(pct: float | None, reset_in: float | None) -> dict:
    found: dict = {}
    if pct is not None:
        found["pct"] = pct
    if reset_in is not None:
        found["resets_at"] = iso(NOW + reset_in)
    return found


DAY, HOUR = 86400.0, 3600.0
# name -> Claude Swap's usage value (a dict of windows, a note string, or None)
USAGE = {
    "none": None,
    "note": "token expired",
    "empty": {},
    "five-only": {"five_hour": window(42.4, 2 * HOUR + 13 * 60 + 20)},
    "weekly-only": {"seven_day": window(12.4, 3 * DAY + 4 * HOUR)},
    "both": {"five_hour": window(67.6, 45 * 60 + 30), "seven_day": window(23.0, 5 * DAY + 2 * HOUR)},
    "both-no-resets": {"five_hour": window(10.0, None), "seven_day": window(20.0, None)},
    "under-a-minute": {"five_hour": window(99.9, 30)},
    "five-reset-passed": {"five_hour": window(88.0, -600), "seven_day": window(30.0, DAY)},
    "weekly-reset-passed": {"five_hour": window(5.0, HOUR), "seven_day": window(91.0, -2 * HOUR)},
    "weekly-reset-passed-long-ago": {"seven_day": window(77.0, -9 * DAY)},
    "weekly-ahead-of-pace": {"five_hour": window(20.0, HOUR), "seven_day": window(80.0, 5 * DAY)},
    "weekly-on-pace": {"seven_day": window(30.0, 5 * DAY)},
    "weekly-just-reset": {"seven_day": window(40.0, 6.5 * DAY)},
    "full": {"five_hour": window(100.0, 20 * 60), "seven_day": window(100.0, 6 * DAY)},
    "zero": {"five_hour": window(0.0, 5 * HOUR), "seven_day": window(0.0, 7 * DAY - 1)},
    "pct-missing": {"five_hour": window(None, HOUR), "seven_day": window(50.0, 4 * DAY)},
    "bad-reset": {"five_hour": {"pct": 33.0, "resets_at": "not a time"}},
}
# The measurement time each usage case was fetched at (pace is judged at it).
FETCHED_AT = {"weekly-ahead-of-pace": NOW - 60, "weekly-on-pace": NOW - 60, "weekly-just-reset": NOW - 60,
              "both": NOW - 120}

usage = {}
for name, value in USAGE.items():
    fetched = FETCHED_AT.get(name)
    usage[name] = {
        "value": value,
        "fetched_at": fetched,
        "tightest_pct": mb.tightest_pct(value),
        "five_pct": mb._window_pct(value, "five_hour"),
        "seven_pct": mb._window_pct(value, "seven_day"),
        "summary": mb.usage_summary(value, NOW, fetched),
        "summary_unfetched": mb.usage_summary(value, NOW, None),
        "log_key": list(mb._usage_log_key(value)),
    }

countdown = {}
for seconds in (-5, 0, 0.4, 30, 59, 60, 61, 3599, 3600, 3660, 3 * HOUR + 59 * 60 + 59, DAY - 1, DAY, DAY + 3600 + 59,
                6 * DAY + 23 * HOUR + 59 * 60):
    countdown[str(seconds)] = mb._live_countdown(window(1.0, seconds), NOW)
countdown["missing"] = mb._live_countdown({"pct": 1.0}, NOW)
countdown["not-a-dict"] = mb._live_countdown("text", NOW)

rolled = {}
for name, reset_in in {"future": DAY, "just-passed": -1.0, "passed-2h": -2 * HOUR, "passed-8d": -8 * DAY,
                       "passed-exactly-7d": -7 * DAY, "missing": None}.items():
    value = window(64.0, reset_in)
    result = mb._rolled_weekly_window(value, NOW)
    rolled[name] = {"reset_in": reset_in, "pct": result.get("pct"), "resets_at": result.get("resets_at")}

age = {str(s): mb._age_text(s) for s in (-3, 0, 59, 59.9, 60, 61, 3599, 3600, 3661, 86399, 86400, 90061, 200000)}

health = []
for auto in (False, True):
    for running in (False, True):
        for interval in (30, 60, 300):
            for usage_age in (None, 0.0, 59.0, 600.0, 900.0, 901.0, 1000.0, 3 * 300 + 1, 7200.0):
                label, attention = mb.health_label(auto_enabled=auto, engine_running=running, usage_age=usage_age,
                                                   refresh_interval=interval)
                health.append({"auto": auto, "running": running, "interval": interval, "age": usage_age,
                               "label": label, "attention": attention})


def snap_row(active: bool, fetched_at: float | None) -> tuple:
    return (1, "a@example.test", active, None, None, None, False, fetched_at, None, False)


active_age = {
    "no-accounts": mb.active_usage_age({"accounts": []}, NOW),
    "active-fresh": mb.active_usage_age({"accounts": [snap_row(False, NOW - 5), snap_row(True, NOW - 125)]}, NOW),
    "active-unread": mb.active_usage_age({"accounts": [snap_row(True, None)]}, NOW),
    "active-in-future": mb.active_usage_age({"accounts": [snap_row(True, NOW + 50)]}, NOW),
    "no-active": mb.active_usage_age({"accounts": [snap_row(False, NOW - 5)]}, NOW),
}

notes = {text: mb.menu_note(text) for text in (
    "token expired",
    "re-login needed \u2014 sign in again: coswap add 3",
    "token expired \u2014 refreshed when a router next uses it, or by a live auto-switch loop; retries automatically",
    "x" * 40, "x" * 41, "y" * 39 + " " + "z" * 10,
    "  padded state  \u2014 remedy",
    "no dash - just a hyphen that is long enough to be cut off here",
)}

labels = []
for num, email, value_name, alias, disabled in (
        (1, "alice@example.test", "both", None, False),
        (2, "bob@example.test", "note", "work", False),
        (3, "carol@example.test", "none", None, True),
        (12, "dave@example.test", "weekly-ahead-of-pace", "", True),
        (4, "erin@example.test", "five-only", "home", True)):
    value = USAGE[value_name]
    labels.append({"num": num, "email": email, "usage": value_name, "alias": alias, "disabled": disabled,
                   "label": mb.format_account_label(num, email, value, NOW, alias=alias, disabled=disabled,
                                                    fetched_at=FETCHED_AT.get(value_name))})

local_parts = {email: mb._local_part(email) for email in (
    "alice@example.test", "twelvechars@x.y", "thirteenchars@x.y", "averyveryverylongname@example.test", "noat",
    "", "@leading")}

titles = []
for email in (None, "alice@example.test", "averyveryverylongname@example.test"):
    for value_name in ("both", "none", "note", "five-only", "weekly-reset-passed", "pct-missing"):
        for show in (True, False):
            for pct in mb.TITLE_PCT_CHOICES:
                for alias in (None, "work"):
                    for attention in (False, True):
                        settings = mb.MenuBarSettings(show_account_name=show, title_pct=pct)
                        titles.append({
                            "email": email, "usage": value_name, "show": show, "title_pct": pct, "alias": alias,
                            "attention": attention,
                            "title": mb.format_title(email, USAGE[value_name], settings, NOW, alias=alias,
                                                     attention=attention)})

usage_log = {name: mb.format_usage_log("a@example.test", value) for name, value in {
    "both": {"five_hour": {"pct": 40.4}, "seven_day": {"pct": 12.6}},
    "five-only": {"five_hour": {"pct": 99.5}},
    "weekly-only": {"seven_day": {"pct": 0.0}},
    "none": None, "note": "token expired", "empty": {}, "pct-missing": {"five_hour": {"resets_at": iso(NOW)}},
}.items()}


class Event:
    def __init__(self, message: object) -> None:
        self.message = message


surfaced_state: dict = {}
surfacing = []
for at, message in ((0.0, "could not freshen any candidate (network?)"), (10.0, "could not freshen any candidate (network?)"),
                    (20.0, "pid 123 owns the pins"), (30.0, "pid 456 owns the pins"), (40.0, ""), (50.0, None),
                    (3599.0, "could not freshen any candidate (network?)"),
                    (3600.0, "could not freshen any candidate (network?)"),
                    (3605.0, "could not freshen any candidate (network?)"),
                    (3620.0, "pid 789 owns the pins"), (3630.0, "unexpected KeyError")):
    shown = mb.should_surface_engine_error(Event(message), surfaced_state, at)
    surfacing.append({"at": at, "message": message, "surfaced": shown, "table": dict(sorted(surfaced_state.items()))})

LOG = "\n".join([
    "2026-11-30 09:58:01,123 - INFO - Updated config file",
    "2026-11-30 09:58:01,456 - INFO - Switched from account 1 to 2",
    "2026-11-30 10:02:13,001 - WARNING - Usage fetch failed for account #3: http-500",
    "2026-11-30 10:06:59,999 - INFO - Switched from account 2 to 3",
    "garbage line Switched from account 9 to 8 without a stamp",
    "2026-11-30 10:07:00,000 - INFO - Activated account 4 (no prior live account)",
    "2026-11-30 10:10:00,000 - INFO - Switched from account 10 to 11",
    "2026-11-30 10:10:30,000 - INFO - Switched from account x to 2",
    "",
] + [f"2026-12-01 0{i}:00:00,000 - INFO - Switched from account {i} to {i + 1}" for i in range(1, 10)])
history = {"log": LOG, "default": mb.parse_switch_history(LOG), "limit-3": mb.parse_switch_history(LOG, 3),
           "empty": mb.parse_switch_history("")}

marker = object()
exit_applies = {"same": mb.engine_exit_applies(marker, marker), "other": mb.engine_exit_applies(marker, object()),
                "none-current": mb.engine_exit_applies(None, marker)}
stopped = mb.EngineStoppedEvent(marker)
stopped_error = mb.EngineStoppedEvent(marker, "RuntimeError: boom")

constants = {
    "ICON": mb.ICON, "REFRESH_CHOICES": list(mb.REFRESH_CHOICES), "AUTO_THRESHOLD_CHOICES": list(mb.AUTO_THRESHOLD_CHOICES),
    "TITLE_PCT_CHOICES": list(mb.TITLE_PCT_CHOICES), "SWITCH_HISTORY_LIMIT": mb.SWITCH_HISTORY_LIMIT,
    "ENGINE_ERROR_REPEAT_S": mb.ENGINE_ERROR_REPEAT_S, "MENU_NOTE_LIMIT": mb.MENU_NOTE_LIMIT,
    "STALE_REFRESH_INTERVALS": mb.STALE_REFRESH_INTERVALS, "STALE_USAGE_FLOOR_S": mb.STALE_USAGE_FLOOR_S,
    "EngineStoppedEvent.kind": mb.EngineStoppedEvent.kind, "EngineStoppedEvent.human": stopped.human(),
    "EngineStoppedEvent.human(error)": stopped_error.human(), "EMPTY_SNAPSHOT": mb.EMPTY_SNAPSHOT,
    "MenuBarSettings": asdict(mb.MenuBarSettings()),
}

out.write_text(json.dumps({
    "source": "claude-swap 1.2.0 (realiti4/claude-swap, MIT): menubar.py pure display helpers",
    "generated_with": f"Python {sys.version.split()[0]}, HOME=/golden-home, TZ=UTC, now={NOW}",
    "now": NOW, "constants": constants, "usage": usage, "countdown": countdown, "rolled": rolled, "age": age,
    "health": health, "active_usage_age": active_age, "menu_note": notes, "account_labels": labels,
    "local_part": local_parts, "titles": titles, "usage_log": usage_log, "engine_errors": surfacing,
    "switch_history": history, "engine_exit_applies": exit_applies,
}, indent=1, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")
print(f"wrote {out}")
