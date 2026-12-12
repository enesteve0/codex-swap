"""The menu bar app (P8b), ported from Claude Swap 1.2.0's menubar.py and snapshot_source.py.

- The pure display helpers are compared with what Claude Swap's own functions returned for the same
  inputs (tests/data/claude_swap_1.2.0_menubar_app.json), each usage dict turned into Codex's Quota.
- The menu model (``MenuBar.build``) and every click run against a fixture pool in the temporary home,
  through the same switcher paths as the commands; a FakeUI records what reaches the screen.
- The hosted engine is a live AutoSwitchEngine over the fixture pool (autoswitch_fixtures.Harness:
  fake usage requests and refresh), so each stop path's pin hand-back is checked in the pool file.
- The rumps binding runs against tests/rumps_fake.py; conftest refuses the real rumps and AppKit.
- The signal paths also run in a child process (menubar_child.py), whose main thread stays in C as it
  would in Cocoa's run loop.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import rumps_fake
from autoswitch_fixtures import (Clock, Harness, Reading, account, keyof, pinned_name, pool, pool_bytes, seed, state,
                                 stop_all_engines, write_pool)
from codex_swap import autoswitch, cli as cli_module, data_paths, launch_agent, menubar, sessions, usage_store
from codex_swap.autoswitch import ErrorEvent, SwitchEvent
from codex_swap.cli import main
from codex_swap.fsutil import atomic_write_json
from codex_swap.local import LocalBackend
from codex_swap.menubar import Item, MenuBar, MenuBarSettings
from codex_swap.model import Quota, Window, key, ref
from codex_swap.settings import load_settings
from codex_swap.usage import FetchOutcome
from test_autoswitch_owner import owner_record, restored_to

GOLDEN = json.loads((Path(__file__).parent / "data" / "claude_swap_1.2.0_menubar_app.json").read_text(encoding="utf-8"))
NOW = GOLDEN["now"]
SWITCH_TO_B = {"a": (92, 10), "b": (10, 10), "c": (40, 10)}
CHILD = Path(__file__).with_name("menubar_child.py")


@pytest.fixture(autouse=True)
def failing_usage_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The menu's passes use the real usage store: a request that is due fails with an HTTP 500."""
    monkeypatch.setattr(usage_store, "fetch_outcomes", lambda accounts, *a, **k: {
        key(ref(row)): FetchOutcome(error="http-500") for row in accounts})


BARS: list[MenuBar] = []


@pytest.fixture(autouse=True)
def no_engine_outlives_its_test() -> Any:
    yield
    while BARS:
        bar = BARS.pop()
        bar.stop_engine()
        bar._await_handbacks(15)
    stop_all_engines()


# ---------------------------------------------------------------------------
# Claude Swap's pure helpers, on Codex's Quota
# ---------------------------------------------------------------------------


def window_of(value: object) -> Window | None:
    if not isinstance(value, dict) or not isinstance(value.get("pct"), (int, float)):
        return None
    reset = None
    if isinstance(value.get("resets_at"), str):
        try:
            reset = datetime.fromisoformat(value["resets_at"]).timestamp() * 1000
        except ValueError:
            reset = None
    return Window(float(value["pct"]), reset)


def quota_of(value: object) -> Any:
    """Claude Swap's usage value as Codex's: a dict of windows becomes a Quota; a note or None stays."""
    if not isinstance(value, dict):
        return value
    return Quota(observed_at=NOW * 1000, five_hour=window_of(value.get("five_hour")),
                 weekly=window_of(value.get("seven_day")))


def test_the_constants_are_claude_swaps() -> None:
    constants = GOLDEN["constants"]
    assert menubar.ICON == constants["ICON"] == "\u21c4"
    assert list(menubar.REFRESH_CHOICES) == constants["REFRESH_CHOICES"]
    assert list(menubar.AUTO_THRESHOLD_CHOICES) == constants["AUTO_THRESHOLD_CHOICES"]
    assert list(menubar.TITLE_PCT_CHOICES) == constants["TITLE_PCT_CHOICES"]
    assert menubar.SWITCH_HISTORY_LIMIT == constants["SWITCH_HISTORY_LIMIT"]
    assert menubar.ENGINE_ERROR_REPEAT_S == constants["ENGINE_ERROR_REPEAT_S"]
    assert menubar.MENU_NOTE_LIMIT == constants["MENU_NOTE_LIMIT"]
    assert menubar.STALE_REFRESH_INTERVALS == constants["STALE_REFRESH_INTERVALS"]
    assert menubar.STALE_USAGE_FLOOR_S == constants["STALE_USAGE_FLOOR_S"]
    stopped = menubar.EngineStoppedEvent(object())
    assert (stopped.kind, stopped.human()) == (constants["EngineStoppedEvent.kind"], constants["EngineStoppedEvent.human"])
    assert menubar.EngineStoppedEvent(object(), "RuntimeError: boom").human() == constants["EngineStoppedEvent.human(error)"]


@pytest.mark.parametrize("name", sorted(GOLDEN["usage"]))
def test_the_usage_helpers_match_claude_swaps(name: str) -> None:
    case = GOLDEN["usage"][name]
    usage = quota_of(case["value"])
    assert menubar.tightest_pct(usage) == case["tightest_pct"]
    assert menubar._window_pct(usage, "five_hour") == case["five_pct"]
    assert menubar._window_pct(usage, "weekly") == case["seven_pct"]
    assert menubar.usage_summary(usage, NOW, case["fetched_at"]) == case["summary"]
    assert menubar.usage_summary(usage, NOW, None) == case["summary_unfetched"]
    assert list(menubar._usage_log_key(usage)) == case["log_key"]


def test_the_countdown_matches_claude_swaps() -> None:
    for name, expected in GOLDEN["countdown"].items():
        if name == "missing":
            window: Window | None = Window(1.0, None)
        elif name == "not-a-dict":
            window = None
        else:
            window = Window(1.0, (NOW + float(name)) * 1000)
        assert menubar._live_countdown(window, NOW) == expected, name


def test_a_passed_weekly_reset_rolls_forward_as_claude_swaps() -> None:
    for name, case in GOLDEN["rolled"].items():
        reset = None if case["reset_in"] is None else (NOW + case["reset_in"]) * 1000
        rolled = menubar._rolled_weekly_window(Window(64.0, reset), NOW)
        assert rolled is not None and rolled.used_percent == case["pct"], name
        expected = None if case["resets_at"] is None else datetime.fromisoformat(case["resets_at"]).timestamp()
        assert (None if rolled.reset_at_ms is None else rolled.reset_at_ms / 1000) == expected, name


def test_a_weekly_window_rolls_by_the_length_the_workspace_reported() -> None:
    """Codex: the cadence is the reported window length when there is one (Claude Swap: a fixed week)."""
    rolled = menubar._rolled_weekly_window(Window(80.0, (NOW - 10) * 1000, 6 * 86400), NOW)
    assert rolled == Window(0.0, (NOW - 10 + 6 * 86400) * 1000) and rolled.length_seconds == 6 * 86400


def test_the_age_and_health_rows_match_claude_swaps() -> None:
    for seconds, expected in GOLDEN["age"].items():
        assert menubar._age_text(float(seconds)) == expected, seconds
    for case in GOLDEN["health"]:
        assert menubar.health_label(auto_enabled=case["auto"], engine_running=case["running"], usage_age=case["age"],
                                    refresh_interval=case["interval"]) == (case["label"], case["attention"]), case


def menu_account(active: bool, fetched_at: float | None, slot: int = 1) -> menubar.MenuAccount:
    return menubar.MenuAccount(slot=slot, email="a@example.test", active=active, display=None, last_good=None,
                               alias="", disabled=False, fetched_at=fetched_at, ref=ref(account("a")))


def test_the_active_usage_age_matches_claude_swaps() -> None:
    snapshots = {
        "no-accounts": [], "active-fresh": [menu_account(False, NOW - 5), menu_account(True, NOW - 125, 2)],
        "active-unread": [menu_account(True, None)], "active-in-future": [menu_account(True, NOW + 50)],
        "no-active": [menu_account(False, NOW - 5)],
    }
    for name, accounts in snapshots.items():
        assert menubar.active_usage_age(menubar.MenuSnapshot(tuple(accounts)), NOW) == \
            GOLDEN["active_usage_age"][name], name


def test_the_row_text_matches_claude_swaps() -> None:
    for note, expected in GOLDEN["menu_note"].items():
        assert menubar.menu_note(note) == expected, note
    for case in GOLDEN["account_labels"]:
        usage = GOLDEN["usage"][case["usage"]]
        assert menubar.format_account_label(case["num"], case["email"], quota_of(usage["value"]), NOW,
                                            alias=case["alias"], disabled=case["disabled"],
                                            fetched_at=usage["fetched_at"]) == case["label"]
    for email, expected in GOLDEN["local_part"].items():
        assert menubar._local_part(email) == expected, email


def test_the_title_matches_claude_swaps() -> None:
    assert len(GOLDEN["titles"]) == 576
    for case in GOLDEN["titles"]:
        settings = MenuBarSettings(show_account_name=case["show"], title_pct=case["title_pct"])
        usage = quota_of(GOLDEN["usage"][case["usage"]]["value"])
        assert menubar.format_title(case["email"], usage, settings, NOW, alias=case["alias"],
                                    attention=case["attention"]) == case["title"], case


