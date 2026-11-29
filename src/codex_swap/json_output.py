"""The ``--json`` envelope: ``schemaVersion`` and the structured error.

The generic parts of Claude Swap's json_output.py (realiti4/claude-swap, MIT). Scripts key off
``schemaVersion``; it changes only on a breaking change to a payload shape.
"""
from __future__ import annotations

from typing import Any

SCHEMA_VERSION = 1


def versioned(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` with ``schemaVersion`` first."""
    return {"schemaVersion": SCHEMA_VERSION, **payload}


def error_envelope(error_type: str, message: str) -> dict[str, Any]:
    """The payload printed to stdout for a handled error in JSON mode (exit status 1)."""
    return {"schemaVersion": SCHEMA_VERSION, "error": {"type": error_type, "message": message}}
