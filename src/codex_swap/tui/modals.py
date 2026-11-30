"""Modal screens: the confirmations (going live, removing an account) and the failed-action output.

``ConfirmModal`` and ``OutputModal`` are ported from Claude Swap's tui/modals.py
(realiti4/claude-swap, MIT), as in 1.2.0: the action button comes first and has focus, so Enter
confirms. Claude Swap's ``OutputModal`` shows an action's captured, colored output; Codex Swap's
dashboard runs no command, so it shows the failure's message, written for users (a
``BackendError``) or a generic one, and never a token or an upstream response.
"""
from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static


class ConfirmModal(ModalScreen[bool]):
    """Yes/No confirmation. Dismisses with True only on explicit confirm.

    Keyboard-first: ←/→ move between the buttons (Enter presses the focused one), y/n answer
    directly, Esc cancels. Clicking still works.
    """

    AUTO_FOCUS = "#yes"
    view = "confirm"
    BINDINGS = [
        Binding("y", "confirm", "Yes", show=False),
        Binding("n,escape", "cancel", "No", show=False),
        Binding("left", "app.focus_previous", show=False),
        Binding("right", "app.focus_next", show=False),
    ]

    def __init__(self, message: str, *, title: str = "Confirm", yes_label: str = "Yes") -> None:
        super().__init__()
        self._title = title
        self._message = message
        self._yes_label = yes_label

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Static(self._title, classes="modal-title", markup=False)
            yield Static(self._message, classes="modal-body", markup=False)
            with Horizontal(classes="modal-buttons"):
                yield Button(self._yes_label, id="yes")
                yield Button("Cancel", id="no")
            yield Static(f"← → · enter  ·  y {self._yes_label.lower()}  ·  n / esc cancel", classes="modal-hint",
                         markup=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class OutputModal(ModalScreen[None]):
    """A failed action's output, scrollable. Escape, q or Enter closes it."""

    view = "output"
    BINDINGS = [Binding("escape,q,enter", "dismiss_modal", "Close", show=False)]

    def __init__(self, title: str, output: str) -> None:
        super().__init__()
        self._title = title
        self._output = output

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-box-wide"):
            yield Static(self._title, classes="modal-title", markup=False)
            with VerticalScroll(classes="modal-output"):
                yield Static(Text(self._output.rstrip() or "(no output)"), markup=False)
            with Horizontal(classes="modal-buttons"):
                yield Button("Close", id="close")
            yield Static("esc close", classes="modal-hint", markup=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_dismiss_modal(self) -> None:
        self.dismiss(None)