def test_the_usage_log_matches_claude_swaps_but_names_the_slot() -> None:
    """Codex Swap's log holds no email: the line names the account by its slot, as its other lines do."""
    values = {"both": {"five_hour": {"pct": 40.4}, "seven_day": {"pct": 12.6}}, "five-only": {"five_hour": {"pct": 99.5}},
              "weekly-only": {"seven_day": {"pct": 0.0}}, "none": None, "note": "token expired", "empty": {},
              "pct-missing": {"five_hour": {"resets_at": "2030-03-17T17:46:40+00:00"}}}
    for name, expected in GOLDEN["usage_log"].items():
        found = menubar.format_usage_log(7, quota_of(values[name]), NOW)
        assert found == (None if expected is None else expected.replace("usage a@example.test:", "usage account #7:"))


def test_a_usage_log_line_carries_each_reset_clock() -> None:
    from codex_swap.format import clock_text
    now = time.time()
    quota = Quota(observed_at=now * 1000, five_hour=Window(40.0, (now + 3600) * 1000), weekly=Window(12.0, None))
    assert menubar.format_usage_log(2, quota, now) == (
        f"usage account #2: 5h 40% (resets {clock_text((now + 3600) * 1000, now * 1000)}) \u00b7 7d 12%")


def test_engine_errors_surface_once_an_hour_as_claude_swaps() -> None:
    class Event:
        def __init__(self, message: object) -> None:
            self.message = message

    surfaced: dict[str, float] = {}
    for step in GOLDEN["engine_errors"]:
        assert menubar.should_surface_engine_error(Event(step["message"]), surfaced, step["at"]) == step["surfaced"]
        assert dict(sorted(surfaced.items())) == step["table"]


def test_switch_history_and_engine_exits_match_claude_swaps() -> None:
    history = GOLDEN["switch_history"]
    assert menubar.parse_switch_history(history["log"]) == history["default"]
    assert menubar.parse_switch_history(history["log"], 3) == history["limit-3"]
    assert menubar.parse_switch_history("") == history["empty"]
    marker = object()
    assert [menubar.engine_exit_applies(marker, marker), menubar.engine_exit_applies(marker, object()),
            menubar.engine_exit_applies(None, marker)] == [GOLDEN["engine_exit_applies"][k]
                                                          for k in ("same", "other", "none-current")]


def test_percentages_round_half_up_as_every_other_codex_swap_surface() -> None:
    """Claude Swap formats with ``:.0f`` (12.5 shows 12); `coswap list` and the dashboard round half
    up (format.whole_percent), and the menu agrees with them."""
    quota = Quota(observed_at=NOW * 1000, five_hour=Window(12.5, None), weekly=Window(0.5, None))
    assert menubar.usage_summary(quota, NOW) == "5h 13% \u00b7 7d 1%"
    assert menubar.format_title("a@example.test", quota, MenuBarSettings(), NOW) == "\u21c4 a \u00b7 13% \u00b7 1%"


# ---------------------------------------------------------------------------
# Add account's command and Open full log
# ---------------------------------------------------------------------------


def unescape_applescript(literal: str) -> str:
    assert literal.startswith('"') and literal.endswith('"')
    body, out, i = literal[1:-1], [], 0
    while i < len(body):
        if body[i] == "\\":
            out.append({"n": "\n", "r": "\r", "t": "\t"}.get(body[i + 1], body[i + 1]))
            i += 2
        else:
            assert body[i] != '"', "an unescaped quote ends the literal early"
            out.append(body[i])
            i += 1
    return "".join(out)


ODD = "it's a \"dir\" with $HOME `x` \\ and spaces"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells and signals")
def test_the_add_command_carries_the_profile_and_survives_the_shell(tmp_path: Path) -> None:
    """The command runs in a login shell that does not inherit the menu bar's environment: the
    profile variables are set again (or unset when the worker has none), every word quoted."""
    folder = tmp_path / ODD
    folder.mkdir()
    script = folder / "print args.py"
    script.write_text("import json, os, sys\nprint(json.dumps({'argv': sys.argv[1:], 'env': {k: os.environ.get(k) "
                      "for k in ('CODEX_HOME', 'CODEX_MULTI_AUTH_DIR', 'XDG_DATA_HOME')}}))\n")
    environ = {"CODEX_HOME": f"/profiles/{ODD}", "XDG_DATA_HOME": ""}
    command = menubar.add_account_command([sys.executable, str(script)], environ)
    assert command.startswith("/usr/bin/env -u CODEX_MULTI_AUTH_DIR ")
    assert shlex.split(command) == ["/usr/bin/env", "-u", "CODEX_MULTI_AUTH_DIR", f"CODEX_HOME=/profiles/{ODD}",
                                    "XDG_DATA_HOME=", sys.executable, str(script), "add"]
    shell_env = dict(os.environ, CODEX_MULTI_AUTH_DIR="/elsewhere", CODEX_HOME="/elsewhere", XDG_DATA_HOME="/x")
    done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, env=shell_env, check=True)
    assert json.loads(done.stdout) == {"argv": ["add"], "env": {"CODEX_HOME": f"/profiles/{ODD}",
                                                                "CODEX_MULTI_AUTH_DIR": None, "XDG_DATA_HOME": ""}}


def test_terminal_runs_the_command_through_an_applescript_literal() -> None:
    command = menubar.add_account_command(["/opt/my tools/coswap"], {"CODEX_HOME": ODD + "\nline"})
    argv = menubar.terminal_argv(command)
    assert argv[:3] == ["osascript", "-e", 'tell application "Terminal"']
    assert argv[3] == "-e" and argv[4].startswith("do script \"") and argv[5:] == ["-e", "activate", "-e", "end tell"]
    assert unescape_applescript(argv[4].removeprefix("do script ")) == command
    assert "\n" not in argv[4]


def test_open_full_log_reveals_the_log_or_its_folder(tmp_path: Path) -> None:
    log = tmp_path / "codex-swap.log"
    assert menubar.open_log_argv(log) == ["open", "-R", str(tmp_path)]
    log.write_text("x")
    assert menubar.open_log_argv(log) == ["open", "-R", str(log)]


# ---------------------------------------------------------------------------
# The app over a fixture pool
# ---------------------------------------------------------------------------


class FakeUI:
    """Records what the app asks of the screen; ``answers`` are the next alerts' results (1 = OK)."""

    def __init__(self, bar: MenuBar | None = None) -> None:
        self.bar = bar
        self.rebuilds = 0
        self.health_titles: list[str] = []
        self.intervals: list[int] = []
        self.notes: list[tuple[str, str]] = []
        self.alerts: list[dict[str, Any]] = []
        self.answers: list[int] = []
        self.quits = 0
        self.on_quit: Callable[[], None] | None = None

    def rebuild(self) -> None:
        self.rebuilds += 1

    def set_health_title(self, text: str) -> None:
        self.health_titles.append(text)

    def set_refresh_interval(self, seconds: int) -> None:
        self.intervals.append(seconds)

    def notify(self, subtitle: str, message: str) -> None:
        self.notes.append((subtitle, message))

    def alert(self, message: str, *, title: str = menubar.APP_NAME, ok: str | None = None,
              cancel: str | None = None) -> int:
        self.alerts.append({"title": title, "message": message, "ok": ok, "cancel": cancel})
        return self.answers.pop(0) if self.answers else 0

    def quit(self) -> None:
        if self.on_quit is not None:
            self.on_quit()
        self.quits += 1


class Runner:
    """A recording stand-in for menubar.RUNNER (osascript, open)."""

    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode

    def __call__(self, argv: Any, timeout: float | None = None) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), self.returncode, "", "")


class Engines:
    """The menu bar's engine factory in tests: a live engine over the fixture pool, with the Harness's
    fake usage requests and refresh. ``gate`` (when set) holds the engine thread in its next poll
    after a switch, so a test can act while it is mid-tick."""

    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock or Clock(time.time())
        self.built: list[Harness] = []
        self.gate: threading.Event | None = None
        self.held = threading.Event()
        self.crash_after_switch = False

    def __call__(self, on_event: Callable[[Any], None]) -> Any:
        # The saved settings, as the production factory reads them, on a fast cadence.
        harness = Harness(clock=self.clock, settings=replace(load_settings(), interval_seconds=0.05))
        switched = threading.Event()

        def forward(event: Any) -> None:
            on_event(event)
            if isinstance(event, SwitchEvent):
                switched.set()
            elif switched.is_set() and self.crash_after_switch:
                raise RuntimeError("the frontend broke: /private/raw/detail")
            elif switched.is_set() and event.kind == "poll":
                if self.gate is not None:
                    self.held.set()
                    self.gate.wait(15)

        harness.on_event = forward
        self.built.append(harness)
        return harness.engine


