"""RFC 8785 JSON Canonicalization Scheme (JCS), stdlib-only.

``canonical_jcs(obj)`` returns the exact UTF-8 bytes RFC 8785 prescribes:
object members sorted by UTF-16 code units of their keys, no insignificant
whitespace, minimal string escaping, and ECMAScript ``Number::toString``
formatting for finite doubles (``1.0`` -> ``1``, ``1e-7`` -> ``1e-7``,
``-0`` -> ``0``). NaN and infinities are rejected, as are unpaired
surrogates and non-string object keys.

This is the canonical byte form for receipt v1 hashes and signatures so an
offline verifier in another language can reproduce them without Python's
``json.dumps`` quirks.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal


def _escape_string(value: str) -> str:
    for ch in value:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            raise ValueError("JCS strings must not contain unpaired surrogates")
    # json.dumps with ensure_ascii=False escapes only quote, backslash and
    # C0 controls (using \\b \\f \\n \\r \\t and lowercase \\u00xx), which is
    # exactly RFC 8785's minimal escaping; non-ASCII passes through as UTF-8.
    return json.dumps(value, ensure_ascii=False)


def _jcs_number(value: float) -> str:
    """Format a finite double as ECMAScript Number::toString (RFC 8785 §3.2.2.3)."""
    if not math.isfinite(value):
        raise ValueError("RFC 8785 forbids NaN and Infinity")
    if value == 0.0:
        return "0"
    negative = value < 0
    _sign, digit_tuple, exponent = Decimal(repr(abs(float(value)))).as_tuple()
    digits = list(digit_tuple)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    text = "".join(str(d) for d in digits)
    k = len(digits)
    n = k + exponent
    if k <= n <= 21:
        rendered = text + "0" * (n - k)
    elif 0 < n <= 21:
        rendered = text[:n] + "." + text[n:]
    elif -6 < n <= 0:
        rendered = "0." + "0" * (-n) + text
    else:
        exp = n - 1
        mantissa = text if k == 1 else text[0] + "." + text[1:]
        rendered = mantissa + "e" + ("+" if exp >= 0 else "-") + str(abs(exp))
    return "-" + rendered if negative else rendered


def _utf16_sort_key(key: str) -> bytes:
    try:
        return key.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise ValueError("JCS object keys must be valid Unicode strings") from exc


def _write(value: object, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, str):
        out.append(_escape_string(value))
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, float):
        out.append(_jcs_number(value))
    elif isinstance(value, dict):
        items = []
        for key in value:
            if not isinstance(key, str):
                raise TypeError("JCS object keys must be strings")
            items.append((_utf16_sort_key(key), key))
        items.sort(key=lambda pair: pair[0])
        out.append("{")
        for index, (_sort_key, key) in enumerate(items):
            if index:
                out.append(",")
            out.append(_escape_string(key))
            out.append(":")
            _write(value[key], out)
        out.append("}")
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out)
        out.append("]")
    else:
        raise TypeError(f"JCS cannot serialize {type(value).__name__}")


def canonical_jcs(obj: object) -> bytes:
    """Return RFC 8785 canonical UTF-8 bytes for a JSON-compatible value."""
    out: list[str] = []
    _write(obj, out)
    return "".join(out).encode("utf-8")
