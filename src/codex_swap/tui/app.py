"""The Textual dashboard: the eight-action menu, pickers, confirm, theme preview and watcher.

A port of the TypeScript dashboard. All state lives on the app and one Static redraws from it, so
labels, paging and notices match the TypeScript screen line for line. Backend calls block,
so they run in Textual thread workers and hand results back with `call_from_thread`.
"""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from functools import partial
from typing import Any, Callable, Literal

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.content import Content
from textual.theme import Theme as TextualTheme
from textual.timer import Timer
from textual.widgets import Static

from ..backend import THEMES, Backend, BackendError, LoginRequest, Snapshot, Theme
from ..format import STALE_MS, window_text
from ..model import Operation, Quota, Row, key

View = Literal["home", "switch", "watch", "auto", "add", "toggle", "remove", "confirm", "theme"]
VIEWS: tuple[View, ...] = ("home", "switch", "watch", "auto", "add", "toggle", "remove", "confirm", "theme")
MENU: tuple[tuple[str, View | Literal["quit"]], ...] = (
    ("Switch account", "switch"), ("Watch accounts", "watch"), ("Auto-switch view", "auto"),
    ("Add account", "add"), ("Disable / enable account", "toggle"), ("Remove account", "remove"),
    ("Theme", "theme"), ("Quit", "quit"),
)
TITLES = {view: label for label, view in MENU if view != "quit"}
ADD_INDEX = 3
ACCOUNT_VIEWS = ("switch", "toggle", "remove", "add")
WATCH_SECONDS, AUTO_SECONDS = 60, 5
CHANGE_NOTICES = {"auto": "Automatic selection is on.", "remove": "Saved account removed. Its chats are still in Codex.",
                  "enable": "Account enabled.", "disable": "Account disabled."}
EMPTY_HINT = "No saved accounts. Choose Add account."
# System keeps the terminal's own ANSI colors; Dark and Light use the TypeScript palette.
THEME_NAMES: dict[Theme, str] = {"System": "ansi-dark", "Dark": "codex-swap-dark", "Light": "codex-swap-light"}
CUSTOM_THEMES = (
    TextualTheme(name="codex-swap-dark", primary="#7dd3fc", accent="#7dd3fc", foreground="#e2e8f0",
                 background="#101820", dark=True),
    TextualTheme(name="codex-swap-light", primary="#164c90", accent="#164c90", foreground="#162333",
                 background="#f0f4f8", dark=False),
)


