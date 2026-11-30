"""The base of the dashboard's screens, shared by app.py and autoview.py."""
from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Literal

from textual.screen import Screen

if TYPE_CHECKING:
    from .app import CodexSwapApp

# "usage": each tick reads the snapshot and asks the usage store, which fetches what is due.
# "store": each tick reads the snapshot and the store without fetching (Claude Swap's store-only
# lane, while the Auto-switch view's engine is the only fetcher).
Polling = Literal["usage", "store"]


class CodexScreen(Screen):
    """A dashboard screen: names the polling it wants and redraws when the app's state changes."""

    POLL: ClassVar[Polling | None] = None
    view: str = ""

    @property
    def codex(self) -> CodexSwapApp:
        return self.app  # type: ignore[return-value]

    def on_screen_resume(self) -> None:
        if self.app.screen is self:
            self.codex.set_polling(self.POLL)
