"""A stand-in for rumps 0.4.0 and AppKit, for the menu bar's tests (test_menubar_app.py, menubar_child.py).

The real ones never load in a test (conftest refuses the import), and nothing here touches AppKit:
``install`` puts these modules into sys.modules, which an ``import rumps`` finds before any import
machinery runs. Only the surface Codex Swap's binding uses (Claude Swap's): ``App`` (title, menu,
run), ``MenuItem`` (title, callback, state, add, ``_menuitem``), ``Timer``, ``notification``,
``alert``, ``quit_application``, ``rumps.NSApp._ns_to_py_and_callback`` (the callback registry the
binding purges), ``events.before_start`` and ``events.before_quit``, and AppKit's activation policy.
Everything is recorded on a ``FakeRumps``. Modelled on rumps 0.4.0's source (read as text): ``App.run``
calls PyObjC's ``installMachInterrupt()``, which hands SIGINT to Cocoa, then emits ``before_start``;
``quit_application`` ends in ``applicationWillTerminate_``, which emits ``before_quit``. The fake does
the same; Cocoa's SIGINT handler lives outside Python (no Python handler, no wakeup byte), which
``SIG_IGN`` stands in for.
"""
from __future__ import annotations

import importlib.machinery
import sys
import types
from collections.abc import Callable
from typing import Any


class FakeNSMenuItem:
    def __init__(self, owner: MenuItem) -> None:
        self.owner = owner
        self.tooltip: str | None = None

    def setToolTip_(self, text: str) -> None:  # noqa: N802 - AppKit's name
        self.tooltip = text

    def submenu(self) -> FakeNSMenu | None:
        return FakeNSMenu(self.owner.children) if self.owner.children else None


class FakeNSMenu:
    def __init__(self, children: list[Any]) -> None:
        self.children = children

    def itemArray(self) -> list[FakeNSMenuItem]:  # noqa: N802 - AppKit's name
        return [child._menuitem for child in self.children if child is not None]


class FakeRumps:
    """The recorded state of one fake rumps."""

    def __init__(self) -> None:
        self.notifications: list[tuple[str, str, str]] = []
        self.alerts: list[dict[str, Any]] = []
        self.answers: list[int] = []  # what the next alerts return (1 = OK); 0 once empty
        self.quit_calls = 0
        self.apps: list[Any] = []
        self.timers: list[Any] = []
        self.registry: dict[Any, Any] = {}  # rumps' NSApp._ns_to_py_and_callback
        self.activation_policy: list[int] = []
        self.on_run: Callable[[Any], None] | None = None


