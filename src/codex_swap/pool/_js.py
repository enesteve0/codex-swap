"""JavaScript value semantics that codex-multi-auth's file formats depend on.

Values are JSON values as Python parses them: None, bool, int, float, str, list, dict.
"""
from __future__ import annotations

import math
import re
from decimal import Decimal

MAX_SAFE_INTEGER = 2**53 - 1

# String.prototype.trim: WhiteSpace (incl. U+FEFF and Unicode Zs) plus LineTerminator.
# Python's str.strip() differs: it also strips U+001C..U+001F and U+0085, and keeps U+FEFF.
_JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def js_trim(value: str) -> str:
    return value.strip(_JS_WHITESPACE)


def is_number(value: object) -> bool:
    """typeof value === "number" (bool is an int in Python, not in JS)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def js_double(value: int | float) -> float:
    """The double JS holds for a number: large ints round, ints past the float range are ±Infinity."""
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def is_finite_number(value: object) -> bool:
    """typeof value === "number" && Number.isFinite(value)."""
    return is_number(value) and math.isfinite(js_double(value))  # type: ignore[arg-type]


def is_safe_integer(value: object) -> bool:
    """Number.isSafeInteger(value)."""
    if not is_number(value) or (isinstance(value, float) and not value.is_integer()):
        return False
    return abs(value) <= MAX_SAFE_INTEGER  # type: ignore[arg-type]


def js_number(value: float | int) -> str:
    """Number.prototype.toString (also how JSON.stringify prints a finite number)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and abs(value) <= MAX_SAFE_INTEGER:
        return str(value)
    value = js_double(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0:
        return "0"
    # Shortest round-trip digits s and exponent n with value = 0.s × 10^n (ECMA-262 Number::toString).
    _, digit_tuple, exponent = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, digit_tuple)).rstrip("0")
    k, n = len(digits), exponent + len(digit_tuple)  # type: ignore[operator]
    sign = "-" if value < 0 else ""
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return f"{sign}{digits[:n]}.{digits[n:]}"
    if -6 < n <= 0:
        return f"{sign}0.{'0' * -n}{digits}"
    mantissa = digits[0] + (f".{digits[1:]}" if k > 1 else "")
    return f"{sign}{mantissa}e{'+' if n > 0 else '-'}{abs(n - 1)}"


def join_part(value: object) -> str:
    """How Array.prototype.join renders one element: null and undefined become ""."""
    if value is None:
        return ""
    if isinstance(value, (bool, int, float)):
        return js_number(value)
    if isinstance(value, list):
        return ",".join(join_part(item) for item in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def js_truthy(value: object) -> bool:
    """JS truthiness: unlike Python, empty lists and dicts are truthy."""
    if isinstance(value, (list, dict)):
        return True
    if is_number(value):
        return value == value and value != 0  # NaN and ±0 are falsy
    return bool(value)


def js_strict_equal(a: object, b: object) -> bool:
    """a === b. Objects and arrays are equal only to themselves."""
    if is_number(a) and is_number(b):
        return js_double(a) == js_double(b)  # type: ignore[arg-type]
    if isinstance(a, (list, dict)) or isinstance(b, (list, dict)):
        return a is b
    return type(a) is type(b) and a == b


def _to_primitive(value: object) -> object:
    """ToPrimitive with the number hint: objects and arrays become strings."""
    return join_part(value) if isinstance(value, (list, dict)) else value


_DECIMAL = re.compile(r"[+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)")
_RADIX = re.compile(r"0([xXoObB])([0-9a-zA-Z]+)")


def js_to_number(value: object) -> float:
    """ToNumber for JSON values (None is null, so 0)."""
    value = _to_primitive(value)
    if value is None or isinstance(value, bool):
        return float(bool(value))
    if is_number(value):
        return js_double(value)  # type: ignore[arg-type]
    text = js_trim(str(value))
    if not text:
        return 0.0
    if _DECIMAL.fullmatch(text):
        return float(text)
    radix = _RADIX.fullmatch(text)
    if radix:
        try:
            return js_double(int(radix[2], {"x": 16, "o": 8, "b": 2}[radix[1].lower()]))
        except ValueError:
            pass
    return math.nan


def js_less_than(x: object, y: object) -> bool | None:
    """IsLessThan(x, y): None when a side converts to NaN. Strings compare by UTF-16 code unit."""
    px, py = _to_primitive(x), _to_primitive(y)
    if isinstance(px, str) and isinstance(py, str):
        return px.encode("utf-16-be", "surrogatepass") < py.encode("utf-16-be", "surrogatepass")
    nx, ny = js_to_number(px), js_to_number(py)
    if math.isnan(nx) or math.isnan(ny):
        return None
    return nx < ny
