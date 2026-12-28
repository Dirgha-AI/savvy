"""Signed evaluation outcomes for Lokahi's ``EVALUATION_VERDICT`` adapter.

This module emits the bounded-evidence envelope that Lokahi's witness layer
consumes (the adapter itself lives in Lokahi, not here). The envelope is
canonical JSON (sorted keys, no whitespace, UTF-8) with **no floats**: counts
and pair counts are integers, the gate tolerance is integer parts-per-million
(``tolerance_ppm``), and timestamps are integer Unix seconds. Signatures are
lowercase hex Ed25519 over the canonical unsigned object (the ``signatures``
member removed), with the raw public key and its SHA-256 ``keyId`` in the
signature entry so a verifier needs no key registry lookup.

An evaluation verdict is bounded evidence only: it attests that one provider
and model configuration produced one passing gate verdict on one dataset
digest. It is never an ALLOW decision and never clinical or general-VLM
efficacy.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .certify import PRODUCT, canonical_dumps, config_hash

KIND = "EVALUATION_VERDICT"
SCHEMA_VERSION = 1


def _unix_seconds(value: int | str | None) -> int:
    if value is None:
        return int(datetime.now(timezone.utc).timestamp())
    if isinstance(value, bool):
        raise ValueError("issued_at must be an integer Unix timestamp or ISO-8601 string")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    parsed = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _assert_no_floats(obj, path: str = "$") -> None:
    if isinstance(obj, float):
        raise ValueError(f"float at {path}: the evaluation verdict carries integers only")
    if isinstance(obj, dict):
        for key, value in obj.items():
            _assert_no_floats(value, f"{path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for index, value in enumerate(obj):
            _assert_no_floats(value, f"{path}[{index}]")


def tolerance_ppm(verdict: dict) -> int:
    """Gate tolerance as integer parts-per-million (0.03 -> 30000)."""
    raw = verdict.get("tolerance", 0.03)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"gate tolerance must be numeric, got {raw!r}")
    return int(round(float(raw) * 1_000_000))


def build_evaluation_verdict(
    verdict: dict,
    config: dict,
    *,
    key_id: str | None = None,
    signer: Callable[[bytes], str] | None = None,
    pubkey: str | None = None,
    issued_at: int | str | None = None,
    expires_days: int | None = 365,
    product: str | None = None,
) -> dict:
    """Build the integer-only ``EVALUATION_VERDICT`` envelope from a gate verdict.

    Refuses non-passing verdicts, missing dataset digests and any float value.
    ``signer`` maps the canonical payload to a lowercase-hex Ed25519 signature;
    ``pubkey`` is the raw 32-byte public key as hex.
    """
    if verdict.get("status") != "pass":
        raise ValueError(f"gate status is not pass: {verdict.get('status')!r}")
    counts = verdict.get("counts") or {}
    if not counts.get("checks"):
        raise ValueError("gate counts.checks must be > 0")
    if counts.get("failing", 1) != 0:
        raise ValueError(f"gate has failing checks: {counts.get('failing')}")
    dataset = verdict.get("dataset") or {}
    if not dataset.get("digest"):
        raise ValueError("gate dataset.digest is missing")

    issued = _unix_seconds(issued_at)
    expires_at = None if expires_days is None else issued + int(expires_days) * 86400
    unsigned = {
        "kind": KIND,
        "version": SCHEMA_VERSION,
        "product": product or PRODUCT,
        "gate": {
            "schema": verdict.get("schema"),
            "status": verdict["status"],
            "run": verdict.get("run"),
            "dataset": {
                "name": dataset.get("name"),
                "n_pairs": int(dataset.get("n_pairs") or 0),
                "digest": dataset["digest"],
            },
            "counts": {
                "checks": int(counts["checks"]),
                "failing": int(counts.get("failing", 0)),
            },
            "tolerance_ppm": tolerance_ppm(verdict),
        },
        "configHash": config_hash(config),
        "issuedAt": issued,
        "expiresAt": expires_at,
    }
    _assert_no_floats(unsigned)

    signatures = []
    if signer is not None:
        payload = canonical_dumps(unsigned).encode("utf-8")
        value = signer(payload)
        if not isinstance(value, str) or len(value) != 128 or any(
            c not in "0123456789abcdef" for c in value
        ):
            raise ValueError("signer must return a lowercase-hex 64-byte Ed25519 signature")
        entry = {"alg": "Ed25519", "keyId": key_id or "default", "value": value}
        if pubkey:
            raw = bytes.fromhex(pubkey)
            if len(raw) != 32:
                raise ValueError("pubkey must be 32 raw bytes as hex")
            entry["pubkey"] = pubkey.lower()
            if key_id is None:
                entry["keyId"] = hashlib.sha256(raw).hexdigest()
        signatures = [entry]
    return {**unsigned, "signatures": signatures}


def load_hex_signer(key_path: Path) -> tuple[Callable[[bytes], str], str, str]:
    """Load an Ed25519 PKCS8 PEM key; return (hex signer, keyId, pubkey hex)."""
    try:
        from cryptography.hazmat.primitives.serialization import (
            Encoding, PublicFormat, load_pem_private_key,
        )
    except ImportError as exc:  # pragma: no cover - exercised only without the dep
        raise RuntimeError(
            "signing requires the 'cryptography' package (pip install 'savvy-twinsight[sign]')"
        ) from exc
    key = load_pem_private_key(Path(key_path).read_bytes(), password=None)
    raw_pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pubkey_hex = raw_pub.hex()
    key_id = hashlib.sha256(raw_pub).hexdigest()

    def _sign(payload: bytes) -> str:
        return key.sign(payload).hex()

    return _sign, key_id, pubkey_hex


def verify_evaluation_verdict(record: dict, pubkey: str | None = None) -> bool:
    """Offline verification of an ``EVALUATION_VERDICT`` envelope.

    Checks the kind, integer-only canonical body, the signature (when present)
    against the embedded or supplied raw Ed25519 public key, and expiry.
    """
    if record.get("kind") != KIND:
        return False
    try:
        _assert_no_floats(record)
    except ValueError:
        return False
    signatures = record.get("signatures") or []
    unsigned = {k: v for k, v in record.items() if k != "signatures"}
    if canonical_dumps(unsigned) != canonical_dumps(json.loads(canonical_dumps(unsigned))):
        return False
    expires = record.get("expiresAt")
    if expires is not None and int(expires) < int(datetime.now(timezone.utc).timestamp()):
        return False
    if not signatures:
        return True
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:  # pragma: no cover - exercised only without the dep
        raise RuntimeError(
            "verification requires the 'cryptography' package (pip install 'savvy-twinsight[sign]')"
        ) from exc
    payload = canonical_dumps(unsigned).encode("utf-8")
    for entry in signatures:
        if entry.get("alg") != "Ed25519":
            return False
        key_hex = pubkey or entry.get("pubkey")
        if not key_hex:
            return False
        try:
            raw = bytes.fromhex(key_hex)
            sig = bytes.fromhex(entry.get("value", ""))
            if len(raw) != 32 or len(sig) != 64:
                return False
            Ed25519PublicKey.from_public_bytes(raw).verify(sig, payload)
        except Exception:
            return False
    return True
