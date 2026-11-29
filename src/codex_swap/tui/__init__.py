"""The interactive dashboard (ported from the TypeScript dashboard)."""
from __future__ import annotations

from ..backend import Backend, LoginRequest
from .app import CodexSwapApp, View

__all__ = ["CodexSwapApp", "View", "run_dashboard"]


def run_dashboard(backend: Backend, initial_view: View = "home", notice: str = "") -> LoginRequest | None:
    """Run the dashboard until the user quits (None) or picks a sign-in (the LoginRequest).

    Sign-in runs after the app exits, in the plain terminal; the CLI then relaunches the
    dashboard with the result as `notice`.
    """
    return CodexSwapApp(backend, initial_view, notice).run(mouse=False)
