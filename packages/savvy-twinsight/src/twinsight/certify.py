"""Deployment certification.

Binds one exact provider/model configuration to one passing gate report
and (when a signing key is supplied) signs the binding. The certificate
is the artefact a release points to: it attests only that this config
produced this gate verdict on this dataset digest — never clinical
efficacy, and never anything beyond the measured subset.

Canonicalization is shared with downstream verifiers: sorted keys, no
whitespace, UTF-8. The signing payload is the canonical JSON of the
certificate without the `signatures` field.

The product identifier is `savvy-twinsight` (the folded package inside
Savvy). It is parameterizable so a caller can bind a different product
without editing this module.
"""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

SCHEMA_VERSION = 1
PRODUCT = "savvy-twinsight"


def canonical_dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def config_hash(config: dict) -> str:
    return hashlib.sha256(canonical_dumps(config).encode("utf-8")).hexdigest()


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_certificate(
    verdict: dict,
    config: dict,
    *,
    key_id: str = "default",
    signer: Callable[[bytes], str] | None = None,
    issued_at: str | None = None,
    expires_days: int | None = 365,
    product: str | None = None,
) -> dict:
    """Build a certificate object from a gate verdict and a config dict.

    Refuses non-passing verdicts. `signer`, when given, maps the canonical
    signing payload to a base64 signature string (see :func:`load_signer`).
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

    issued = issued_at or _format_ts(datetime.now(timezone.utc))
    expires_at = None
    if expires_days is not None:
        issued_dt = datetime.strptime(issued, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        expires_at = _format_ts(issued_dt + timedelta(days=expires_days))

    unsigned = {
        "version": SCHEMA_VERSION,
        "product": product or PRODUCT,
        "gate": {
            "schema": verdict.get("schema"),
            "status": verdict["status"],
            "run": verdict.get("run"),
            "dataset": dataset,
            "counts": counts,
            "tolerance": verdict.get("tolerance"),
        },
        "configHash": config_hash(config),
        "issuedAt": issued,
        "expiresAt": expires_at,
    }
    signatures = []
    if signer is not None:
        payload = canonical_dumps(unsigned).encode("utf-8")
        signatures = [{"alg": "Ed25519", "keyId": key_id, "value": signer(payload)}]
    return {**unsigned, "signatures": signatures}


def load_signer(key_path: Path) -> Callable[[bytes], str]:
    """Load an Ed25519 PKCS8 PEM private key and return a signing callable."""
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:  # pragma: no cover - exercised only without the dep
        raise RuntimeError(
            "signing requires the 'cryptography' package (pip install 'savvy-twinsight[sign]')"
        ) from exc
    key = load_pem_private_key(Path(key_path).read_bytes(), password=None)

    def _sign(payload: bytes) -> str:
        return base64.b64encode(key.sign(payload)).decode("ascii")

    return _sign
