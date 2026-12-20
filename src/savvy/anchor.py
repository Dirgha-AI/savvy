"""Receipt chain-head anchor hook interface (no network calls in core).

A signed receipt chain is tamper-evident from the first record onward, but a
truncated tail looks like a shorter valid chain. An anchor binds a chain head
(sequence, hash, record count) to an external witness: a sidecar file, a
callback supplied by the embedding product, or an external plug (a
transparency log or timestamping service) implemented outside core. Core
never opens a socket; ``NullAnchor`` is the explicit no-op.

Records are frozen dataclasses. ``verify_anchor(proof, head_hash)`` checks
that a proof is structurally valid and binds the expected head hash.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .clock import Clock, SystemClock
from .jcs import canonical_jcs

HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEAD_HASH = re.compile(r"^(GENESIS|[0-9a-f]{64})$")


class AnchorError(RuntimeError):
    """An anchor hook failed or returned a proof that does not bind the head."""


@dataclass(frozen=True)
class AnchorHead:
    """The current head of a receipt chain.

    For a non-empty chain ``seq`` is the last record's sequence number and
    ``record_count == seq + 1``. An empty chain has ``seq == -1``,
    ``head_hash == "GENESIS"`` and ``record_count == 0``.
    """

    seq: int
    head_hash: str
    record_count: int


@dataclass(frozen=True)
class AnchorProof:
    """One anchor submission's result, binding a chain head."""

    kind: str
    seq: int
    head_hash: str
    anchored_at_ms: int
    proof: dict


class AnchorHook(Protocol):
    def anchor(self, head: AnchorHead) -> AnchorProof: ...


def verify_anchor(proof: AnchorProof, head_hash: str) -> bool:
    """True when ``proof`` is well-formed and binds ``head_hash``."""
    if not isinstance(proof, AnchorProof):
        return False
    if not isinstance(proof.kind, str) or not proof.kind:
        return False
    if isinstance(proof.seq, bool) or not isinstance(proof.seq, int):
        return False
    if proof.seq < -1:
        return False
    if not isinstance(head_hash, str) or not HEAD_HASH.match(head_hash):
        return False
    if proof.head_hash != head_hash:
        return False
    if head_hash == "GENESIS":
        if proof.seq != -1:
            return False
    elif proof.seq < 0:
        return False
    if isinstance(proof.anchored_at_ms, bool) or not isinstance(proof.anchored_at_ms, int):
        return False
    if proof.anchored_at_ms < 0:
        return False
    if not isinstance(proof.proof, dict):
        return False
    try:
        canonical_jcs(proof.proof)
    except (TypeError, ValueError):
        return False
    return True


def _make_proof(kind: str, head: AnchorHead, clock: Clock, proof: dict) -> AnchorProof:
    return AnchorProof(
        kind=kind,
        seq=head.seq,
        head_hash=head.head_hash,
        anchored_at_ms=int(clock.now_ms()),
        proof=dict(proof),
    )


class NullAnchor:
    """Explicit no-op anchor: returns a proof with ``kind="none"``."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self.clock = clock if clock is not None else SystemClock()

    def anchor(self, head: AnchorHead) -> AnchorProof:
        return _make_proof("none", head, self.clock, {"noop": True})


class FileAnchor:
    """Append anchor proofs as canonical JSONL to a sidecar file."""

    def __init__(self, path: str | Path, *, clock: Clock | None = None,
                 kind: str = "file") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock if clock is not None else SystemClock()
        self.kind = kind

    def anchor(self, head: AnchorHead) -> AnchorProof:
        proof = _make_proof(self.kind, head, self.clock, {
            "record_count": head.record_count,
            "sidecar": self.path.name,
        })
        line = canonical_jcs({
            "kind": proof.kind,
            "seq": proof.seq,
            "head_hash": proof.head_hash,
            "anchored_at_ms": proof.anchored_at_ms,
            "proof": proof.proof,
        }).decode("utf-8")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return proof


class CallbackAnchor:
    """Wrap a host callback returning a JSON-serializable proof dict.

    The callback receives the :class:`AnchorHead`; returning an existing
    :class:`AnchorProof` passes it through unchanged, otherwise a dict (or
    ``None`` for an empty proof) is wrapped with ``kind`` and the injected
    clock timestamp.
    """

    def __init__(self, callback: Callable[[AnchorHead], dict | AnchorProof | None], *,
                 clock: Clock | None = None, kind: str = "callback") -> None:
        if not callable(callback):
            raise TypeError("callback must be callable")
        self.callback = callback
        self.clock = clock if clock is not None else SystemClock()
        self.kind = kind

    def anchor(self, head: AnchorHead) -> AnchorProof:
        result = self.callback(head)
        if isinstance(result, AnchorProof):
            return result
        if result is None:
            result = {}
        if not isinstance(result, dict):
            raise AnchorError("callback anchor must return a dict, AnchorProof or None")
        return _make_proof(self.kind, head, self.clock, result)
