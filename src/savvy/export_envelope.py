"""dirgha.export-envelope/v1 — the shared export envelope and redaction rules.

Dirgha-AI/dirgha owns the envelope schema (``src/observability/export-envelope
.schema.json``) and the redaction patterns (``src/observability/redaction-
patterns.json``); this directory vendors byte-identical copies (checked by
Dirgha-AI/.github ``scripts/contracts.mjs``). Savvy keeps its own signed
receipt records; this module only adds the shared envelope and the public
redaction pass around them.
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ENVELOPE_SCHEMA = "dirgha.export-envelope/v1"
ENVELOPE_SCHEMA_FILE = "src/savvy/export_envelope.schema.json"
REDACTION_PATTERNS_FILE = "src/savvy/redaction-patterns.json"
ENVELOPE_FORMATS = (
    "session-json",
    "session-jsonl",
    "session-html",
    "audit-bundle",
    "siem-jsonl",
    "siem-cef",
)
_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)

_RULES = json.loads((Path(__file__).with_name("redaction-patterns.json")).read_text(encoding="utf-8"))
_PATTERNS = [
    (re.compile(entry["source"], re.IGNORECASE if "i" in entry.get("flags", "") else 0), entry["source"])
    for entry in _RULES["patterns"]
]
_OPAQUE = re.compile(_RULES["opaqueToken"]["pattern"])
_OPAQUE_MIN_LENGTH = int(_RULES["opaqueToken"]["minLength"])
_OPAQUE_MIN_ENTROPY = float(_RULES["opaqueToken"]["minEntropy"])
_REDACTED = _RULES["redacted"]
_SECRET_KEY = re.compile(_RULES["secretKeys"], re.IGNORECASE)


def _now() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entropy(token: str) -> float:
    counts: dict[str, int] = {}
    for char in token:
        counts[char] = counts.get(char, 0) + 1
    return -sum((n / len(token)) * math.log2(n / len(token)) for n in counts.values())


def _is_opaque_secret(token: str) -> bool:
    if len(token) < _OPAQUE_MIN_LENGTH or token.startswith("/"):
        return False
    if not (any(c.islower() for c in token) and any(c.isupper() for c in token) and any(c.isdigit() for c in token)):
        return False
    return _entropy(token) >= _OPAQUE_MIN_ENTROPY


def _keep_prefix(match: re.Match[str]) -> str:
    text = match.group(0)
    return f"{match.group(1)}{_REDACTED}" if match.groups() else _REDACTED


def redact_secrets(text: str) -> str:
    """Scrub known provider secret shapes (shared rule list)."""
    out = text
    for pattern, _source in _PATTERNS:
        out = pattern.sub(_keep_prefix, out)
    return out


def redact_opaque_secrets(text: str) -> str:
    """Scrub unlabelled high-entropy credentials without a provider prefix."""
    return _OPAQUE.sub(lambda m: _REDACTED if _is_opaque_secret(m.group(0)) else m.group(0), text)


def redact_home_path(text: str, home: str | None = None) -> str:
    """Replace the user's home directory with ``~``."""
    base = home if home is not None else os.path.expanduser("~")
    if len(base) < 2:
        return text
    return text.replace(base, "~")


def redact_text(text: str, *, home: str | None = None) -> str:
    """Full public-export scrub: home paths, then known and opaque secrets."""
    return redact_opaque_secrets(redact_secrets(redact_home_path(text, home)))


def redact_value(value: Any, *, home: str | None = None) -> Any:
    """Deep redaction for JSON-shaped values; secret-looking keys are dropped."""
    if isinstance(value, str):
        return redact_text(value, home=home)
    if isinstance(value, list):
        return [redact_value(item, home=home) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if _SECRET_KEY.match(str(key)):
                out[key] = _REDACTED
            else:
                out[key] = redact_value(item, home=home)
        return out
    return value


def wrap_export(
    payload: Any,
    *,
    format: str,
    source: str = "savvy",
    exported_at: str | None = None,
    redacted: bool = True,
    home: str | None = None,
) -> dict:
    """Build a dirgha.export-envelope/v1 envelope around one export payload."""
    if format not in ENVELOPE_FORMATS:
        raise ValueError(f"unsupported export format {format!r}")
    envelope = {
        "schema": ENVELOPE_SCHEMA,
        "source": source,
        "format": format,
        "exportedAt": exported_at or _now(),
        "redacted": bool(redacted),
    }
    envelope["payload"] = redact_value(payload, home=home) if redacted else payload
    violations = validate_envelope(envelope)
    if violations:
        raise ValueError(f"export envelope is invalid: {violations[0]}")
    return envelope


def validate_envelope(value: object) -> list[str]:
    """Violations of dirgha.export-envelope/v1; an empty list means valid."""
    if not isinstance(value, Mapping):
        return ["envelope must be an object"]
    violations: list[str] = []
    for field in ("schema", "source", "format", "exportedAt", "redacted"):
        if field not in value:
            violations.append(f"{field} is required")
    if "schema" in value and value["schema"] != ENVELOPE_SCHEMA:
        violations.append("schema must be dirgha.export-envelope/v1")
    if "source" in value and (not isinstance(value["source"], str) or not value["source"]):
        violations.append("source must be a non-empty string")
    if "format" in value and value["format"] not in ENVELOPE_FORMATS:
        violations.append("format is not one of the dirgha.export-envelope/v1 formats")
    if "exportedAt" in value and (
        not isinstance(value["exportedAt"], str) or not _RFC3339.match(value["exportedAt"])
    ):
        violations.append("exportedAt must be an RFC 3339 date-time")
    if "redacted" in value and not isinstance(value["redacted"], bool):
        violations.append("redacted must be a boolean")
    return violations