class CodexSwapApp(App[LoginRequest]):
    """Runs until Quit (returns None) or a sign-in choice (returns the LoginRequest)."""

    CSS = """
    Screen { overflow: hidden; }
    #view { width: 100%; height: auto; text-wrap: nowrap; text-overflow: ellipsis; }
    """
    ENABLE_COMMAND_PALETTE = False
    # Like Ink, Ctrl+C quits from any view.
    BINDINGS = [Binding("ctrl+c", "quit", show=False, priority=True)]

    def __init__(self, backend: Backend, initial_view: View = "home", notice: str = "") -> None:
        super().__init__()
        if initial_view not in VIEWS:
            raise ValueError(f"Unknown dashboard view: {initial_view}")
        self.backend = backend
        self.view: View = initial_view
        self.index = 0
        self.snapshot: Snapshot | None = None
        self.live_quotas: dict[str, Quota] = {}
        self.saved_theme: Theme = "System"
        self.preview: Theme | None = None
        self.target: Row | None = None
        self.notice = notice
        self.loading = True
        self.checking = False
        self.busy = False
        self._generation = 0
        self._cancel: threading.Event | None = None
        self._poll_timer: Timer | None = None
        self._querying = False

    def compose(self) -> ComposeResult:
        yield Static(id="view")

    def on_mount(self) -> None:
        for theme in CUSTOM_THEMES:
            self.register_theme(theme)
        self.reload()
        self.run_worker(self._load_theme, thread=True)
        if self.view in ("watch", "auto"):
            self._start_polling()
        self._draw()

    def on_resize(self, event: events.Resize) -> None:
        # Textual's own handler records the new size after this one, so redraw once it has.
        self.call_next(self._draw)

    def on_unmount(self) -> None:
        self._stop_polling()

    async def action_quit(self) -> None:
        self._quit()

    # Navigation and input

    def _quit(self, result: LoginRequest | None = None) -> None:
        self._stop_polling()
        self.exit(result)

    def _set_view(self, view: View) -> None:
        """Change view, restarting polling the way the TypeScript effect does."""
        if view == self.view:
            return
        self._stop_polling()
        self.view = view
        if view in ("watch", "auto"):
            self._start_polling()

    def _go(self, view: View, index: int = 0) -> None:
        self.index = index
        self.preview = THEMES[index] if view == "theme" else None
        self.target = None
        self._set_view(view)
        self.notice = ""
        # Pickers act on the current pool, which may have changed since the last read.
        if view in ACCOUNT_VIEWS:
            self.reload()

    def on_key(self, event: events.Key) -> None:
        if self.busy:
            return
        name = event.key
        if name == "escape":
            if self.view == "confirm":
                self._go("remove")
            elif self.view != "home":
                self._go("home")
        elif self.view == "home" and name == "q":
            self._quit()
        elif self.view == "watch" and name in ("up", "down"):
            step = 1 if name == "down" else -1
            self.index = max(0, min(self.index + step, len(self._accounts()) - 1))
        elif name in ("up", "down"):
            choices = self._choices()
            if choices:
                step = 1 if name == "down" else len(choices) - 1
                self.index = (self._selected(choices) + step) % len(choices)
                if self.view == "theme":
                    self.preview = THEMES[self.index]
        elif name == "enter" and self._choices():
            self._choose(self._selected(self._choices()))
        self._draw()

    def _choose(self, selected: int) -> None:
        """Act on Enter for the highlighted choice."""
        accounts = self._accounts()
        if self.view == "home":
            destination = MENU[selected][1]
            if destination == "quit":
                self._quit()
            else:
                self._go(destination, THEMES.index(self.saved_theme) if destination == "theme" else 0)
        elif self.view == "theme":
            self.busy = True
            self.run_worker(partial(self._save_theme, THEMES[selected]), thread=True)
        elif self.view == "auto":
            if self.snapshot is not None and self.snapshot.mode == "pinned":
                self._change("auto", None)
        elif self.view == "add":
            self._quit(LoginRequest(None if selected == 0 else accounts[selected - 1].ref))
        elif self.view == "confirm":
            if selected == 0:
                self._go("remove")
            elif self.target is not None:
                self._change("remove", self.target)
        elif selected < len(accounts):
            row = accounts[selected]
            if self.view == "switch":
                self._change("switch", row)
            elif self.view == "toggle":
                self._change("disable" if row.enabled else "enable", row)
            elif self.view == "remove":
                self.target, self.index, self.notice = row, 0, ""
                self._set_view("confirm")

    # Rendering

    def _accounts(self) -> list[Row]:
        return self.snapshot.accounts if self.snapshot is not None else []

    def _choices(self) -> list[str]:
        accounts = self._accounts()
        if self.view == "home":
            return [label for label, _ in MENU]
        if self.view == "auto":
            automatic = self.snapshot is not None and self.snapshot.mode == "automatic"
            return ["Automatic selection is on" if automatic else "Use automatic selection"]
        if self.view == "theme":
            return list(THEMES)
        if self.view == "confirm":
            return ["Cancel", "Remove saved account"]
        if self.view == "add":
            return ["Add new account", *(f"Sign in again · {row.label}" for row in accounts)]
        if self.view == "watch":
            return []
        if self.view == "toggle":
            return [f"{row.label} · {'Disable' if row.enabled else 'Enable'}" for row in accounts]
        return [f"{row.label} · {row.health}" for row in accounts]

    def _selected(self, choices: list[str]) -> int:
        return max(0, min(self.index, len(choices) - 1))

    def _draw(self) -> None:
        self.theme = THEME_NAMES[self.preview or self.saved_theme]
        self.query_one("#view", Static).update(Content("\n").join(self._lines()))

    def _lines(self) -> list[Content]:
        height = self.size.height or 24
        snapshot, accounts, choices = self.snapshot, self._accounts(), self._choices()
        lines = [Content.styled("Codex Swap" if self.view == "home" else TITLES.get(self.view, "Remove account"),
                                "bold $accent")]
        mode = "Pinned" if snapshot is not None and snapshot.mode == "pinned" else "Automatic"
        lines.append(Content(f"{len(accounts)} saved {'account' if len(accounts) == 1 else 'accounts'} · {mode}"))
        if self.view in ("home", "auto"):
            selected = snapshot.selected if snapshot is not None else None
            routed = snapshot.last_routed if snapshot is not None else None
            lines.append(Content(f"Selected {selected.label if selected else '—'}"))
            lines.append(Content(f"Last routed {routed.label if routed else '—'}"))
        if self.view == "auto":
            if snapshot is not None and snapshot.reason:
                lines.append(Content.styled(snapshot.reason, "dim"))
            waiting = [row for row in accounts if row.health != "Ready"][:max(1, height - 10)]
            lines.extend(Content(f"{row.label} · {row.health}") for row in waiting)
        if self.view == "confirm" and self.target is not None:
            lines.append(Content(f"Remove {self.target.label}?"))
        if self.loading:
            lines.append(Content.styled("Reading saved accounts…", "dim"))
        if not self.loading and not accounts and (self.view == "home" or not choices):
            lines.append(Content(EMPTY_HINT))
        if self.view == "watch":
            if self.checking:
                lines.append(Content.styled("Checking usage…", "dim"))
            lines.extend(self._watch_lines(accounts, height))
        else:
            selected_index = self._selected(choices)
            page = max(3, height - 9)
            start = max(0, min(selected_index, max(0, len(choices) - page)))
            for position, choice in enumerate(choices[start:start + page], start):
                lines.append(Content.styled(f"> {choice}", "bold $accent") if position == selected_index
                             else Content(f"  {choice}"))
        if self.notice:
            lines.append(Content.styled(self.notice, "$accent" if self.busy else ""))
        watch = self.view == "watch"
        hint = "Esc back" if watch else "Enter select · " + ("q quit" if self.view == "home" else "Esc back")
        lines.append(Content.styled(f"↑ ↓ {'scroll' if watch else 'move'} · {hint}", "dim"))
        return lines

    def _watch_lines(self, accounts: list[Row], height: int) -> list[Content]:
        """Three lines per entry: label and health, then the five-hour and weekly windows."""
        page = max(1, (height - 6) // 3)
        start = max(0, min(self.index, max(0, len(accounts) - page)))
        cached_quotas = self.snapshot.quotas if self.snapshot is not None else {}
        now = time.time() * 1000
        lines = []
        for row in accounts[start:start + page]:
            live, cached = self.live_quotas.get(key(row.ref)), cached_quotas.get(key(row.ref))
            if live is not None and live.unavailable and not live.five_hour and not live.weekly and cached:
                quota: Quota | None = replace(cached, unavailable=True)
            else:
                quota = live if live is not None else cached
            lines.append(Content(f"{row.label} · {row.health}"))
            if quota is None or (quota.unavailable and not quota.five_hour and not quota.weekly):
                lines += [Content("  Quota unavailable"), Content("  ")]
                continue
            stale = quota.unavailable or now - quota.observed_at > STALE_MS
            mark = " (stale)" if stale else ""
            lines.append(Content(f"  5h {window_text(quota.five_hour, now)}{mark}"))
            lines.append(Content(f"  7d {window_text(quota.weekly, now)}{mark}"))
        return lines

    # Worker plumbing: bodies run in threads, callbacks run on the event loop.

    def _call(self, callback: Callable[..., Any], *args: Any) -> Any:
        """From a worker thread, run `callback` on the event loop unless the app has stopped."""
        if not self.is_running:
            return None
        return self.call_from_thread(lambda: callback(*args) if self.is_running else None)

    def reload(self) -> None:
        """Re-read the snapshot in a worker."""
        self.run_worker(self._read_snapshot, thread=True)

    def _read_snapshot(self) -> None:
        generation = self._call(self._next_generation)
        if generation is None:
            return
        try:
            snapshot: Snapshot | None = self.backend.snapshot()
        except Exception:
            snapshot = None
        self._call(self._snapshot_read, generation, snapshot)

    def _next_generation(self) -> int:
        self._generation += 1
        return self._generation

    def _snapshot_read(self, generation: int, snapshot: Snapshot | None) -> None:
        # Only the newest read wins, so a slow older read cannot overwrite a fresher one.
        if generation != self._generation:
            return
        if snapshot is None:
            self.notice = "Saved accounts could not be read. Check the Codex account store."
        else:
            self.snapshot = snapshot
        if self.loading:
            self.loading = False
            # An empty pool starts on Add account, the only action that can help.
            if self.view == "home" and self.snapshot is not None and not self.snapshot.accounts:
                self.index = ADD_INDEX
        self._draw()

    def _load_theme(self) -> None:
        try:
            theme = self.backend.theme()
        except Exception:
            return
        if theme in THEMES:
            self._call(self._theme_loaded, theme)

    def _theme_loaded(self, theme: Theme) -> None:
        self.saved_theme = theme
        self._draw()

    def _save_theme(self, theme: Theme) -> None:
        try:
            self.backend.set_theme(theme)
        except Exception:
            self._call(self._theme_save_failed)
        else:
            self._call(self._theme_saved, theme)

    def _theme_saved(self, theme: Theme) -> None:
        self.saved_theme = theme
        self._go("home")
        self.notice, self.busy = "Theme saved.", False
        self._draw()

    def _theme_save_failed(self) -> None:
        self.notice, self.busy = "Could not save the theme.", False
        self._draw()

    def _change(self, action: Operation, row: Row | None) -> None:
        """Apply one edit; input is ignored until it finishes."""
        if self.busy:
            return
        self.busy, self.notice = True, "Saving…"
        self.run_worker(partial(self._apply_change, action, row), thread=True)

    def _apply_change(self, action: Operation, row: Row | None) -> None:
        try:
            self.backend.change(action, row.ref if row is not None else None)
        except BackendError as error:  # Written for users.
            self._call(self._change_failed, str(error))
        except Exception:  # Raw system or upstream details never reach the screen.
            self._call(self._change_failed, "Could not save the account change.")
        else:
            self._read_snapshot()
            self._call(self._changed, action, row)

    def _changed(self, action: Operation, row: Row | None) -> None:
        self.target = None
        if action in ("remove", "switch"):
            self._set_view("home")
            self.index = 0
        self.notice = f"Pinned {row.label}." if action == "switch" and row else CHANGE_NOTICES[action]
        self.busy = False
        self._draw()

    def _change_failed(self, message: str) -> None:
        self.notice = message
        self.busy = False
        # Show the current entries so the user can choose again.
        self.reload()
        self._draw()

    # Polling for Watch (snapshot plus live usage every 60 s) and Auto-switch view (snapshot every 5 s)

    def _start_polling(self) -> None:
        self._cancel = threading.Event()
        self._querying = False
        self._observe()
        self._poll_timer = self.set_interval(WATCH_SECONDS if self.view == "watch" else AUTO_SECONDS, self._observe)

    def _stop_polling(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
        if self._poll_timer is not None:
            self._poll_timer.stop()
        self._cancel = None
        self._poll_timer = None
        self.checking = False

    def _observe(self) -> None:
        cancel = self._cancel
        if cancel is None or self._querying:
            return
        self._querying = True
        self.run_worker(partial(self._poll, cancel, self.view == "watch"), thread=True)

    def _poll(self, cancel: threading.Event, watch: bool) -> None:
        try:
            self._read_snapshot()
            if watch and not cancel.is_set():
                self._call(self._set_checking, cancel)
                found = self.backend.quotas(cancel)
                if not cancel.is_set():
                    self._call(self._merge_quotas, cancel, found)
        except Exception:
            if not cancel.is_set():
                self._call(self._show_notice, "Usage refresh unavailable. Cached readings are still shown.")
        finally:
            self._call(self._polled, cancel)

    def _set_checking(self, cancel: threading.Event) -> None:
        if cancel is self._cancel:
            self.checking = True
            self._draw()

    def _merge_quotas(self, cancel: threading.Event, found: dict[str, Quota]) -> None:
        # A live miss keeps the prior reading, marked stale, instead of blanking it.
        if cancel is not self._cancel:
            return
        old = self.live_quotas
        self.live_quotas = {id_: replace(old[id_], unavailable=True) if quota.unavailable and id_ in old else quota
                            for id_, quota in found.items()}
        self._draw()

    def _show_notice(self, notice: str) -> None:
        self.notice = notice
        self._draw()

    def _polled(self, cancel: threading.Event) -> None:
        if cancel is self._cancel:
            self._querying = False
            self.checking = False
            self._draw()