def make_bar(*, engines: Engines | None = None, runner: Runner | None = None, environ: dict | None = None,
             program: list[str] | None = None, spawn: Any = None, exits: list[int] | None = None) -> tuple[MenuBar, FakeUI]:
    bar = MenuBar(LocalBackend(), engine_factory=engines, runner=runner, environ=environ or {}, program=program,
                  spawn=spawn or (lambda target, name: target()),
                  exit_process=(exits.append if exits is not None else _no_exit))
    ui = FakeUI(bar)
    bar.attach(ui)
    BARS.append(bar)
    return bar, ui


def _no_exit(code: int) -> None:
    raise AssertionError(f"the menu bar tried to exit ({code})")


def lines(items: list[Item | None], depth: int = 0) -> list[str]:
    """The menu as indented lines: "---" a separator, "[x]" checked, "(-)" without an action."""
    out: list[str] = []
    for item in items:
        if item is None:
            out.append("  " * depth + "---")
            continue
        mark = "[x] " if item.checked else ""
        grey = " (-)" if item.action is None and item.children is None else ""
        out.append("  " * depth + f"{mark}{item.title}{grey}")
        if item.children is not None:
            out.extend(lines(item.children, depth + 1))
    return out


def find(items: list[Item | None], *path: str) -> Item:
    """The item at ``path`` (titles, or a regex prefixed with "~")."""
    current: list[Item | None] = items
    found: Item | None = None
    for step in path:
        def matches(item: Item) -> bool:
            return bool(re.fullmatch(step[1:], item.title)) if step.startswith("~") else item.title == step
        found = next((item for item in current if item is not None and matches(item)), None)
        assert found is not None, f"no {step!r} in {lines(current)}"
        current = found.children or []
    assert found is not None
    return found


def assert_lines(found: list[str], expected: list[str]) -> None:
    """Every line matches its anchored pattern (whole-line regexes)."""
    assert len(found) == len(expected), "\n".join(found)
    for line, pattern in zip(found, expected):
        assert re.fullmatch(pattern, line), f"{line!r} !~ {pattern!r}\n" + "\n".join(found)


def menubar_settings(**values: Any) -> None:
    MenuBarSettings(**values).save(data_paths.menubar_settings_path())


def seed_now(readings: dict) -> None:
    seed(Clock(time.time()), readings)


COUNTDOWN = r"\d+(d \d+h|h \d+m|m)"

FULL_MENU_TAIL = [
    r"---", r"Rotate to next", r"Switch to best", r"Next available", r"---", "Add account\u2026",
    r"Disable / enable account",
]


def test_with_no_accounts_the_menu_says_so() -> None:
    bar, _ = make_bar()
    bar.refresh_async()
    menu = bar.build()
    assert menu.title == "\u21c4"
    assert_lines(lines(menu.items), [
        r"Auto-switch off \u00b7 no usage reading yet \(-\)", r"---", r"No managed accounts \(-\)", *FULL_MENU_TAIL,
        r"  No managed accounts \(-\)", r"Remove account", r"  No managed accounts \(-\)", r"Switch history",
        r"  No switches logged yet \(-\)", r"  ---", "  Open full log\u2026", r"---", r"Settings",
        r"  \[x\] Show account name in menu bar", r"  Title percentage", r"    None", r"    Session \(5h\)",
        r"    Weekly \(7d\)", r"    \[x\] Both \(5h \u00b7 7d\)", r"  Refresh interval", r"    30 seconds",
        r"    \[x\] 60 seconds", r"    5 minutes", r"  Auto-switch accounts", r"  Auto-switch threshold", r"    80%",
        r"    \[x\] 90%", r"    95%", r"    98%", r"  ---", r"  Start at login", r"Refresh now", r"Quit"])


def test_one_account_titles_the_menu_bar_with_its_name_and_both_windows() -> None:
    write_pool("a")
    seed_now({"a": Reading(42.4, 12.6, five_reset=2 * 3600 + 630, weekly_reset=3 * 86400 + 1830)})
    bar, _ = make_bar()
    bar.refresh_async()
    menu = bar.build()
    assert menu.title == "\u21c4 a \u00b7 42% \u00b7 13%"
    assert_lines(lines(menu.items)[:3], [r"Auto-switch off \u00b7 usage read just now \(-\)", r"---",
                                         r"\[x\] 1  a@example\.test  5h 42% \(2h 10m\) \u00b7 7d 13% \(3d 0h\)"])


def test_many_accounts_show_aliases_disabled_sign_in_and_sessions(temp_home: Path) -> None:
    """Disabled and needs-sign-in rows show their state, with the remedy as the tooltip; a row whose
    account a `coswap run` session holds looks like any other (Claude Swap's menu shows no sessions)."""
    rows = [account("a"), account("b", enabled=False), account("c", authInvalidatedAt=1), account("d")]
    write_pool(rows, pinnedAccountIndex=3, activeIndex=3)
    seed_now({"a": (20, 5), "d": (55, 70)})
    LocalBackend().set_alias(ref(account("d")), "work")
    entry = sessions.register(str(temp_home), keyof("a"), pid=os.getppid())
    try:
        bar, _ = make_bar()
        bar.refresh_async()
        menu = bar.build()
    finally:
        sessions.unregister(entry)
    assert menu.title == "\u21c4 work \u00b7 55% \u00b7 70%"
    assert_lines(lines(menu.items)[2:6], [
        rf"1  a@example\.test  5h 20% \({COUNTDOWN}\) \u00b7 7d 5% \({COUNTDOWN}\)",
        r"2  b@example\.test  \(disabled\)  disabled",
        r"3  c@example\.test  re-login needed",
        rf"\[x\] 4  work  \(d@example\.test\)  5h 55% \({COUNTDOWN}\) \u00b7 7d 70% \({COUNTDOWN}\)"])
    assert find(menu.items, "~2  b@.*").tooltip == "disabled \u2014 not read until it is enabled"
    assert find(menu.items, "~3  c@.*").tooltip == "re-login needed \u2014 sign in again: coswap add 3"
    assert find(menu.items, "~1  a@.*").tooltip is None
    assert [item.title for item in find(menu.items, "Remove account").children or []] == [
        "1  a@example.test", "2  b@example.test", "3  c@example.test", "4  work  (d@example.test)"]
    toggles = find(menu.items, "Disable / enable account").children or []
    assert [(item.title, item.checked) for item in toggles if item] == [
        ("1  a@example.test", False), ("2  b@example.test", True), ("3  c@example.test", False),
        ("4  work  (d@example.test)", False)]


def test_a_login_the_usage_endpoint_refused_shows_its_state_and_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """The usage endpoint refused b, c, d and e when the menu read them: each row names the state in
    place of its old figures, and the tooltip gives the fix and the server's code."""
    from codex_swap.usage import classify_auth
    bodies = {"ws-b": (401, {"error": {"message": "Encountered invalidated oauth token for user, failing request",
                                       "type": None, "code": "token_revoked", "param": None}, "status": 401}),
              "ws-c": (402, {"detail": {"code": "deactivated_workspace"}}),
              "ws-d": (401, {"code": "account_suspended"}), "ws-e": (401, {})}

    def refusing(accounts: list[dict], *_: Any, **__: Any) -> dict[str, FetchOutcome]:
        found = {}
        for row in accounts:
            status, body = bodies[row["accountId"]]
            kind, code = classify_auth(status, json.dumps(body).encode())
            found[key(ref(row))] = FetchOutcome(error=kind, code=code)
        return found

    monkeypatch.setattr(usage_store, "fetch_outcomes", refusing)
    write_pool([account(name) for name in "abcde"])
    old = Reading(0, 0, age=3000, next_poll=-60)
    seed_now({"a": (20, 5), "b": old, "c": old, "d": old, "e": old})
    bar, _ = make_bar()
    bar.refresh_async()
    menu = bar.build()
    assert_lines(lines(menu.items)[2:7], [
        rf"\[x\] 1  a@example\.test  5h 20% \({COUNTDOWN}\) \u00b7 7d 5% \({COUNTDOWN}\)",
        r"2  b@example\.test  Needs sign-in",
        r"3  c@example\.test  Workspace disabled",
        r"4  d@example\.test  Account deactivated",
        r"5  e@example\.test  Login refused"])
    assert find(menu.items, "~2  b@.*").tooltip == "Needs sign-in \u2014 coswap add 2 (token_revoked)"
    assert find(menu.items, "~3  c@.*").tooltip == ("Workspace disabled \u2014 the server reports this workspace "
                                                     "deactivated (deactivated_workspace)")
    assert find(menu.items, "~4  d@.*").tooltip == ("Account deactivated \u2014 sign in again with coswap add 4 "
                                                     "(account_suspended)")
    assert find(menu.items, "~5  e@.*").tooltip == ("Login refused \u2014 retried less often; if it lasts, sign in "
                                                     "again: coswap add 5")


def test_an_expired_token_dates_its_last_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """The health row dates the active account's last real reading, also while its token is expired
    (the router refreshes it on its next request)."""
    write_pool([account("a", expiresAt=1)])
    seed_now({"a": Reading(30, 30, age=20 * 60)})
    bar, _ = make_bar()
    bar.refresh_async()
    label, attention = bar.health()
    assert (label, attention) == ("Auto-switch off \u00b7 usage stale, read 20m ago", False)
    assert re.fullmatch(r"\[x\] 1  a@example\.test  token expired", lines(bar.build().items)[2])


