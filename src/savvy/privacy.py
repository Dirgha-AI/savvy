"""Privacy boundary: identifier redaction before text is stored or logged.

Stdlib-only identifier redaction. E-mail,
card, phone, Aadhaar, PAN, OTP and secret assignments are replaced with
``[LABEL]`` placeholders in a fixed order so the most specific pattern wins:
e-mail first, then card, phone and Aadhaar (a card is never misread as a
phone, and a 4-4-4 Aadhaar is never misread as a phone).

Redaction is idempotent: redacting already-redacted text changes nothing,
which keeps it safe to apply at every boundary (model prompt, receipt log).

Known secret values from a vault (or an explicit iterable) are scrubbed to
``[SECRET]`` too. ``redact_payload`` walks JSON-like structures so screenshot
metadata, log records and receipt payloads can be cleaned before serialization.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class Redaction:
    """Result of :func:`redact`: the cleaned text and what was removed."""

    text: str
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """Number of redactions across all labels."""
        return sum(self.counts.values())


def _bump(counts: dict[str, int], label: str) -> None:
    counts[label] = counts.get(label, 0) + 1


def _sub(pattern: re.Pattern, text: str, counts: dict[str, int], label: str) -> str:
    def _replace(match: re.Match) -> str:
        _bump(counts, label)
        return f"[{label}]"

    return pattern.sub(_replace, text)


# --- e-mail ---------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _redact_email(text: str, counts: dict[str, int]) -> str:
    return _sub(_EMAIL, text, counts, "EMAIL")


# --- card (13-19 digits, Luhn-valid) --------------------------------------
_CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _redact_card(text: str, counts: dict[str, int]) -> str:
    def _replace(match: re.Match) -> str:
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            _bump(counts, "CARD")
            return "[CARD]"
        return match.group()

    return _CARD.sub(_replace, text)


# --- phone (10-15 digits, must look like a phone) -------------------------
_PHONE = re.compile(r"(?<!\w)\+?\d[\d ()-]{8,}\d(?!\w)")
_AADHAAR_SHAPE = re.compile(r"^\d{4}[ -]\d{4}[ -]\d{4}$")
_DATE_PREFIX = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}")


def _redact_phone(text: str, counts: dict[str, int]) -> str:
    def _replace(match: re.Match) -> str:
        raw = match.group()
        digits = re.sub(r"\D", "", raw)
        if not 10 <= len(digits) <= 15:
            return raw
        if _AADHAAR_SHAPE.match(raw):
            return raw  # 4-4-4 grouping is Aadhaar's job, not phone's
        separated = any(ch in raw for ch in " ()-") or raw.startswith("+")
        if not separated and len(digits) != 10:
            return raw  # bare 11-15 digits need a country code or separators
        if _DATE_PREFIX.match(raw):
            return raw  # a date, not a phone
        _bump(counts, "PHONE")
        return "[PHONE]"

    return _PHONE.sub(_replace, text)


# --- Aadhaar (12 digits, optionally 4-4-4) --------------------------------
_AADHAAR = re.compile(
    r"(?<!\d)(?<!\d[ -])\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)(?![ -]?\d)"
)


def _redact_aadhaar(text: str, counts: dict[str, int]) -> str:
    return _sub(_AADHAAR, text, counts, "AADHAAR")


# --- PAN ------------------------------------------------------------------
_PAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{5}[0-9]{4}[A-Z](?![A-Za-z0-9])")


def _redact_pan(text: str, counts: dict[str, int]) -> str:
    return _sub(_PAN, text, counts, "PAN")


# --- OTP / verification code ----------------------------------------------
_OTP = re.compile(
    r"\b(?:otp|code|verification|2fa)\b[^\d\n]{0,20}(\d{4,8})\b", re.IGNORECASE
)


def _redact_otp(text: str, counts: dict[str, int]) -> str:
    def _replace(match: re.Match) -> str:
        value = match.group(1)
        if len(value) == 4 and 1900 <= int(value) <= 2099:
            return match.group()  # a year, not an OTP
        _bump(counts, "OTP")
        whole = match.group()
        start, end = match.span(1)
        return whole[: start - match.start()] + "[OTP]" + whole[end - match.start():]

    return _OTP.sub(_replace, text)


# --- secret assignment ----------------------------------------------------
_SECRET = re.compile(
    r"\b(password|passwd|api[_-]?key|token|secret)\b\s*[:=]\s*\S+", re.IGNORECASE
)


def _redact_secret(text: str, counts: dict[str, int]) -> str:
    def _replace(match: re.Match) -> str:
        _bump(counts, "SECRET")
        return f"{match.group(1)}=[SECRET]"

    return _SECRET.sub(_replace, text)


_STAGES = (
    _redact_email,
    _redact_card,
    _redact_phone,
    _redact_aadhaar,
    _redact_pan,
    _redact_otp,
    _redact_secret,
)


def known_secret_values(source: object | None) -> tuple[str, ...]:
    """Normalize a vault (``values()``) or an iterable into sorted secret values.

    Vaults and iterables are accepted so redaction helpers work with any plug.
    Values are de-duplicated, non-empty strings only, longest first so a secret
    that contains another is replaced as a whole.
    """
    if source is None:
        return ()
    if isinstance(source, str):
        raw: object = (source,)
    else:
        values_fn = getattr(source, "values", None)
        if callable(values_fn):
            try:
                raw = values_fn()
            except Exception:
                raw = ()
        else:
            raw = source
    try:
        candidates = list(raw)  # type: ignore[arg-type]
    except TypeError:
        return ()
    out: list[str] = []
    for value in candidates:
        if isinstance(value, str) and value and value not in out:
            out.append(value)
    out.sort(key=len, reverse=True)
    return tuple(out)


def _redact_known(text: str, counts: dict[str, int], values: tuple[str, ...]) -> str:
    for value in values:
        occurrences = text.count(value)
        if occurrences:
            counts["SECRET"] = counts.get("SECRET", 0) + occurrences
            text = text.replace(value, "[SECRET]")
    return text


_NOT_LABEL = re.compile(r"[^A-Za-z0-9]+")


def _label(key: str) -> str:
    return _NOT_LABEL.sub("_", key).strip("_").upper() or "REDACTED"


def _redact_extra(
    text: str, counts: dict[str, int], extra: dict[str, re.Pattern]
) -> str:
    for key, pattern in extra.items():
        label = _label(key)

        def _replace(match: re.Match, label: str = label) -> str:
            _bump(counts, label)
            return f"[{label}]"

        text = pattern.sub(_replace, text)
    return text


_PLACEHOLDER_TOKEN = re.compile(
    r"\{\{\s*secret:\s*[A-Za-z0-9][A-Za-z0-9_.-]*\s*\}\}", re.IGNORECASE
)


def redact(
    text: str,
    extra: dict[str, re.Pattern] | None = None,
    secrets: object | None = None,
) -> Redaction:
    """Redact identifiers from ``text`` and report what was removed.

    ``extra`` maps a label to a compiled pattern; matches become
    ``[LABEL]`` with the label upper-cased from the key. ``secrets`` may be a
    vault (anything with ``values()``) or an iterable of literal secret values;
    every occurrence is replaced with ``[SECRET]``. ``{{secret:name}}`` handles
    are preserved: they are references, not secret assignments.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    counts: dict[str, int] = {}
    held: list[str] = []

    def _hold(match: re.Match) -> str:
        held.append(match.group(0))
        return f"\x00SAVVY_SECRET_HANDLE_{len(held) - 1}\x00"

    text = _PLACEHOLDER_TOKEN.sub(_hold, text)
    for stage in _STAGES:
        text = stage(text, counts)
    if extra:
        text = _redact_extra(text, counts, extra)
    values = known_secret_values(secrets)
    if values:
        text = _redact_known(text, counts, values)
    for index, original in enumerate(held):
        text = text.replace(f"\x00SAVVY_SECRET_HANDLE_{index}\x00", original)
    return Redaction(text=text, counts=counts)


