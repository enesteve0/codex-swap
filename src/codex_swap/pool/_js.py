"""JavaScript string semantics that codex-multi-auth's file formats depend on."""
from __future__ import annotations

import math

# String.prototype.trim: WhiteSpace (incl. U+FEFF and Unicode Zs) plus LineTerminator.
# Python's str.strip() differs: it also strips U+001C..U+001F and U+0085, and keeps U+FEFF.
_JS_WHITESPACE = (
    "\t\n\v\f\r            "
    "      　﻿"
)


def js_trim(value: str) -> str:
    return value.strip(_JS_WHITESPACE)


def js_number(value: float | int) -> str:
    """Number.prototype.toString for finite and non-finite numbers."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0:
        return "0"
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    if "e" in text:
        mantissa, exponent = text.split("e")
        sign = "-" if exponent.startswith("-") else "+"
        text = f"{mantissa.removesuffix('.0')}e{sign}{exponent.lstrip('+-').lstrip('0') or '0'}"
    return text


def join_part(value: object) -> str:
    """How Array.prototype.join renders one element: null and undefined become ""."""
    if value is None:
        return ""
    if isinstance(value, (bool, int, float)):
        return js_number(value)
    return str(value)
