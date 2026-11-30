"""The interactive dashboard (Claude Swap-style screens over the shared Codex account pool)."""
from __future__ import annotations

from ..backend import THEMES, Backend, LoginRequest, Theme
from . import appearance
from .app import CodexSwapApp, View

__all__ = ["CodexSwapApp", "View", "run_dashboard"]


def run_dashboard(backend: Backend, initial_view: View = "home", notice: str = "") -> LoginRequest | None:
    """Run the dashboard until the user quits (None) or picks a sign-in (the LoginRequest).

    Sign-in runs after the app exits, in the plain terminal; the CLI then relaunches the
    dashboard with the result as `notice`.
    """
    try:
        theme: Theme = backend.theme()
    except Exception:  # An unreadable preference behaves like a fresh install.
        theme = "auto"
    if theme not in THEMES:
        theme = "auto"
    # The background probe must run before Textual owns the terminal. Like Claude Swap, it always
    # asks (so cycling to auto later in the session works), at most once per process; the sign-in
    # relaunches reuse the answer.
    try:
        background = appearance.probe()
    except Exception:  # Detection must never stop the dashboard from opening.
        background = None
    app = CodexSwapApp(backend, initial_view, notice, theme=theme, background=background)
    try:
        # The mouse is on, as in Claude Swap's app: a click on a row, a button or a footer key acts
        # like its key. Every quit it can reach goes through quit_app, which waits for a hand-back.
        return app.run()
    finally:
        # Every exit path waits for an auto-switch engine's hand-back already; this covers an exit
        # that did not (an unexpected error), so a live engine's pin is handed back before we return.
        app.stop_engines()