def redact_for_model(
    text: str,
    extra: dict[str, re.Pattern] | None = None,
    secrets: object | None = None,
) -> str:
    """Redacted text only: what may be sent to a model or stored."""
    return redact(text, extra, secrets).text


def redact_for_receipt(payload: str, secrets: object | None = None) -> str:
    """Redacted text only: what may be written into a receipt payload."""
    return redact(payload, secrets=secrets).text


def contains_sensitive(text: str, secrets: object | None = None) -> bool:
    """True when :func:`redact` would remove anything from ``text``."""
    return redact(text, secrets=secrets).total > 0


def redact_payload(
    value: object,
    secrets: object | None = None,
    extra: dict[str, re.Pattern] | None = None,
    _depth: int = 0,
) -> object:
    """Recursively redact string keys and values in a JSON-like structure.

    Dicts, lists and tuples are copied; strings are redacted with
    :func:`redact_for_model`; other scalars pass through unchanged. Walk depth
    is bounded so a hostile cyclic structure cannot recurse forever.
    """
    if _depth > 32:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return redact_for_model(value, extra=extra, secrets=secrets)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            safe_key = redact_for_model(key, extra=extra, secrets=secrets) if isinstance(key, str) else key
            out[safe_key] = redact_payload(item, secrets, extra, _depth + 1)
        return out
    if isinstance(value, list):
        return [redact_payload(item, secrets, extra, _depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_payload(item, secrets, extra, _depth + 1) for item in value)
    return value


def redact_metadata(
    metadata: object,
    secrets: object | None = None,
    extra: dict[str, re.Pattern] | None = None,
) -> object:
    """Alias for :func:`redact_payload` for screenshot/log metadata fixtures."""
    return redact_payload(metadata, secrets=secrets, extra=extra)
