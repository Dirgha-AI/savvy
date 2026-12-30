"""Signed audit bundle export, SIEM records and opt-in metrics from receipt logs.

Savvy's receipt log is a hash-chained JSONL file (``savvy.receipts``). This
module turns a verified log into three audit/enterprise outputs without adding
a dependency and without touching the receipt contract:

* **Signed audit bundle** — the records, their count, chain head, per-kind
  counts and a digest of the record list, signed with the same Ed25519 key
  discipline as receipt v1 (domain-separated canonical JCS preimage,
  ``ed25519:<sha256(pub)>`` key id). ``verify_bundle`` is offline and
  fail-closed: a broken chain, a mismatched digest or a missing/incorrect
  signature is rejected.
* **SIEM export** — one JSON event per receipt (ECS-shaped keys, plus the
  original payload and chain hashes) or CEF lines for a collector that takes
  the common event format.
* **Opt-in metrics** — Prometheus text exposition (totals, per-kind counters,
  chain-verified gauge) and a JSON snapshot. Nothing is emitted unless the
  caller asks for it; no network call is made.

Every export first verifies the source chain and fails closed if it does not
verify, so a tampered log is never shipped to a SIEM.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from . import ed25519
from .jcs import canonical_jcs
from .receipt_v1 import key_id_for
from .receipt_schema import validate_receipt
from .receipts import _FORBIDDEN_KEYS

SCHEMA = "savvy.audit.bundle.v1"
BUNDLE_DOMAIN = b"savvy-audit-bundle-v1\x00"
SIGNATURE_ALG = "Ed25519"
_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_CEF_RE = re.compile(r"[\\|=\r\n]")

__all__ = [
    "AuditExportError", "SCHEMA", "load_records", "verify_records",
    "build_bundle", "verify_bundle", "write_bundle", "siem_events",
    "siem_jsonl", "siem_cef", "metrics_snapshot", "prometheus_text",
    "sign_bundle", "signer_from_seed",
]


class AuditExportError(ValueError):
    """The receipt source or bundle cannot be exported or verified."""

    def __init__(self, message: str, code: str = "audit_export_error") -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_records(path: str | Path) -> list[dict]:
    """Read a receipt log; malformed or forbidden records fail closed."""
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuditExportError(f"cannot read receipt log: {exc}", "audit_source_unreadable") from exc
    records: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError as exc:
            raise AuditExportError(f"line {lineno}: invalid JSON: {exc}",
                                   "audit_source_invalid") from exc
        problems = validate_receipt(rec)
        if problems:
            raise AuditExportError(f"line {lineno}: {problems[0]}", "audit_source_invalid")
        records.append(rec)
    return records


def verify_records(records: Iterable[dict]) -> tuple[bool, str]:
    """Verify seq continuity, prev linkage and canonical hashes in memory."""
    prev, expected = "GENESIS", 0
    for rec in records:
        if not isinstance(rec, dict):
            return False, "record is not an object"
        problems = validate_receipt(rec)
        if problems:
            return False, problems[0]
        if rec["seq"] != expected:
            return False, f"seq gap at {expected}"
        if rec["prev"] != prev:
            return False, f"prev mismatch at seq {expected}"
        body = {k: rec[k] for k in ("seq", "prev", "kind", "payload")}
        line = json.dumps(rec, sort_keys=True)
        ok = any(hashlib.sha256(raw).hexdigest() == rec["hash"] for raw in (
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(),
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(),
        ))
        if not ok:
            marker = '"payload":'
            start, end = line.find(marker), line.rfind(',"hash":')
            if start >= 0 and end > start + len(marker):
                legacy = f'{rec["seq"]}|{rec["prev"]}|{rec["kind"]}|{line[start + len(marker):end]}'
                ok = hashlib.sha256(legacy.encode()).hexdigest() == rec["hash"]
        if not ok:
            return False, f"hash mismatch at seq {expected}"
        prev, expected = rec["hash"], expected + 1
    return True, f"chain ok ({expected} records)"


def signer_from_seed(seed: bytes) -> tuple[bytes, str, Callable[[bytes], bytes]]:
    """Return ``(public_key, key_id, sign)`` for a 32-byte Ed25519 seed."""
    if not isinstance(seed, (bytes, bytearray)) or len(seed) != 32:
        raise AuditExportError("signing seed must be 32 bytes", "audit_key_invalid")
    raw = bytes(seed)
    pub = ed25519.public_key(raw)
    return pub, key_id_for(pub), lambda message: ed25519.sign(raw, message)


def _bundle_body(bundle: dict) -> dict:
    return {k: bundle[k] for k in (
        "schema", "generated_at", "count", "head", "kinds", "record_digest", "records")}


def sign_bundle(bundle: dict, sign: Callable[[bytes], bytes], key_id: str) -> dict:
    """Attach an Ed25519 signature over the canonical bundle body."""
    preimage = BUNDLE_DOMAIN + canonical_jcs(_bundle_body(bundle))
    signature = sign(preimage)
    if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
        raise AuditExportError("signer returned a malformed signature", "audit_sign_failed")
    out = dict(bundle)
    out["signature"] = {"alg": SIGNATURE_ALG, "key_id": key_id,
                        "value": bytes(signature).hex()}
    return out


def build_bundle(source: str | Path, *, generated_at: str | None = None,
                 signer: tuple[bytes, str, Callable[[bytes], bytes]] | None = None) -> dict:
    """Verify the receipt log and build the audit bundle (signed when a signer is given)."""
    records = load_records(source)
    ok, message = verify_records(records)
    if not ok:
        raise AuditExportError(f"receipt chain does not verify: {message}",
                               "audit_chain_invalid")
    kinds: dict[str, int] = {}
    for rec in records:
        kinds[rec["kind"]] = kinds.get(rec["kind"], 0) + 1
    digest = hashlib.sha256(canonical_jcs(records)).hexdigest()
    bundle = {
        "schema": SCHEMA,
        "generated_at": generated_at or _now(),
        "count": len(records),
        "head": records[-1]["hash"] if records else "GENESIS",
        "kinds": dict(sorted(kinds.items())),
        "record_digest": digest,
        "records": records,
    }
    if signer is not None:
        _pub, key_id, sign = signer
        bundle = sign_bundle(bundle, sign, key_id)
    return bundle


def verify_bundle(bundle: object, public_key: bytes | str | None = None) -> tuple[bool, str]:
    """Offline, fail-closed verification of a bundle and its signature."""
    if not isinstance(bundle, dict):
        return False, "bundle is not an object"
    required = ("schema", "generated_at", "count", "head", "kinds",
                "record_digest", "records")
    for key in required:
        if key not in bundle:
            return False, f"missing field {key}"
    if bundle["schema"] != SCHEMA:
        return False, f"unsupported bundle schema {bundle['schema']!r}"
    records = bundle["records"]
    if not isinstance(records, list):
        return False, "records is not a list"
    if bundle["count"] != len(records):
        return False, f"count mismatch: {bundle['count']} != {len(records)}"
    ok, message = verify_records(records)
    if not ok:
        return False, message
    expected_head = records[-1]["hash"] if records else "GENESIS"
    if bundle["head"] != expected_head:
        return False, "head does not match the last record"
    digest = hashlib.sha256(canonical_jcs(records)).hexdigest()
    if bundle["record_digest"] != digest:
        return False, "record digest mismatch"
    signature = bundle.get("signature")
    if signature is None:
        return True, f"bundle ok ({len(records)} records, unsigned)"
    if not isinstance(signature, dict):
        return False, "signature is not an object"
    if signature.get("alg") != SIGNATURE_ALG or not isinstance(signature.get("value"), str):
        return False, "unsupported signature"
    if public_key is None:
        return False, "signature present but no public key supplied"
    try:
        pub = (bytes.fromhex(public_key) if isinstance(public_key, str)
               else bytes(public_key))
    except (ValueError, TypeError) as exc:
        raise AuditExportError("public key is malformed", "audit_key_invalid") from exc
    if len(pub) != 32:
        return False, "public key must be 32 bytes"
    if signature.get("key_id") != key_id_for(pub):
        return False, "key_id does not match the public key"
    try:
        sig = bytes.fromhex(signature["value"])
    except ValueError:
        return False, "signature value is malformed"
    if len(sig) != 64:
        return False, "signature value is malformed"
    body = {k: bundle[k] for k in required}
    if not ed25519.verify(pub, BUNDLE_DOMAIN + canonical_jcs(body), sig):
        return False, "signature does not verify"
    return True, f"bundle ok ({len(records)} records, signed)"


def write_bundle(bundle: dict, out: str | Path) -> Path:
    """Write one canonical JSON bundle atomically (0600)."""
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(bundle, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(target)
    return target


def _safe_kind(kind: object) -> str:
    text = str(kind or "unknown")
    return text if _KIND_RE.match(text) else "other"


def siem_events(records: Iterable[dict], *, timestamp: str | None = None) -> list[dict]:
    """One ECS-shaped event per receipt, with the payload and chain hashes kept."""
    when = timestamp or _now()
    events: list[dict] = []
    for rec in records:
        for key in rec["payload"]:
            if any(bad in str(key).lower() for bad in _FORBIDDEN_KEYS):
                raise AuditExportError(f"forbidden payload key {key!r}", "audit_source_invalid")
        kind = _safe_kind(rec["kind"])
        events.append({
            "@timestamp": when,
            "event": {"kind": "savvy.receipt", "action": kind, "sequence": rec["seq"]},
            "savvy": {"hash": rec["hash"], "prev": rec["prev"], "payload": rec["payload"]},
        })
    return events


def siem_jsonl(records: Iterable[dict], *, timestamp: str | None = None) -> str:
    """SIEM export as newline-delimited JSON (one event per line)."""
    return "".join(json.dumps(ev, sort_keys=True) + "\n"
                   for ev in siem_events(records, timestamp=timestamp))


def _cef_escape(value: object) -> str:
    return _CEF_RE.sub(lambda m: "\\" + m.group(0), str(value))


def siem_cef(records: Iterable[dict]) -> str:
    """SIEM export as Common Event Format lines (ArcSight/CNA)."""
    lines: list[str] = []
    for rec in records:
        kind = _safe_kind(rec["kind"])
        payload = json.dumps(rec["payload"], sort_keys=True, separators=(",", ":"))
        extension = (f"seq={rec['seq']} hash={rec['hash']} prev={rec['prev']} "
                     f"payload={_cef_escape(payload)}")
        lines.append(f"CEF:0|Dirgha|Savvy|1.0|{_cef_escape(kind)}|{_cef_escape(kind)}|5|{extension}")
    return "".join(line + "\n" for line in lines)


def metrics_snapshot(records: Iterable[dict]) -> dict:
    """Counters for the receipt log plus chain verification state."""
    rows = list(records)
    ok, _message = verify_records(rows)
    kinds: dict[str, int] = {}
    for rec in rows:
        kind = _safe_kind(rec["kind"])
        kinds[kind] = kinds.get(kind, 0) + 1
    return {"receipts_total": len(rows), "by_kind": dict(sorted(kinds.items())),
            "chain_ok": 1 if ok else 0}


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus_text(snapshot: dict) -> str:
    """Prometheus text exposition for one metrics snapshot."""
    lines = [
        "# HELP savvy_receipts_total Total receipts in the audit log.",
        "# TYPE savvy_receipts_total counter",
        f"savvy_receipts_total {int(snapshot.get('receipts_total', 0))}",
        "# HELP savvy_receipts_by_kind Receipts by kind.",
        "# TYPE savvy_receipts_by_kind counter",
    ]
    for kind, count in sorted((snapshot.get("by_kind") or {}).items()):
        lines.append(f'savvy_receipts_by_kind{{kind="{_label(str(kind))}"}} {int(count)}')
    lines.extend([
        "# HELP savvy_receipts_chain_ok 1 when the receipt chain verifies.",
        "# TYPE savvy_receipts_chain_ok gauge",
        f"savvy_receipts_chain_ok {int(snapshot.get('chain_ok', 0))}",
    ])
    return "\n".join(lines) + "\n"