class EventEmitter:
    """rumps.events.EventEmitter: callbacks run in turn, an exception in one is printed, not raised."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.callbacks: list[Callable[..., Any]] = []

    def register(self, func: Callable[..., Any]) -> Callable[..., Any]:
        self.callbacks.append(func)
        return func

    def emit(self, *args: Any) -> None:
        import traceback
        for callback in list(self.callbacks):
            try:
                callback(*args)
            except Exception:  # noqa: BLE001 - as rumps does
                traceback.print_exc()


def build(state: FakeRumps) -> tuple[types.ModuleType, types.ModuleType]:
    rumps = types.ModuleType("rumps")
    rumps.__spec__ = importlib.machinery.ModuleSpec("rumps", None)
    rumps.__codex_swap_fake__ = True  # type: ignore[attr-defined]

    class MenuItem:
        def __init__(self, title: str, callback: Callable[[Any], None] | None = None, **_: Any) -> None:
            self.title = title
            self.callback = callback
            self.state = 0
            self.children: list[Any] = []
            self._menuitem = FakeNSMenuItem(self)
            state.registry[self._menuitem] = (self, callback)  # the leak rumps has

        def add(self, item: Any) -> None:
            self.children.append(item)

        def click(self) -> None:
            assert self.callback is not None, f"{self.title!r} has no callback"
            self.callback(self)

        def __repr__(self) -> str:
            return f"MenuItem({self.title!r})"

    class Menu(list):
        """App.menu: assigning a list adds to it (rumps' setter is ``update``); ``clear`` empties."""

        @property
        def _menu(self) -> FakeNSMenu:
            return FakeNSMenu(self)

    class App:
        def __init__(self, name: str, title: str | None = None, quit_button: Any = "Quit", **_: Any) -> None:
            self.name = name
            self.title = title if title is not None else name
            self.quit_button = quit_button
            self._menu = Menu()
            state.apps.append(self)

        @property
        def menu(self) -> Menu:
            return self._menu

        @menu.setter
        def menu(self, items: list[Any]) -> None:
            self._menu.extend(items)

        def run(self) -> None:
            import signal
            # PyObjC's installMachInterrupt(): SIGINT now goes to Cocoa (NSApp.terminate_), not Python.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            events.before_start.emit()
            if state.on_run is not None:
                state.on_run(self)

    class Timer:
        def __init__(self, callback: Callable[[Any], None], interval: float) -> None:
            self.callback = callback
            self.interval = interval
            self.running = False
            self.history: list[str] = []
            state.timers.append(self)

        def start(self) -> None:
            self.running = True
            self.history.append(f"start {self.interval}")

        def stop(self) -> None:
            self.running = False
            self.history.append("stop")

        def fire(self) -> None:
            self.callback(self)

    def notification(title: str, subtitle: str, message: str, **_: Any) -> None:
        state.notifications.append((title, subtitle, message))

    def alert(title: str | None = None, message: str = "", ok: str | None = None, cancel: str | None = None,
              **_: Any) -> int:
        state.alerts.append({"title": title, "message": message, "ok": ok, "cancel": cancel})
        return state.answers.pop(0) if state.answers else 0

    def quit_application(sender: Any = None) -> None:
        state.quit_calls += 1
        events.before_quit.emit()  # applicationWillTerminate_

    events = types.SimpleNamespace(before_start=EventEmitter("before_start"), before_quit=EventEmitter("before_quit"))
    rumps.events = events  # type: ignore[attr-defined]
    rumps.MenuItem = MenuItem  # type: ignore[attr-defined]
    rumps.App = App  # type: ignore[attr-defined]
    rumps.Timer = Timer  # type: ignore[attr-defined]
    rumps.notification = notification  # type: ignore[attr-defined]
    rumps.alert = alert  # type: ignore[attr-defined]
    rumps.quit_application = quit_application  # type: ignore[attr-defined]
    inner = types.SimpleNamespace(NSApp=types.SimpleNamespace(_ns_to_py_and_callback=state.registry))
    rumps.rumps = inner  # type: ignore[attr-defined]

    appkit = types.ModuleType("AppKit")
    appkit.__spec__ = importlib.machinery.ModuleSpec("AppKit", None)
    appkit.NSApplicationActivationPolicyAccessory = 1  # type: ignore[attr-defined]

    class NSApplication:
        @staticmethod
        def sharedApplication() -> Any:  # noqa: N802 - AppKit's name
            return types.SimpleNamespace(setActivationPolicy_=state.activation_policy.append)

    appkit.NSApplication = NSApplication  # type: ignore[attr-defined]
    return rumps, appkit


def install(setitem: Callable[[Any, str, Any], None]) -> FakeRumps:
    """Put a fake rumps and AppKit into sys.modules with ``setitem`` (``monkeypatch.setitem``, so the
    test restores them), and return what they record."""
    state = FakeRumps()
    rumps, appkit = build(state)
    setitem(sys.modules, "rumps", rumps)
    setitem(sys.modules, "AppKit", appkit)
    return state


def walk(items: list[Any], depth: int = 0) -> list[str]:
    """The menu as indented lines: "---" for a separator, "[x]" for a checked item, "(-)" for one
    without a callback (rumps draws it greyed out)."""
    lines: list[str] = []
    for item in items:
        if item is None:
            lines.append("  " * depth + "---")
            continue
        mark = "[x] " if item.state else ""
        grey = " (-)" if item.callback is None and not item.children else ""
        lines.append("  " * depth + f"{mark}{item.title}{grey}")
        lines.extend(walk(item.children, depth + 1))
    return lines
