"""Modal screens: the confirmation the Auto-switch view asks before going live.

``ConfirmModal`` is ported from Claude Swap's tui/modals.py (realiti4/claude-swap, MIT), as in 1.2.0:
the action button comes first and has focus, so Enter confirms. The remove confirmation keeps its
own modal (``app.RemoveConfirm``, Cancel first) until the parity polish phase.
"""
from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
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