def test_a_failed_read_with_no_reading_has_no_usage_age() -> None:
    write_pool("a")
    bar, _ = make_bar()
    bar.refresh_async()  # the fake request fails: an attempt, never a reading
    assert bar.health() == ("Auto-switch off \u00b7 no usage reading yet", False)
    assert lines(bar.build().items)[2] == "[x] 1  a@example.test  usage unavailable"


# Clicks


def account_item(bar: MenuBar, slot: int) -> Item:
    return find(bar.build().items, f"~(\\[x\\] )?{slot}  .*")


def test_clicking_an_account_pins_it_through_the_switch_command() -> None:
    from codex_swap.logging_config import setup_logging
    setup_logging()  # as cli.main does for the menu bar's process
    write_pool()
    seed_now(SWITCH_TO_B)
    bar, ui = make_bar()
    bar.refresh_async()
    account_item(bar, 3).action()  # type: ignore[misc]
    assert pinned_name() == "c" and pool()["affinityGeneration"] == 6
    assert ui.notes == [("Account switched", "Managed Codex sessions use the new account from their next request \u2014 "
                                             "no restart needed.")]
    assert re.search(r"(?m) - INFO - Switched from account 1 to 3$", data_paths.log_path().read_text())
    account_item(bar, 3).action()  # type: ignore[misc]
    assert ui.notes[-1] == ("No switch", "Already on Account-3 (c@example.test)")


def test_rotate_best_and_next_available_are_the_switch_commands() -> None:
    write_pool()
    seed_now({"a": (50, 10), "b": (100, 10), "c": (5, 10)})
    bar, ui = make_bar()
    bar.refresh_async()
    find(bar.build().items, "Rotate to next").action()  # type: ignore[misc]
    assert pinned_name() == "b"
    find(bar.build().items, "Next available").action()  # type: ignore[misc]
    assert pinned_name() == "c", "b is at its limit, so next-available skips to c"
    find(bar.build().items, "Switch to best").action()  # type: ignore[misc]
    assert ui.notes[-1] == ("No switch", "Already on the account with the most remaining quota (Account-3).")
    LocalBackend().change("switch", ref(account("a")))
    find(bar.build().items, "Switch to best").action()  # type: ignore[misc]
    assert pinned_name() == "c"
    assert [subtitle for subtitle, _ in ui.notes] == ["Account switched", "Account switched", "No switch",
                                                      "Account switched"]


def test_a_click_after_a_reorder_is_refused_and_writes_nothing() -> None:
    """Slots are positions: if the slot the menu showed holds another account now, the click must not
    act on it."""
    write_pool()
    bar, ui = make_bar()
    bar.refresh_async()
    item = account_item(bar, 2)
    LocalBackend().swap(ref(account("a")), ref(account("b")))
    before = pool_bytes()
    item.action()  # type: ignore[misc]
    assert pool_bytes() == before
    assert ui.alerts == [{"title": "codex-swap", "message": menubar.MENU_STALE, "ok": None, "cancel": None}]


def test_remove_asks_first_and_removes_only_on_ok(temp_home: Path) -> None:
    write_pool()
    bar, ui = make_bar()
    bar.refresh_async()
    item = find(bar.build().items, "Remove account", "2  b@example.test")
    ui.answers = [0]
    item.action()  # type: ignore[misc]
    assert [row["accountId"] for row in pool()["accounts"]] == ["ws-a", "ws-b", "ws-c"]
    ui.answers = [1]
    item.action()  # type: ignore[misc]
    assert [row["accountId"] for row in pool()["accounts"]] == ["ws-a", "ws-c"]
    assert [alert["title"] for alert in ui.alerts] == ["Remove account", "Remove account"]
    assert ui.alerts[0] == {"title": "Remove account", "message": "Remove account 2?", "ok": "Remove", "cancel": "Cancel"}


def test_remove_is_refused_while_a_run_session_holds_the_account(temp_home: Path) -> None:
    write_pool()
    bar, ui = make_bar()
    bar.refresh_async()
    entry = sessions.register(str(temp_home), keyof("b"), pid=os.getppid())
    before = pool_bytes()
    try:
        ui.answers = [1]
        find(bar.build().items, "Remove account", "2  b@example.test").action()  # type: ignore[misc]
    finally:
        sessions.unregister(entry)
    assert pool_bytes() == before
    assert ui.alerts[-1]["message"] == (f"Account-2 (b@example.test) has a live session-mode Codex instance (PID "
                                        f"{os.getppid()}). Exit it first, then retry remove.")


