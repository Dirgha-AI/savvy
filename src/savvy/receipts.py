"""Hash-chained session receipts + trajectory -> replay-workflow compiler.

Receipt discipline follows Dirgha Science (science-kit): append-only JSONL,
sequence numbers, prev-hash chaining, canonical-JSON hashing. Savvy receipts
record *decisions and evidence hashes only* — screenshots, audio, transcripts
with secrets, and credentials are rejected at the boundary, not redacted after.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .privacy import known_secret_values

_FORBIDDEN_KEYS = ("screenshot", "audio", "password", "secret", "api_key", "token", "credential")
_MAX_DEPTH = 8
_MAX_NODES = 10_000

#: When True, :func:`verify` also accepts the pre-fix Rust preimage
#: ``"{seq}|{prev}|{kind}|{payload_json}"`` (raw payload text as written).
#: Canonical JSON is always accepted; set this to False to stop accepting
#: legacy pipe-hashed chains. A record matching neither form is rejected.
LEGACY_PIPE = True


def _canonical(obj: dict, ensure_ascii: bool = True) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii).encode()


def _hash(obj: dict) -> str:
    return hashlib.sha256(_canonical(obj)).hexdigest()


def _raw_payload(line: str) -> str | None:
    """Raw payload text of one record line, or ``None`` if it cannot be sliced.

    Only Rust-written lines (payload before the trailing hash field) can be
    sliced this way; Python writes records with sorted keys, hash first.
    """
    marker = '"payload":'
    start = line.find(marker)
    end = line.rfind(',"hash":')
    if start < 0 or end < 0 or end <= start + len(marker):
        return None
    return line[start + len(marker):end]


def _record_hash_ok(rec: dict, body: dict, line: str) -> bool:
    """True when the stored hash matches an accepted preimage for this record."""
    stored = rec["hash"]
    if hashlib.sha256(_canonical(body)).hexdigest() == stored:
        return True
    # Rust canonicalizes with ensure_ascii=False (raw UTF-8), so a record with
    # non-ASCII text hashes differently here unless this variant is accepted.
    if hashlib.sha256(_canonical(body, ensure_ascii=False)).hexdigest() == stored:
        return True
    if LEGACY_PIPE:
        raw = _raw_payload(line)
        if raw is not None:
            legacy = f'{rec["seq"]}|{rec["prev"]}|{rec["kind"]}|{raw}'
            if hashlib.sha256(legacy.encode()).hexdigest() == stored:
                return True
    return False


def _contains_forbidden(obj, path: str = "") -> str | None:
    """Return the dotted/indexed path of the first forbidden key, else ``None``.

    Matching is the same case-insensitive *substring* rule as the top-level
    check, so ``"token_count"`` is rejected because it contains ``"token"``.
    Dicts and lists are walked recursively; the walk stops after
    ``_MAX_DEPTH`` levels or ``_MAX_NODES`` visited nodes, so absurdly deep or
    large payloads are truncated rather than rejected.
    """
    budget = [_MAX_NODES]

    def walk(node, p: str, depth: int) -> str | None:
        if budget[0] <= 0 or depth > _MAX_DEPTH:
            return None
        budget[0] -= 1
        if isinstance(node, dict):
            for key, value in node.items():
                text = key if isinstance(key, str) else str(key)
                child = f"{p}.{text}" if p else text
                if any(bad in text.lower() for bad in _FORBIDDEN_KEYS):
                    return child
                hit = walk(value, child, depth + 1)
                if hit is not None:
                    return hit
        elif isinstance(node, list):
            for index, value in enumerate(node):
                hit = walk(value, f"{p}[{index}]", depth + 1)
                if hit is not None:
                    return hit
        return None

    return walk(obj, path, 0)


def _contains_secret_value(obj, values: tuple[str, ...]) -> bool:
    """True when any string key/value contains a known secret value."""
    if not values:
        return False
    stack = [obj]
    visited = 0
    while stack and visited < _MAX_NODES:
        node = stack.pop()
        visited += 1
        if isinstance(node, str):
            if any(value in node for value in values):
                return True
        elif isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and any(secret in key for secret in values):
                    return True
                stack.append(value)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def _check_payload(payload: dict, secrets: object | None = None) -> None:
    for key in payload:  # fast path: exact top-level message, unchanged semantics
        low = key.lower()
        if any(bad in low for bad in _FORBIDDEN_KEYS):
            raise ValueError(f"receipt payload key {key!r} forbidden (no media/secrets in receipts)")
    hit = _contains_forbidden(payload)
    if hit is not None:
        raise ValueError(f"receipt payload key {hit!r} forbidden (no media/secrets in receipts)")
    values = known_secret_values(secrets)
    if _contains_secret_value(payload, values):
        raise ValueError("receipt payload value forbidden (no media/secrets in receipts)")


class ReceiptLog:
    def __init__(self, path: str | Path, secrets: object | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0
        self._prev = "GENESIS"
        self._secrets = secrets
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._seq = int(rec["seq"]) + 1
                    self._prev = rec["hash"]

    def bind_secrets(self, secrets: object | None) -> None:
        """Attach a vault or secret iterable for value-level payload rejection."""
        self._secrets = secrets

    def append(self, kind: str, payload: dict) -> dict:
        _check_payload(payload, self._secrets)
        rec = {"seq": self._seq, "prev": self._prev, "kind": kind, "payload": payload}
        rec["hash"] = _hash(rec)
        # newline="\n" pins LF on every platform: Windows text mode would
        # otherwise write CRLF and change the receipt file's SHA-256.
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        self._seq += 1
        self._prev = rec["hash"]
        return rec


def verify(path: str | Path) -> tuple[bool, str]:
    prev = "GENESIS"
    expected = 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        body = {k: rec[k] for k in ("seq", "prev", "kind", "payload")}
        if rec["seq"] != expected:
            return False, f"seq gap at {expected}"
        if rec["prev"] != prev:
            return False, f"prev mismatch at seq {expected}"
        if not _record_hash_ok(rec, body, line):
            return False, f"hash mismatch at seq {expected}"
        prev = rec["hash"]
        expected += 1
    return True, f"chain ok ({expected} records)"


TIMING_PHASES = ("observe", "transport", "inference", "dispatch", "app_response", "feedback")


def timing_payload(**phases: float) -> dict:
    """Six-phase timing record, receipt-safe: numbers only, fixed keys."""
    unknown = set(phases) - set(TIMING_PHASES)
    if unknown:
        raise ValueError(f"unknown timing phases: {sorted(unknown)}")
    return {k: round(float(v), 3) for k, v in phases.items()}


def compile_workflow(events: list[dict]) -> dict:
    """Compile a verified trajectory into a deterministic replay workflow.

    Only steps whose execution was observed *and* verified enter the replay;
    everything else is dropped (and counted) instead of being replayed blind.
    Replay execution itself is a backend plug.
    """
    steps, dropped = [], 0
    for ev in events:
        if ev.get("executed") is True and ev.get("verified") is True:
            step = {"kind": ev.get("kind", ""), "text": ev.get("text", ""), "target": ev.get("target", "")}
            # Explicit approval and S4 evidence flags survive compilation only
            # when the recorded event carries them; replay never invents them.
            if ev.get("approved") is True:
                step["approved"] = True
            for flag in ("identity_ok", "readback_ok"):
                if isinstance(ev.get(flag), bool):
                    step[flag] = ev[flag]
            steps.append(step)
        else:
            dropped += 1
    return {"version": 1, "steps": steps, "dropped_unverified": dropped}
