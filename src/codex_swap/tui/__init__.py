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
        theme = "System"
    if theme not in THEMES:
        theme = "System"
    # The background probe must run before Textual owns the terminal. Like Claude Swap, it always
    # asks (so choosing System later in the session works), at most once per process; the sign-in
    # relaunches reuse the answer.
    try:
        background = appearance.probe()
    except Exception:  # Detection must never stop the dashboard from opening.
        background = None
    app = CodexSwapApp(backend, initial_view, notice, theme=theme, background=background)
    try:
        return app.run(mouse=False)
    finally:
        # Every exit path waits for an auto-switch engine's hand-back already; this covers an exit
        # that did not (an unexpected error), so a live engine's pin is handed back before we return.
        app.stop_engines()