def test_switching_inside_a_run_session_shell_is_refused(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()
    bar, ui = make_bar()
    bar.refresh_async()
    entry = sessions.register(str(temp_home), keyof("a"))
    monkeypatch.setenv("CODEX_SWAP_SESSION", str(os.getpid()))
    before = pool_bytes()
    try:
        account_item(bar, 2).action()  # type: ignore[misc]
    finally:
        sessions.unregister(entry)
    assert pool_bytes() == before and ui.alerts[-1]["message"] == sessions.SESSION_SHELL and ui.notes == []


def test_disable_and_enable_toggle_the_row(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    bar, _ = make_bar()
    bar.refresh_async()
    find(bar.build().items, "Disable / enable account", "2  b@example.test").action()  # type: ignore[misc]
    assert pool()["accounts"][1]["enabled"] is False
    bar.refresh_async()
    toggle = find(bar.build().items, "Disable / enable account", "2  b@example.test")
    assert toggle.checked
    toggle.action()  # type: ignore[misc]
    assert pool()["accounts"][1]["enabled"] is True
    assert capsys.readouterr().out == "", "the command's output (with emails) is not printed"


def test_an_unexpected_failure_shows_a_generic_alert(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    write_pool()
    bar, ui = make_bar()
    bar.refresh_async()
    from codex_swap import switcher

    def broken(*_: Any, **__: Any) -> None:
        raise OSError("/private/raw/path")

    monkeypatch.setattr(switcher, "switch", broken)
    find(bar.build().items, "Rotate to next").action()  # type: ignore[misc]
    assert ui.alerts[-1]["message"] == cli_module.GENERIC_ERROR and "/private/raw" not in caplog.text


def test_add_account_opens_terminal_on_coswap_add() -> None:
    runner = Runner()
    bar, ui = make_bar(runner=runner, environ={"CODEX_HOME": "/codex home"}, program=["/opt/bin/coswap"])
    find(bar.build().items, "Add account\u2026").action()  # type: ignore[misc]
    command = ("/usr/bin/env -u CODEX_MULTI_AUTH_DIR -u XDG_DATA_HOME 'CODEX_HOME=/codex home' /opt/bin/coswap add")
    assert runner.calls == [menubar.terminal_argv(command)] and ui.alerts == []
    runner.returncode = 1
    find(bar.build().items, "Add account\u2026").action()  # type: ignore[misc]
    assert ui.alerts[-1]["message"] == f"Couldn't open Terminal. To add an account, run this in a terminal:\n\n{command}"


def test_open_full_log_reveals_it_in_finder() -> None:
    runner = Runner()
    bar, _ = make_bar(runner=runner)
    find(bar.build().items, "Switch history", "Open full log\u2026").action()  # type: ignore[misc]
    assert runner.calls == [["open", "-R", str(data_paths.log_path().parent)]]


def test_refresh_now_runs_a_store_governed_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Swap's Refresh now: a normal pass (not the dashboard's forced one), even while the
    engine makes routine ticks store-only."""
    write_pool()
    seed_now({"a": Reading(10, 10, age=200, next_poll=-1), "b": Reading(10, 10, age=30), "c": (10, 10)})
    fetched: list[str] = []

    def fetch(accounts: list, *_: Any, **__: Any) -> dict:
        fetched.extend(row["accountId"] for row in accounts)
        return {key(ref(row)): FetchOutcome(error="http-500") for row in accounts}

    monkeypatch.setattr(usage_store, "fetch_outcomes", fetch)
    bar, _ = make_bar()
    bar._engine = object()  # a hosted engine: routine ticks read the store only
    try:
        bar.on_refresh_tick()
        assert fetched == []
        find(bar.build().items, "Refresh now").action()  # type: ignore[misc]
        assert fetched == ["ws-a"], "only the account whose reading is due"
    finally:
        bar._engine = None


# Switch history and the log


def test_switch_history_reads_the_lines_manual_and_engine_switches_log(capsys: pytest.CaptureFixture) -> None:
    write_pool()
    assert main(["switch", "2"]) == 0
    assert main(["switch"]) == 0  # rotate: 2 -> 3
    h = Harness(clock=Clock(time.time()))
    seed(h.clock, {"a": (10, 10), "b": (10, 10), "c": (95, 10)})
    h.engine.claim()
    assert h.tick() is autoswitch.TickOutcome.SWITCHED
    h.engine.stop(wait=True)
    text = data_paths.log_path().read_text()
    assert re.findall(r"(?m)^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - INFO - (Switched from account \d to \d)$", text) == [
        "Switched from account 1 to 2", "Switched from account 2 to 3", "Switched from account 3 to 1"]
    assert "@" not in text, "the log names slots, never emails"
    entries = menubar.parse_switch_history(text)
    assert [entry.split("   ")[0] for entry in entries] == ["3 \u2192 1", "2 \u2192 3", "1 \u2192 2"]
    assert all(re.fullmatch(r"\d \u2192 \d   \d{4}-\d\d-\d\d \d\d:\d\d", entry) for entry in entries)
    bar, _ = make_bar()
    history = [item.title for item in find(bar.build().items, "Switch history").children or [] if item]
    assert history == [*entries, "Open full log\u2026"]


def test_a_switch_with_no_prior_selection_is_logged_as_an_activation() -> None:
    from codex_swap.logging_config import log_switch, setup_logging
    setup_logging()
    log_switch(None, 2)
    log_switch(3, 3)
    log_switch(1, 2)
    text = data_paths.log_path().read_text()
    assert re.findall(r" - INFO - (.*)", text) == ["Activated account 2 (no prior live account)",
                                                   "Switched from account 1 to 2"]


def test_usage_is_logged_by_slot_when_it_changes(caplog: pytest.LogCaptureFixture) -> None:
    import logging
    caplog.set_level(logging.INFO, logger="codex-swap")
    write_pool("ab")
    seed_now({"a": Reading(40, 12, five_reset=3600 + 30), "b": Reading(None, 3)})
    bar, _ = make_bar()
    bar.refresh_async()
    bar.refresh_async()
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("usage ")]
    assert len(logged) == 2 and re.fullmatch(r"usage account #1: 5h 40% \(resets [^)]+\) \u00b7 7d 12% \(resets [^)]+\)",
                                             logged[0])
    assert re.fullmatch(r"usage account #2: 7d 3% \(resets [^)]+\)", logged[1])
    assert "@" not in caplog.text


# Settings


def test_settings_items_save_the_menu_bars_own_file() -> None:
    bar, ui = make_bar()
    find(bar.build().items, "Settings", "Show account name in menu bar").action()  # type: ignore[misc]
    find(bar.build().items, "Settings", "Title percentage", "Session (5h)").action()  # type: ignore[misc]
    find(bar.build().items, "Settings", "Refresh interval", "5 minutes").action()  # type: ignore[misc]
    saved = json.loads(data_paths.menubar_settings_path().read_text())
    assert saved == {"show_account_name": False, "title_pct": "5h", "refresh_interval": 300, "auto_switch_enabled": False}
    assert ui.intervals == [300] and ui.rebuilds == 3
    settings = find(bar.build().items, "Settings")
    assert not find([settings], "Settings", "Show account name in menu bar").checked
    assert find([settings], "Settings", "Title percentage", "Session (5h)").checked
    assert find([settings], "Settings", "Refresh interval", "5 minutes").checked


def test_the_threshold_items_write_the_core_setting() -> None:
    bar, ui = make_bar()
    find(bar.build().items, "Settings", "Auto-switch threshold", "95%").action()  # type: ignore[misc]
    assert json.loads(data_paths.settings_path().read_text())["autoswitch"]["threshold"] == 95
    assert load_settings().threshold == 95.0
    assert [item.title for item in find(bar.build().items, "Settings", "Auto-switch threshold").children or []
            if item and item.checked] == ["95%"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Start at login is macOS's (launch_agent refuses elsewhere)")
def test_start_at_login_moves_the_plist_and_never_touches_launchd(temp_home: Path,
                                                                  no_real_menubar_service: Any) -> None:
    bar, ui = make_bar()
    login = temp_home / "Library" / "LaunchAgents" / "com.codexswap.menubar.plist"
    session = data_paths.data_root() / "com.codexswap.menubar.plist"
    assert not find(bar.build().items, "Settings", "Start at login").checked
    find(bar.build().items, "Settings", "Start at login").action()  # type: ignore[misc]
    assert login.exists() and not session.exists()
    assert find(bar.build().items, "Settings", "Start at login").checked
    find(bar.build().items, "Settings", "Start at login").action()  # type: ignore[misc]
    assert session.exists() and not login.exists()
    assert no_real_menubar_service.calls == [] and ui.alerts == []


def test_start_at_login_that_cannot_change_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(launch_agent, "set_start_at_login", refuse)
    bar, ui = make_bar()
    find(bar.build().items, "Settings", "Start at login").action()  # type: ignore[misc]
    assert ui.alerts[-1]["message"] == "Couldn't change Start at login: Operation not permitted"


# Notifications


class Event:
    def __init__(self, kind: str, text: str = "", **fields: Any) -> None:
        self.kind = kind
        self.text = text
        self.__dict__.update(fields)

    def human(self) -> str:
        return self.text


def test_each_engine_event_kind_is_notified_as_claude_swaps(caplog: pytest.LogCaptureFixture) -> None:
    import logging
    caplog.set_level(logging.INFO, logger="codex-swap")
    spawned: list[str] = []
    bar, ui = make_bar(spawn=lambda target, name: spawned.append(name))
    for event in (Event("switch", "Switched Account-1 -> Account-2 (b@example.test) (proactive)", dry_run=False),
                  Event("switch", "[dry-run] would switch", dry_run=True),
                  Event("account-quarantined", "Account-3 (c@example.test) quarantined: invalid_grant."),
                  Event("all-exhausted", "all accounts exhausted; earliest reset 2030-01-01T00:00:00Z"),
                  Event("config-warning", "autoswitch.model names no account"),
                  ErrorEvent(message="could not freshen any candidate (network?)"),
                  ErrorEvent(message="could not freshen any candidate (network?)"),
                  Event("poll"), Event("no-switch"), Event("sleep"), Event("automatic-restored"),
                  menubar.EngineStartFailedEvent("Another auto-switch engine is live (pid 7).")):
        bar._on_engine_event(event)
    bar.drain_engine_events()
    assert ui.notes == [
        ("Auto-switched account", "Switched Account-1 -> Account-2 (b@example.test) (proactive)"),
        ("Account quarantined", "Account-3 (c@example.test) quarantined: invalid_grant."),
        ("All accounts exhausted", "all accounts exhausted; earliest reset 2030-01-01T00:00:00Z"),
        ("Configuration warning", "autoswitch.model names no account"),
        ("Auto-switch error", "error: could not freshen any candidate (network?) (will retry)"),
        ("Auto-switch failed to start", "Another auto-switch engine is live (pid 7)."),
    ]
    assert spawned == ["codex-swap-menubar-refresh"], "a live switch refreshes the display at once"
    assert "auto-switch error: could not freshen any candidate (network?) (will retry)" in caplog.text
    assert "auto-switch engine failed to start: Another auto-switch engine is live (pid 7)." in caplog.text


def test_a_stopped_engine_the_app_no_longer_hosts_is_ignored() -> None:
    bar, ui = make_bar(spawn=lambda target, name: None)
    bar._on_engine_event(menubar.EngineStoppedEvent(object(), "unexpected RuntimeError"))
    bar.drain_engine_events()
    assert ui.notes == [] and bar._engine_failure is None


# ---------------------------------------------------------------------------
# The live engine and every stop path (fixture pool)
# ---------------------------------------------------------------------------


def wait_for(condition: Callable[[], bool], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.01)


def live_bar(**options: Any) -> tuple[MenuBar, FakeUI, Engines]:
    """A menu bar with auto-switch on over the fixture pool (automatic mode, Account-1 selected),
    whose engine has switched to Account-2 and owns that pin."""
    write_pool()
    engines = options.pop("engines", None) or Engines()
    seed(engines.clock, SWITCH_TO_B)
    menubar_settings(auto_switch_enabled=True)
    bar, ui = make_bar(engines=engines, **options)
    bar.begin()
    assert bar.engine is engines.built[0].engine
    wait_for(lambda: pinned_name() == "b" and state().get("owner", {}).get("account") == keyof("b"))
    owner = state()["owner"]
    assert (owner["id"], owner["pid"], owner["before"]) == (bar.engine.id, os.getpid(), {"mode": "automatic"})
    return bar, ui, engines


def handed_back() -> bool:
    return restored_to("b") and "owner" not in state()


def test_quit_hands_the_pin_back_before_the_app_quits() -> None:
    bar, ui, _ = live_bar()
    seen: list[bool] = []
    ui.on_quit = lambda: seen.append(handed_back())
    find(bar.build().items, "Quit").action()  # type: ignore[misc]
    assert seen == [True] and ui.quits == 1 and bar.engine is None


def test_turning_auto_switch_off_hands_the_pin_back() -> None:
    bar, ui, engines = live_bar()
    find(bar.build().items, "Settings", "Auto-switch accounts").action()  # type: ignore[misc]
    assert bar.engine is None and not MenuBarSettings.load(data_paths.menubar_settings_path()).auto_switch_enabled
    assert engines.built[0].engine.stop(wait=True, timeout=15)
    assert handed_back()
    bar.on_sync_tick()
    assert bar.health() == ("Auto-switch off \u00b7 usage read just now", False)
    assert [subtitle for subtitle, _ in ui.notes] == ["Auto-switched account"], "the stop is not a failure"


def test_a_new_threshold_restarts_the_engine_after_the_old_one_hands_back() -> None:
    bar, ui, engines = live_bar()
    old = bar.engine
    find(bar.build().items, "Settings", "Auto-switch threshold", "95%").action()  # type: ignore[misc]
    assert load_settings().threshold == 95.0
    assert old._finished.is_set() and len(engines.built) == 2 and bar.engine is engines.built[1].engine
    assert bar.engine.owns_pins and state()["owner"]["id"] == bar.engine.id
    assert "automatic-restored" in engines.built[0].kinds(), "the old engine handed its pin back first"
    assert bar.engine.settings.threshold == 95.0 and old.settings.threshold == 90.0
    bar.drain_engine_events()
    assert [note for note in ui.notes if note[0] != "Auto-switched account"] == []


def test_a_new_refresh_interval_leaves_the_engine_and_its_pin_alone() -> None:
    """Claude Swap's interval is the display's refresh; the engine keeps autoswitch.intervalSeconds."""
    bar, ui, engines = live_bar()
    engine = bar.engine
    find(bar.build().items, "Settings", "Refresh interval", "30 seconds").action()  # type: ignore[misc]
    assert ui.intervals == [30] and bar.engine is engine and engine.owns_pins and len(engines.built) == 1
    assert pinned_name() == "b" and state()["owner"]["id"] == engine.id


def test_sigterm_hands_the_pin_back_before_the_process_ends() -> None:
    exits: list[int] = []
    bar, ui, _ = live_bar(exits=exits)
    seen: list[bool] = []
    bar._exit = lambda code: (seen.append(handed_back()), exits.append(code))  # type: ignore[assignment]
    bar.terminate(signal.SIGTERM)
    assert exits == [128 + signal.SIGTERM] and seen == [True] and bar.engine is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells and signals")
def test_a_signal_that_outlasts_the_hand_back_still_ends_the_process(monkeypatch: pytest.MonkeyPatch,
                                                                    caplog: pytest.LogCaptureFixture) -> None:
    engines = Engines()
    engines.gate = threading.Event()
    exits: list[int] = []
    bar, _, _ = live_bar(engines=engines, exits=exits)
    engines.held.wait(15)
    monkeypatch.setattr(menubar, "SIGNAL_HANDBACK_TIMEOUT_S", 0.2)
    bar.terminate(signal.SIGHUP)
    assert exits == [128 + signal.SIGHUP] and pinned_name() == "b"
    assert "before the auto-switch engine handed its pin back" in caplog.text
    engines.gate.set()


def test_an_engine_that_ends_on_its_own_hands_back_and_says_so() -> None:
    engines = Engines()
    engines.crash_after_switch = True
    bar, ui, _ = live_bar(engines=engines)
    wait_for(lambda: engines.built[0].engine._finished.is_set())
    assert handed_back(), "run_loop's finally handed the pin back"
    bar.on_sync_tick()
    assert ui.notes[-1] == ("Auto-switch stopped", "unexpected RuntimeError. Open the menu to restart it.")
    assert "/private/raw" not in repr(ui.notes)
    menu = bar.build()
    health = menu.items[0]
    assert isinstance(health, Item)
    assert health.title == "\u26a0 Auto-switch stopped, click to restart \u00b7 usage read just now"
    assert health.tooltip == "unexpected RuntimeError" and menu.title.startswith("\u26a0 \u21c4")
    engines.crash_after_switch = False
    health.action()  # type: ignore[misc]
    assert bar.engine is engines.built[1].engine and bar.engine.owns_pins


def test_another_live_engine_is_a_failed_start_and_its_pins_are_never_taken() -> None:
    write_pool("abc", pinnedAccountIndex=1, activeIndex=1)
    engines = Engines()
    other = owner_record("b", before={"mode": "automatic"}, pid=os.getppid(), beat=engines.clock())
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1, "owner": other})
    before = (pool_bytes(), data_paths.autoswitch_state_path().read_bytes())
    menubar_settings(auto_switch_enabled=True)
    bar, ui = make_bar(engines=engines)
    bar.begin()
    bar.on_sync_tick()
    message = (f"Another auto-switch engine is live (pid {os.getppid()}). Stop it first, or watch with --dry-run.")
    assert bar.engine is None and ui.notes == [("Auto-switch failed to start", message)]
    health = bar.build().items[0]
    assert isinstance(health, Item) and health.title.startswith("\u26a0 Auto-switch stopped, click to restart")
    assert health.tooltip == message
    time.sleep(0.2)
    assert (pool_bytes(), data_paths.autoswitch_state_path().read_bytes()) == before
    # Once the other engine has gone, the health row's click starts this one.
    atomic_write_json(data_paths.autoswitch_state_path(), {"schemaVersion": 1})
    health.action()  # type: ignore[misc]
    assert bar.engine is not None and bar.engine.owns_pins


def test_the_run_session_guard_is_a_failed_start(temp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool()
    entry = sessions.register(str(temp_home), keyof("a"))
    monkeypatch.setenv("CODEX_SWAP_SESSION", str(os.getpid()))
    menubar_settings(auto_switch_enabled=True)
    try:
        bar, ui = make_bar(engines=Engines())
        bar.begin()
        bar.drain_engine_events()
    finally:
        sessions.unregister(entry)
    assert bar.engine is None and ui.notes == [("Auto-switch failed to start", sessions.SESSION_SHELL)]
    assert "owner" not in state()


def test_turning_auto_switch_back_on_waits_for_the_old_engines_hand_back() -> None:
    """Off and on again while the old engine is mid-tick: the new one starts once the old one has
    handed back (claiming beside it would be refused, since its record names this process), and the
    menu stays responsive meanwhile."""
    engines = Engines()
    engines.gate = threading.Event()
    bar, ui, _ = live_bar(engines=engines, spawn=lambda target, name: threading.Thread(target=target).start())
    engines.held.wait(15)
    toggle = find(bar.build().items, "Settings", "Auto-switch accounts")
    toggle.action()  # type: ignore[misc]
    toggle.action()  # type: ignore[misc]
    assert bar.engine is None and bar.health()[0].startswith("Auto-switch running"), "a start waiting to happen"
    engines.gate.set()
    wait_for(lambda: bar.engine is not None)
    assert bar.engine is engines.built[1].engine and bar.engine.owns_pins
    bar.drain_engine_events()
    assert not [note for note in ui.notes if note[0] == "Auto-switch failed to start"]


def test_a_menu_switch_waits_for_a_pending_hand_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hand-back still in flight would undo a pin of the same account the user asks for next."""
    engines = Engines()
    engines.gate = threading.Event()
    bar, ui, _ = live_bar(engines=engines)
    engines.held.wait(15)
    bar.refresh_async()
    item = account_item(bar, 2)
    find(bar.build().items, "Settings", "Auto-switch accounts").action()  # type: ignore[misc]
    threading.Timer(0.3, engines.gate.set).start()
    item.action()  # type: ignore[misc]
    assert pinned_name() == "b" and "owner" not in state()
    assert ui.notes[-1][0] == "Account switched"


@pytest.mark.parametrize("menu", ["Remove account", "Disable / enable account"])
def test_remove_and_disable_wait_for_a_pending_hand_back(monkeypatch: pytest.MonkeyPatch, menu: str) -> None:
    """Every pool write the menu makes waits (bounded) for a pending hand-back first: the command runs
    only once the old engine has finished, so the write and the hand-back never interleave."""
    from codex_swap import switcher
    engines = Engines()
    engines.gate = threading.Event()
    bar, ui, _ = live_bar(engines=engines)
    engines.held.wait(15)
    bar.refresh_async()
    old = bar.engine
    find(bar.build().items, "Settings", "Auto-switch accounts").action()  # type: ignore[misc]
    name = "remove_account" if menu == "Remove account" else "set_disabled"
    real = getattr(switcher, name)
    seen: list[bool] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(old._finished.is_set())
        return real(*args, **kwargs)

    monkeypatch.setattr(switcher, name, spy)
    ui.answers = [1]  # Remove's confirmation
    threading.Timer(0.3, engines.gate.set).start()
    find(bar.build().items, menu, "3  c@example.test").action()  # type: ignore[misc]
    assert seen == [True] and handed_back()


def test_a_start_waiting_for_a_hand_back_is_dropped_when_auto_switch_goes_off_again() -> None:
    """Off, on and off again while the old engine is mid-tick: the start that was waiting for its
    hand-back must not happen, so no engine runs and no pin is taken while the toggle says off."""
    engines = Engines()
    engines.gate = threading.Event()
    threads: list[threading.Thread] = []

    def spawn(target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, name=name)
        threads.append(thread)
        thread.start()

    bar, _, _ = live_bar(engines=engines, spawn=spawn)
    engines.held.wait(15)
    toggle = find(bar.build().items, "Settings", "Auto-switch accounts")
    for _ in range(3):
        toggle.action()  # type: ignore[misc]
    assert not MenuBarSettings.load(data_paths.menubar_settings_path()).auto_switch_enabled
    engines.gate.set()
    for thread in threads:
        thread.join(15)
    assert bar.engine is None and len(engines.built) == 1 and handed_back()
    assert bar.health()[0].startswith("Auto-switch off")


def test_building_the_app_imports_what_its_threads_need_first(temp_home: Path) -> None:
    """In a fresh interpreter, constructing MenuBar imports every module its refresh worker, engine
    and delayed start import lazily, so those threads never make first imports at the same time (an
    importlib deadlock otherwise made the engine's start fail now and then)."""
    script = ("import sys\nfrom codex_swap import menubar\nfrom codex_swap.local import LocalBackend\n"
              "before = set(sys.modules)\nmenubar.MenuBar(LocalBackend())\n"
              "print(sorted(name for name in menubar._THREAD_IMPORTS if name not in before))\n"
              "print(sorted(name for name in menubar._THREAD_IMPORTS if name not in sys.modules))\n")
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                          env=dict(os.environ, NO_COLOR="1"))
    loaded, missing = done.stdout.splitlines()
    assert missing == "[]" and loaded != "[]", done.stdout
    for name in ("codex_swap.switcher", "codex_swap.autoswitch", "codex_swap.auth.refresh", "codex_swap.runtime_state"):
        assert name in menubar._THREAD_IMPORTS


# ---------------------------------------------------------------------------
# Display refresh pacing and active-change detection
# ---------------------------------------------------------------------------


def test_routine_ticks_read_the_store_only_while_the_engine_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    bar, _ = make_bar()
    monkeypatch.setattr(bar.backend, "account_usage", lambda cancel=None, *, only=None: calls.append(only) or {})
    bar.on_refresh_tick()
    bar._engine = object()
    bar.on_refresh_tick()
    bar.on_refresh_now()
    bar._engine = None
    assert calls == [None, (), None]


def test_a_failed_snapshot_keeps_the_last_one(monkeypatch: pytest.MonkeyPatch) -> None:
    write_pool("a")
    bar, ui = make_bar()
    bar.refresh_async()
    shown = bar.snapshot
    monkeypatch.setattr(bar.backend, "snapshot", lambda: (_ for _ in ()).throw(OSError("gone")))
    bar.refresh_async()
    assert bar.snapshot is shown and not bar._refreshing


def test_the_pool_file_is_read_only_when_it_changed_and_a_switch_elsewhere_refreshes(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_swap.pool import store
    write_pool()
    spawned: list[str] = []
    bar, ui = make_bar()
    bar.refresh_async()
    bar._spawn = lambda target, name: (spawned.append(name), target())  # type: ignore[assignment]
    reads: list[str] = []
    real = store.read_pool
    monkeypatch.setattr(store, "read_pool", lambda path=None: (reads.append(str(path)), real(path))[1])
    bar.on_sync_tick()
    assert len(reads) == 1 and spawned == [], "first look: nothing changed"
    bar.on_sync_tick()
    assert len(reads) == 1, "the same mtime: no read"
    LocalBackend().change("switch", ref(account("c")))  # the CLI, the dashboard or an engine
    reads.clear()
    bar.on_sync_tick()
    assert spawned == ["codex-swap-menubar-refresh"] and bar.snapshot.active_key == keyof("c")
    assert ui.rebuilds >= 1


def test_a_pool_write_that_keeps_the_selection_does_not_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_swap.pool import store
    write_pool()
    bar, _ = make_bar()
    bar.refresh_async()
    bar.on_sync_tick()
    spawned: list[str] = []
    bar._spawn = lambda target, name: spawned.append(name)  # type: ignore[assignment]
    store.transaction(lambda saved: {**saved, "affinityGeneration": 9})  # a router's write
    os.utime(bar.pool_path, ns=(time.time_ns(), time.time_ns() + 10_000_000))
    bar.on_sync_tick()
    assert spawned == [] and bar._pool_mtime == os.stat(bar.pool_path).st_mtime_ns


def test_an_account_added_from_terminal_refreshes_the_menu() -> None:
    from codex_swap.pool import store
    write_pool("ab")
    bar, _ = make_bar()
    bar.refresh_async()
    bar.on_sync_tick()
    store.transaction(lambda saved: {**saved, "accounts": [*saved["accounts"], account("c")]})
    os.utime(bar.pool_path, ns=(time.time_ns(), time.time_ns() + 10_000_000))
    bar.on_sync_tick()
    assert [a.email for a in bar.snapshot.accounts] == ["a@example.test", "b@example.test", "c@example.test"]


def test_the_health_row_updates_in_place_and_rebuilds_on_a_state_change() -> None:
    bar, ui = make_bar()
    bar.build()
    bar.on_sync_tick()
    assert ui.health_titles[-1] == "Auto-switch off \u00b7 no usage reading yet" and ui.rebuilds == 0
    bar.settings.auto_switch_enabled = True  # on, with no engine: the attention state
    bar.on_sync_tick()
    assert ui.rebuilds == 1


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_the_signal_watch_acts_off_the_main_thread_and_restores_the_handlers() -> None:
    """With the signal masked on the main thread (as if it were stuck in Cocoa's run loop), the
    watcher thread still makes the call; uninstall puts the handlers and the wakeup fd back."""
    calls: list[tuple[int, str]] = []
    done = threading.Event()

    def on_signal(signum: int) -> None:
        calls.append((signum, threading.current_thread().name))
        done.set()

    before = signal.getsignal(signal.SIGTERM)
    watch = menubar.TerminationWatch(on_signal)
    assert watch.install()
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        assert done.wait(10)
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
        watch.uninstall()
    assert calls == [(signal.SIGTERM, "codex-swap-menubar-signals")]
    assert signal.getsignal(signal.SIGTERM) == before
    previous = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(previous)
    assert previous == -1
    assert watch.thread is not None and (watch.thread.join(5) or not watch.thread.is_alive())


class MenubarChild:
    """menubar.run in a child process over the fixture pool, with auto-switch on."""

    def __init__(self, main_thread: str = "blocked") -> None:
        env = dict(os.environ, MENUBAR_CHILD_MAIN=main_thread, NO_COLOR="1", HTTPS_PROXY="http://127.0.0.1:9",
                   HTTP_PROXY="http://127.0.0.1:9", ALL_PROXY="http://127.0.0.1:9", NO_PROXY="")
        self.process = subprocess.Popen([sys.executable, str(CHILD)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8", env=env)
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.process.stdout or ():
            self.lines.put(line)

    def wait_for_line(self, text: str, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                self.process.kill()
                raise AssertionError(f"no {text!r}; stderr: {self.process.stderr.read()[-3000:]}") from None
            if line.strip() == text:
                return

    def finish(self, timeout: float = 40) -> tuple[int, str]:
        code = self.process.wait(timeout)
        return code, self.process.stderr.read() if self.process.stderr else ""


CHILDREN: list[MenubarChild] = []


@pytest.fixture(autouse=True)
def no_child_outlives_its_test() -> Any:
    yield
    while CHILDREN:
        child = CHILDREN.pop()
        if child.process.poll() is None:
            child.process.kill()
            child.process.wait(10)


def start_child(main_thread: str = "blocked") -> MenubarChild:
    write_pool()
    seed_now(SWITCH_TO_B)
    menubar_settings(auto_switch_enabled=True)
    child = MenubarChild(main_thread)
    CHILDREN.append(child)
    child.wait_for_line("READY")
    try:
        wait_for(lambda: pinned_name() == "b" and state().get("owner", {}).get("pid") == child.process.pid, 30)
    except AssertionError:
        exited = child.process.poll()
        child.process.kill()
        raise AssertionError(f"the child never pinned b (exit {exited}); state {state()}; pool pin "
                             f"{pool().get('pinnedAccountIndex')}; stderr: {child.process.stderr.read()[-4000:]}") from None
    assert state()["owner"]["before"] == {"mode": "automatic"}
    return child


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
@pytest.mark.parametrize("signame, main_thread", [("SIGTERM", "blocked"), ("SIGHUP", "blocked"), ("SIGINT", "blocked"),
                                                  ("SIGTERM", "python")])
def test_a_signal_ends_the_menu_bar_after_its_hand_back(signame: str, main_thread: str) -> None:
    """launchd's bootout, an upgrade's restart or a purge send SIGTERM; a terminal sends SIGHUP or
    SIGINT. The main thread is either stuck in C with the signal masked (as in Cocoa's run loop) or
    running Python."""
    child = start_child(main_thread)
    signum = getattr(signal, signame)
    child.process.send_signal(signum)
    code, err = child.finish()
    assert code == 128 + signum, err
    assert handed_back(), err


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_sigkilled_menu_bar_is_recovered_by_the_next_command(capsys: pytest.CaptureFixture) -> None:
    child = start_child()
    child.process.kill()
    child.finish()
    assert pinned_name() == "b" and state()["owner"]["pid"] == child.process.pid
    assert main(["list"]) == 0
    assert handed_back()
    assert capsys.readouterr().err == "Automatic selection restored: a stopped auto-switch loop had pinned Account-2.\n"


# ---------------------------------------------------------------------------
# The rumps binding (a fake rumps) and the command
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_rumps(monkeypatch: pytest.MonkeyPatch) -> rumps_fake.FakeRumps:
    prepared: list[Path] = []
    monkeypatch.setattr(menubar, "prepare_process", lambda data_dir, **_: prepared.append(data_dir))
    # Refreshes and delayed starts run inline, so a script sees their results at once (the engine
    # still runs in its own thread).
    monkeypatch.setattr(menubar, "_thread_spawn", lambda target, name: target())
    fake = rumps_fake.install(monkeypatch.setitem)
    fake.prepared = prepared  # type: ignore[attr-defined]
    return fake


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells and signals")
def test_run_draws_the_menu_and_quits_through_the_controller(fake_rumps: rumps_fake.FakeRumps) -> None:
    write_pool()
    seed_now({"a": Reading(42, 13, five_reset=7830, weekly_reset=3 * 86400 + 1830), "b": (10, 10), "c": (5, 5)})
    LocalBackend().change("switch", ref(account("a")))
    handlers = {name: signal.getsignal(getattr(signal, name)) for name in menubar.TERMINATE_SIGNALS}
    seen: dict[str, Any] = {}

    def script(app: Any) -> None:
        seen["policy"] = list(fake_rumps.activation_policy)
        seen["handlers"] = {name: signal.getsignal(getattr(signal, name)) for name in menubar.TERMINATE_SIGNALS}
        # rumps' run handed SIGINT to Cocoa, and the app took it back on before_start.
        seen["sigint"] = type(getattr(signal.getsignal(signal.SIGINT), "__self__", None)).__name__
        refresh, sync = fake_rumps.timers
        seen["timers"] = (refresh.interval, refresh.running, sync.interval, sync.running)
        seen["before"] = app.title
        sync.fire()  # the first snapshot is drawn on the next sync tick
        seen["title"] = app.title
        seen["menu"] = rumps_fake.walk(list(app.menu))
        # Clicks go through the rumps callbacks to the controller.
        next(item for item in app.menu if item is not None and item.title == "Rotate to next").click()
        sync.fire()
        seen["after"] = rumps_fake.walk(list(app.menu))
        settings = next(item for item in app.menu if item is not None and item.title == "Settings")
        interval = next(item for item in settings.children if item is not None and item.title == "Refresh interval")
        interval.children[0].click()  # 30 seconds
        seen["interval"] = list(refresh.history)
        quit_item = app.menu[-1]
        assert quit_item.title == "Quit"
        quit_item.click()

    fake_rumps.on_run = script
    assert menubar.run(LocalBackend()) == 0
    assert fake_rumps.prepared == [data_paths.data_root()]  # type: ignore[attr-defined]
    assert seen["policy"] == [1] and fake_rumps.quit_calls == 1
    assert all(handler not in (signal.SIG_DFL, signal.SIG_IGN, None) for handler in seen["handlers"].values())
    assert seen["sigint"] == "TerminationWatch"
    assert {name: signal.getsignal(getattr(signal, name)) for name in menubar.TERMINATE_SIGNALS} == handlers
    assert seen["timers"] == (60, True, 1, True)
    assert (seen["before"], seen["title"]) == ("\u21c4", "\u21c4 a \u00b7 42% \u00b7 13%")
    assert_lines(seen["menu"][:6], [
        r"Auto-switch off \u00b7 usage read just now \(-\)", r"---",
        r"\[x\] 1  a@example\.test  5h 42% \(2h 10m\) \u00b7 7d 13% \(3d 0h\)",
        rf"2  b@example\.test  5h 10% \({COUNTDOWN}\) \u00b7 7d 10% \({COUNTDOWN}\)",
        rf"3  c@example\.test  5h 5% \({COUNTDOWN}\) \u00b7 7d 5% \({COUNTDOWN}\)", r"---"])
    assert seen["menu"].count("Quit") == 1 and seen["after"].count("Quit") == 1, "a rebuild replaces the menu"
    assert re.fullmatch(r"\[x\] 2  b@example\.test .*", seen["after"][3])
    assert seen["interval"] == ["start 60", "stop", "start 30"]
    assert fake_rumps.notifications[0] == ("codex-swap", "Account switched", "Managed Codex sessions use the new "
                                                                             "account from their next request \u2014 "
                                                                             "no restart needed.")


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_any_termination_of_the_app_hands_the_pin_back_first(fake_rumps: rumps_fake.FakeRumps,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """Cocoa can end the app without the menu's Quit (a logout, NSApp.terminate_): rumps emits
    before_quit from applicationWillTerminate_, and the app hands the pin back there."""
    write_pool()
    seed_now(SWITCH_TO_B)
    menubar_settings(auto_switch_enabled=True)
    monkeypatch.setattr(menubar, "_default_engine", Engines())
    seen: list[bool] = []

    def script(app: Any) -> None:
        wait_for(lambda: pinned_name() == "b")
        sys.modules["rumps"].events.before_quit.emit()
        seen.append(handed_back())

    fake_rumps.on_run = script
    assert menubar.run(LocalBackend()) == 0
    assert seen == [True] and fake_rumps.quit_calls == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_a_run_loop_that_fails_still_hands_the_pin_back(fake_rumps: rumps_fake.FakeRumps,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """An exit that bypasses Quit and before_quit (an exception out of the run loop) stops the engine
    and waits for its hand-back in run()'s finally."""
    write_pool()
    seed_now(SWITCH_TO_B)
    menubar_settings(auto_switch_enabled=True)
    monkeypatch.setattr(menubar, "_default_engine", Engines())

    def script(app: Any) -> None:
        wait_for(lambda: pinned_name() == "b")
        raise RuntimeError("the run loop broke")

    fake_rumps.on_run = script
    with pytest.raises(RuntimeError, match="the run loop broke"):
        menubar.run(LocalBackend())
    assert handed_back() and fake_rumps.quit_calls == 0


def test_rebuilding_purges_rumps_callback_registry(fake_rumps: rumps_fake.FakeRumps) -> None:
    """Claude Swap's leak fix: rumps keeps every item's callback in a process-global registry that
    Menu.clear() never empties, so each rebuild drops the old menu's entries first."""
    write_pool()

    def script(app: Any) -> None:
        sync = fake_rumps.timers[1]
        sizes = []
        for _ in range(5):
            app.rebuild()
            sync.fire()
            sizes.append(len(fake_rumps.registry))
        assert len(set(sizes)) == 1, sizes
        app.menu[-1].click()

    fake_rumps.on_run = script
    assert menubar.run(LocalBackend()) == 0


def test_tooltips_reach_the_native_items(fake_rumps: rumps_fake.FakeRumps) -> None:
    write_pool([account("a"), account("b", authInvalidatedAt=1)])

    def script(app: Any) -> None:
        fake_rumps.timers[1].fire()
        row = next(item for item in app.menu if item is not None and item.title.startswith("2  "))
        assert row._menuitem.tooltip == "re-login needed \u2014 sign in again: coswap add 2"
        app.menu[-1].click()

    fake_rumps.on_run = script
    assert menubar.run(LocalBackend()) == 0


def test_alerts_and_notifications_go_through_rumps(fake_rumps: rumps_fake.FakeRumps) -> None:
    write_pool()

    def script(app: Any) -> None:
        fake_rumps.timers[1].fire()
        remove = next(item for item in app.menu if item is not None and item.title == "Remove account")
        fake_rumps.answers = [0]
        remove.children[1].click()
        app.menu[-1].click()

    fake_rumps.on_run = script
    assert menubar.run(LocalBackend()) == 0
    assert fake_rumps.alerts == [{"title": "Remove account", "message": "Remove account 2?", "ok": "Remove",
                                  "cancel": "Cancel"}]
    assert len(pool()["accounts"]) == 3


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_coswap_menubar_foreground_runs_the_app(fake_rumps: rumps_fake.FakeRumps, capfd: pytest.CaptureFixture,
                                               no_real_menubar_service: Any) -> None:
    """The P8a refusal is gone: `coswap menubar --foreground` runs the menu bar in this process (no
    service is loaded, so launchd is only asked for the service's pid)."""
    write_pool()
    fake_rumps.on_run = lambda app: app.menu[-1].click()
    assert main(["menubar", "--foreground"]) == 0
    assert fake_rumps.quit_calls == 1 and no_real_menubar_service.verbs() == ["print"]
    assert capfd.readouterr() == ("", "")


@pytest.mark.skipif(sys.platform != "darwin", reason="the menu bar is macOS-only")
def test_launchds_worker_runs_the_app_with_auto_switch_on(fake_rumps: rumps_fake.FakeRumps, monkeypatch: pytest.MonkeyPatch) -> None:
    """launchd's own worker (recognised by pid) runs the menu bar, whose engine is live: Quit hands its
    pin back."""
    from launchd_fakes import FakeLaunchd
    fake = FakeLaunchd().running(pid=os.getpid())
    monkeypatch.setattr(launch_agent, "RUNNER", fake)
    write_pool()
    seed_now(SWITCH_TO_B)
    menubar_settings(auto_switch_enabled=True)
    monkeypatch.setattr(menubar, "_default_engine", Engines())
    seen: list[bool] = []

    def script(app: Any) -> None:
        wait_for(lambda: pinned_name() == "b")
        app.menu[-1].click()
        seen.append(handed_back())

    fake_rumps.on_run = script
    assert main(["menubar", "--foreground"]) == 0
    assert seen == [True] and fake.changes() == []
