"""Structural validation for hash-chained receipt records.

``schema/receipt.schema.json`` is the published contract; this module is its
dependency-free (stdlib-only) enforcement, plus the chain invariants from
:func:`savvy.receipts.verify` reported per line instead of failing fast.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# Single source of truth for the receipt boundary and canonical hashing.
from .receipts import _FORBIDDEN_KEYS, _hash

HEX64 = re.compile(r"^[0-9a-f]{64}$")
PREV = re.compile(r"^(GENESIS|[0-9a-f]{64})$")
FIELDS = ("seq", "prev", "kind", "payload", "hash")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_judge_fields(payload: dict) -> list[str]:
    """Validate optional additive judge signal fields when present."""
    errors: list[str] = []
    for key in ("prompt_injection_detected", "bot_block_or_captcha_detected"):
        if key in payload and not isinstance(payload[key], bool):
            errors.append(f"payload {key} must be a boolean, got {payload[key]!r}")
    if "reasons" in payload:
        reasons = payload["reasons"]
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            errors.append(f"payload reasons must be a list of strings, got {reasons!r}")
    if "confidence" in payload:
        confidence = payload["confidence"]
        if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                or not 0.0 <= float(confidence) <= 1.0):
            errors.append(f"payload confidence must be a number in [0, 1], got {confidence!r}")
    if "redacted_excerpt" in payload and not isinstance(payload["redacted_excerpt"], str):
        errors.append(
            f"payload redacted_excerpt must be a string, got {payload['redacted_excerpt']!r}"
        )
    return errors


def validate_receipt(rec: dict) -> list[str]:
    """Return human-readable problems with one receipt record (empty = valid)."""
    if not isinstance(rec, dict):
        return ["record is not a JSON object"]
    errors: list[str] = []
    for key in FIELDS:
        if key not in rec:
            errors.append(f"missing required key {key!r}")
    for key in rec:
        if key not in FIELDS:
            errors.append(f"unexpected key {key!r}")
    if "seq" in rec and not (_is_int(rec["seq"]) and rec["seq"] >= 0):
        errors.append(f"seq must be an integer >= 0, got {rec['seq']!r}")
    if "prev" in rec and not (isinstance(rec["prev"], str) and PREV.match(rec["prev"])):
        errors.append(f"prev must be 'GENESIS' or 64 lowercase hex chars, got {rec['prev']!r}")
    if "kind" in rec and not (isinstance(rec["kind"], str) and rec["kind"]):
        errors.append(f"kind must be a non-empty string, got {rec['kind']!r}")
    if "payload" in rec:
        payload = rec["payload"]
        if not isinstance(payload, dict):
            errors.append(f"payload must be an object, got {type(payload).__name__}")
        else:
            for key in payload:
                low = key.lower() if isinstance(key, str) else ""
                if any(bad in low for bad in _FORBIDDEN_KEYS):
                    errors.append(f"payload key {key!r} forbidden (no media/secrets in receipts)")
            errors.extend(_validate_judge_fields(payload))
    if "hash" in rec and not (isinstance(rec["hash"], str) and HEX64.match(rec["hash"])):
        errors.append(f"hash must be 64 lowercase hex chars, got {rec['hash']!r}")
    return errors


def validate_chain(path: str | Path) -> tuple[bool, list[str]]:
    """Validate a receipt JSONL file, with line numbers.

    Enforces the same invariants as :func:`savvy.receipts.verify`: seq
    continuity from 0, prev linkage from ``GENESIS``, and the canonical hash of
    each record body. All problems are collected instead of stopping at the
    first one.
    """
    errors: list[str] = []
    prev = "GENESIS"
    expected = 0
    for lineno, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"line {lineno}: invalid JSON: {exc}")
            expected += 1
            continue
        errors.extend(f"line {lineno}: {err}" for err in validate_receipt(rec))
        if isinstance(rec, dict):
            if _is_int(rec.get("seq")) and rec["seq"] != expected:
                errors.append(f"line {lineno}: seq gap: expected {expected}, got {rec['seq']!r}")
            if isinstance(rec.get("prev"), str) and rec["prev"] != prev:
                errors.append(
                    f"line {lineno}: prev mismatch at seq {expected}: expected {prev!r}, got {rec['prev']!r}"
                )
            body = {k: rec[k] for k in ("seq", "prev", "kind", "payload") if k in rec}
            if len(body) == 4 and isinstance(rec.get("hash"), str) and _hash(body) != rec["hash"]:
                errors.append(f"line {lineno}: hash mismatch at seq {expected}")
            if isinstance(rec.get("hash"), str):
                prev = rec["hash"]
        expected += 1
    return (not errors), errors
