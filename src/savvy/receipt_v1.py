"""Signed receipt v1: RFC 8785 canonical bytes + per-record Ed25519 signature.

Record shape (one canonical JSON object per line)::

    {"v":1,"seq":0,"prev":"GENESIS","kind":"action","payload":{"status":"executed"},
     "hash":"<64hex>","sig":{"alg":"Ed25519","key_id":"ed25519:<64hex>",
                             "value":"<128hex>"}}

* ``hash = sha256(JCS({v, seq, prev, kind, payload}))``
* signing preimage ``b"savvy-receipt-v1\\x00" + JCS({v, seq, prev, kind,
  payload, hash})`` -- domain-separated and covers the hash field
* ``key_id = "ed25519:" + sha256(raw_public_key).hexdigest()``

Receipt v1 lives in its own file and chain; the v0 ``ReceiptLog``/``verify``
contract is untouched. ``verify_v1`` is offline and fail-closed: it rejects
legacy pipe hashes, v0 records, duplicate JSON keys, trailing data,
non-canonical lines, forbidden payload keys, depth/size cap violations,
sequence/prev breaks, hash mismatches, key-id mismatches and bad signatures.

Signing uses the optional ``cryptography`` extra lazily when available and
falls back to the stdlib ``ed25519`` reference signer (not constant-time).
Verification is always the pure-Python reference implementation.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import ed25519
from .anchor import AnchorError, AnchorHead, AnchorProof, AnchorHook, verify_anchor
from .clock import Clock, SystemClock
from .jcs import canonical_jcs
from .receipts import _FORBIDDEN_KEYS

VERSION = 1
DOMAIN = b"savvy-receipt-v1\x00"
FIELDS = ("v", "seq", "prev", "kind", "payload", "hash", "sig")
SIG_FIELDS = ("alg", "key_id", "value")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX128 = re.compile(r"^[0-9a-f]{128}$")
PREV = re.compile(r"^(GENESIS|[0-9a-f]{64})$")
KEY_ID = re.compile(r"^ed25519:[0-9a-f]{64}$")

MAX_PAYLOAD_DEPTH = 8
MAX_PAYLOAD_NODES = 10_000
MAX_PAYLOAD_BYTES = 1_048_576
MAX_RECORD_BYTES = 2_097_152


class DuplicateKeyError(ValueError):
    """A JSON object repeated a member name."""


class ReceiptSigner(Protocol):
    public_key: bytes
    key_id: str

    def sign(self, message: bytes) -> bytes: ...


def key_id_for(public_key: bytes) -> str:
    """``ed25519:<sha256(raw public key)>``."""
    if not isinstance(public_key, (bytes, bytearray)) or len(public_key) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return "ed25519:" + hashlib.sha256(bytes(public_key)).hexdigest()


class Ed25519Signer:
    """Receipt signer over a 32-byte Ed25519 seed.

    Uses ``cryptography`` for signing when the optional ``receipts-ed25519``
    extra is installed, otherwise the stdlib reference signer.
    """

    def __init__(self, seed: bytes) -> None:
        if not isinstance(seed, (bytes, bytearray)):
            raise TypeError("seed must be bytes")
        self._seed = bytes(seed)
        if len(self._seed) != 32:
            raise ValueError("Ed25519 seed must be exactly 32 bytes")
        self.public_key = ed25519.public_key(self._seed)
        self.key_id = key_id_for(self.public_key)
        self._crypto = None
        try:  # optional acceleration; core remains stdlib-only
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey,
            )
            self._crypto = Ed25519PrivateKey.from_private_bytes(self._seed)
        except Exception:
            self._crypto = None

    def sign(self, message: bytes) -> bytes:
        if not isinstance(message, (bytes, bytearray)):
            raise TypeError("message must be bytes")
        if self._crypto is not None:
            return self._crypto.sign(bytes(message))
        return ed25519.sign(self._seed, bytes(message))


@dataclass(frozen=True)
class Ed25519Verifier:
    """Public-key verifier with the matching key id."""

    public_key: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.public_key, (bytes, bytearray)) or len(self.public_key) != 32:
            raise ValueError("Ed25519 public key must be 32 bytes")
        object.__setattr__(self, "public_key", bytes(self.public_key))

    @property
    def key_id(self) -> str:
        return key_id_for(self.public_key)

    def verify(self, message: bytes, signature: bytes) -> bool:
        return ed25519.verify(self.public_key, message, signature)


def _resolve_public_key(verifier_or_pub: bytes | bytearray | str | object) -> bytes:
    if isinstance(verifier_or_pub, (bytes, bytearray)):
        pub = bytes(verifier_or_pub)
        if len(pub) != 32:
            raise ValueError("Ed25519 public key must be 32 bytes")
        return pub
    if isinstance(verifier_or_pub, str):
        try:
            pub = bytes.fromhex(verifier_or_pub)
        except ValueError as exc:
            raise ValueError("public key hex is malformed") from exc
        if len(pub) != 32:
            raise ValueError("Ed25519 public key must be 32 bytes")
        return pub
    pub = getattr(verifier_or_pub, "public_key", None)
    if isinstance(pub, (bytes, bytearray)):
        pub = bytes(pub)
        if len(pub) != 32:
            raise ValueError("Ed25519 public key must be 32 bytes")
        return pub
    raise TypeError("verifier_or_pub must be a 32-byte key, 64-hex string or object with public_key")


def _check_payload_v1(payload: object) -> None:
    if not isinstance(payload, dict):
        raise ValueError("receipt payload must be a JSON object")
    nodes = 0

    def walk(node: object, path: str, depth: int) -> None:
        nonlocal nodes
        if depth > MAX_PAYLOAD_DEPTH:
            raise ValueError(f"receipt payload nesting exceeds {MAX_PAYLOAD_DEPTH}")
        nodes += 1
        if nodes > MAX_PAYLOAD_NODES:
            raise ValueError(f"receipt payload exceeds {MAX_PAYLOAD_NODES} nodes")
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str):
                    raise ValueError("receipt payload keys must be strings")
                child = f"{path}.{key}" if path else key
                low = key.lower()
                if any(bad in low for bad in _FORBIDDEN_KEYS):
                    raise ValueError(
                        f"receipt payload key {child!r} forbidden (no media/secrets in receipts)"
                    )
                walk(value, child, depth + 1)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]", depth + 1)

    walk(payload, "", 0)
    try:
        size = len(canonical_jcs(payload))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"receipt payload is not canonical JSON: {exc}") from exc
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError(f"receipt payload exceeds {MAX_PAYLOAD_BYTES} bytes")


def _body(rec: dict) -> dict:
    return {key: rec[key] for key in ("v", "seq", "prev", "kind", "payload")}


def record_hash(rec: dict) -> str:
    """SHA-256 of JCS({v, seq, prev, kind, payload})."""
    return hashlib.sha256(canonical_jcs(_body(rec))).hexdigest()


def signing_preimage(rec: dict) -> bytes:
    """Domain-separated signing preimage covering hash and body."""
    covered = {key: rec[key] for key in ("v", "seq", "prev", "kind", "payload", "hash")}
    return DOMAIN + canonical_jcs(covered)


def make_record(seq: int, prev: str, kind: str, payload: dict,
                signer: ReceiptSigner) -> dict:
    """Build and sign one receipt v1 record (does not write it)."""
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError("seq must be an integer >= 0")
    if not isinstance(prev, str) or not PREV.match(prev):
        raise ValueError("prev must be 'GENESIS' or 64 lowercase hex chars")
    if not isinstance(kind, str) or not kind:
        raise ValueError("kind must be a non-empty string")
    _check_payload_v1(payload)
    signer_key_id = getattr(signer, "key_id", None)
    signer_pub = getattr(signer, "public_key", None)
    if not isinstance(signer_pub, (bytes, bytearray)) or len(signer_pub) != 32:
        raise ValueError("signer must expose a 32-byte public_key")
    if signer_key_id != key_id_for(bytes(signer_pub)):
        raise ValueError("signer key_id does not match public_key")
    body = {"v": VERSION, "seq": seq, "prev": prev, "kind": kind, "payload": payload}
    digest = hashlib.sha256(canonical_jcs(body)).hexdigest()
    unsigned = dict(body, hash=digest)
    signature = signer.sign(signing_preimage(unsigned))
    if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
        raise ValueError("signer must return a 64-byte Ed25519 signature")
    return {
        "v": VERSION,
        "seq": seq,
        "prev": prev,
        "kind": kind,
        "payload": payload,
        "hash": digest,
        "sig": {
            "alg": "Ed25519",
            "key_id": signer_key_id,
            "value": bytes(signature).hex(),
        },
    }


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_v1_record(rec: object) -> list[str]:
    """Structural + hash validation of one v1 record (no key check)."""
    if not isinstance(rec, dict):
        return ["record is not a JSON object"]
    errors: list[str] = []
    for key in FIELDS:
        if key not in rec:
            errors.append(f"missing required key {key!r}")
    for key in rec:
        if key not in FIELDS:
            errors.append(f"unexpected key {key!r}")
    if "v" in rec and (not _is_int(rec["v"]) or rec["v"] != VERSION):
        errors.append(f"v must be 1, got {rec['v']!r}")
    if "seq" in rec and not (_is_int(rec["seq"]) and rec["seq"] >= 0):
        errors.append(f"seq must be an integer >= 0, got {rec['seq']!r}")
    if "prev" in rec and not (isinstance(rec["prev"], str) and PREV.match(rec["prev"])):
        errors.append(f"prev must be 'GENESIS' or 64 lowercase hex chars, got {rec['prev']!r}")
    if "kind" in rec and not (isinstance(rec["kind"], str) and rec["kind"]):
        errors.append(f"kind must be a non-empty string, got {rec['kind']!r}")
    if "payload" in rec:
        try:
            _check_payload_v1(rec["payload"])
        except ValueError as exc:
            errors.append(str(exc))
    if "hash" in rec and not (isinstance(rec["hash"], str) and HEX64.match(rec["hash"])):
        errors.append(f"hash must be 64 lowercase hex chars, got {rec['hash']!r}")
    if "sig" in rec:
        sig = rec["sig"]
        if not isinstance(sig, dict):
            errors.append("sig must be an object")
        else:
            for key in SIG_FIELDS:
                if key not in sig:
                    errors.append(f"sig missing required key {key!r}")
            for key in sig:
                if key not in SIG_FIELDS:
                    errors.append(f"sig unexpected key {key!r}")
            if "alg" in sig and sig["alg"] != "Ed25519":
                errors.append(f"sig.alg must be 'Ed25519', got {sig['alg']!r}")
            if "key_id" in sig and not (
                isinstance(sig["key_id"], str) and KEY_ID.match(sig["key_id"])
            ):
                errors.append(f"sig.key_id malformed: {sig['key_id']!r}")
            if "value" in sig and not (
                isinstance(sig["value"], str) and HEX128.match(sig["value"])
            ):
                errors.append("sig.value must be 128 lowercase hex chars")
    # Hash check only when the body fields have usable types.
    if all(key in rec for key in ("v", "seq", "prev", "kind", "payload")):
        try:
            expected = record_hash(rec)
        except (TypeError, ValueError) as exc:
            errors.append(f"record body is not canonical JSON: {exc}")
        else:
            if isinstance(rec.get("hash"), str) and rec["hash"] != expected:
                errors.append("hash mismatch")
    return errors


def _no_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateKeyError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _parse_line(line: str) -> object:
    return json.loads(line, object_pairs_hook=_no_duplicate_pairs)


def verify_v1(path: str | Path, verifier_or_pub: object) -> tuple[bool, list[str]]:
    """Verify a receipt v1 JSONL chain offline; collect every problem."""
    try:
        pub = _resolve_public_key(verifier_or_pub)
    except (TypeError, ValueError) as exc:
        return False, [f"invalid verifier: {exc}"]
    expected_key_id = key_id_for(pub)
    errors: list[str] = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return False, [f"cannot read receipt log: {exc}"]
    prev = "GENESIS"
    expected_seq = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if len(line.encode("utf-8")) > MAX_RECORD_BYTES:
            errors.append(f"line {lineno}: record exceeds {MAX_RECORD_BYTES} bytes")
            expected_seq += 1
            continue
        try:
            rec = _parse_line(line)
        except (json.JSONDecodeError, DuplicateKeyError) as exc:
            errors.append(f"line {lineno}: invalid JSON: {exc}")
            expected_seq += 1
            continue
        for err in validate_v1_record(rec):
            errors.append(f"line {lineno}: {err}")
        if not isinstance(rec, dict):
            expected_seq += 1
            continue
        try:
            canonical_line = canonical_jcs(rec).decode("utf-8")
        except (TypeError, ValueError) as exc:
            errors.append(f"line {lineno}: record is not canonical JSON: {exc}")
        else:
            if canonical_line != line:
                errors.append(f"line {lineno}: non-canonical JSON line")
        if _is_int(rec.get("seq")) and rec["seq"] != expected_seq:
            errors.append(
                f"line {lineno}: seq gap: expected {expected_seq}, got {rec['seq']!r}"
            )
        if isinstance(rec.get("prev"), str) and rec["prev"] != prev:
            errors.append(
                f"line {lineno}: prev mismatch at seq {expected_seq}: "
                f"expected {prev!r}, got {rec['prev']!r}"
            )
        sig = rec.get("sig")
        if isinstance(sig, dict):
            if sig.get("key_id") != expected_key_id:
                errors.append(f"line {lineno}: key_id mismatch")
            if (
                sig.get("alg") == "Ed25519"
                and isinstance(sig.get("value"), str)
                and HEX128.match(sig["value"])
                and all(key in rec for key in ("v", "seq", "prev", "kind", "payload", "hash"))
                and isinstance(rec.get("hash"), str)
            ):
                try:
                    preimage = signing_preimage(rec)
                except (TypeError, ValueError) as exc:
                    errors.append(f"line {lineno}: signing preimage invalid: {exc}")
                else:
                    signature = bytes.fromhex(sig["value"])
                    if not ed25519.verify(pub, preimage, signature):
                        errors.append(f"line {lineno}: signature invalid")
        if isinstance(rec.get("hash"), str) and HEX64.match(rec["hash"]):
            prev = rec["hash"]
        expected_seq += 1
    return (not errors), errors


class ReceiptLogV1:
    """Append-only signed receipt v1 chain.

    Resumes an existing file only after ``verify_v1`` accepts it with the
    signer's public key. Every record is signed and written as one canonical
    JSON line. ``anchor_every=N`` calls the anchor hook after every Nth
    committed record; a hook failure raises :class:`AnchorError` after the
    record has been committed.
    """

    def __init__(self, path: str | Path, signer: ReceiptSigner, *,
                 anchor: AnchorHook | None = None, clock: Clock | None = None,
                 anchor_every: int = 0) -> None:
        if not callable(getattr(signer, "sign", None)):
            raise TypeError("signer must implement sign(message) -> bytes")
        pub = getattr(signer, "public_key", None)
        if not isinstance(pub, (bytes, bytearray)) or len(pub) != 32:
            raise ValueError("signer must expose a 32-byte public_key")
        if getattr(signer, "key_id", None) != key_id_for(bytes(pub)):
            raise ValueError("signer key_id does not match public_key")
        if isinstance(anchor_every, bool) or not isinstance(anchor_every, int) or anchor_every < 0:
            raise ValueError("anchor_every must be an integer >= 0")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.signer = signer
        self.anchor_hook = anchor
        self.clock = clock if clock is not None else SystemClock()
        self.anchor_every = anchor_every
        self.last_anchor: AnchorProof | None = None
        self._seq = 0
        self._prev = "GENESIS"
        self._records = 0
        if self.path.exists():
            ok, errors = verify_v1(self.path, bytes(pub))
            if not ok:
                raise ValueError(
                    "existing receipt v1 chain failed verification: " + "; ".join(errors)
                )
            lines = [line for line in self.path.read_text(encoding="utf-8").splitlines()
                     if line.strip()]
            if lines:
                last = _parse_line(lines[-1])
                self._seq = int(last["seq"]) + 1
                self._prev = last["hash"]
                self._records = len(lines)

    def head(self) -> AnchorHead:
        return AnchorHead(seq=self._seq - 1, head_hash=self._prev,
                          record_count=self._records)

    def append(self, kind: str, payload: dict) -> dict:
        rec = make_record(self._seq, self._prev, kind, payload, self.signer)
        line = canonical_jcs(rec).decode("utf-8") + "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        self._seq += 1
        self._prev = rec["hash"]
        self._records += 1
        if self.anchor_every and self._records % self.anchor_every == 0:
            self.anchor()
        return rec

    def anchor(self) -> AnchorProof:
        if self.anchor_hook is None:
            raise AnchorError("no anchor hook configured")
        head = self.head()
        try:
            proof = self.anchor_hook.anchor(head)
        except AnchorError:
            raise
        except Exception as exc:  # fail closed: wrap hook errors
            raise AnchorError(f"anchor hook failed: {exc}") from exc
        if not isinstance(proof, AnchorProof):
            raise AnchorError("anchor hook must return an AnchorProof")
        if not verify_anchor(proof, head.head_hash):
            raise AnchorError("anchor proof does not bind the current chain head")
        if proof.seq != head.seq:
            raise AnchorError("anchor proof seq does not match the current chain head")
        self.last_anchor = proof
        return proof
