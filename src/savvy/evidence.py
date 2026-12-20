"""Evidence-gated completion: a task is complete only with cited evidence.

Each task declares typed :class:`Requirement` entries. An observation or a
passing post-action check records :class:`Evidence` with a deterministic id
and content hash. Completion fails closed: every requirement must cite at
least one eligible (passing) evidence record and no requirement may be
marked unresolved. Anything else returns ``status="unverified"`` with the
missing requirement ids listed -- never a silent success.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Sequence

from .post_action import Expectation, PostCheck, Snapshot, verify_expectations
from .receipts import ReceiptLog


@dataclass(frozen=True)
class Requirement:
    """One typed completion requirement."""

    id: str
    description: str = ""
    expectation: Expectation | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("requirement id must be a non-empty string")


@dataclass(frozen=True)
class Evidence:
    """One recorded piece of evidence: kind, sequence, content hash, eligibility."""

    id: str
    kind: str  # observation | post_check
    seq: int
    sha256: str
    eligible: bool
    detail: dict[str, Any] = field(default_factory=dict)


class CompletionGate:
    """Track requirements, evidence, citations and unresolved outcomes."""

    def __init__(self, requirements: Sequence[Requirement], *,
                 receipts: ReceiptLog | None = None) -> None:
        if not requirements:
            raise ValueError("at least one requirement is required")
        self.requirements: dict[str, Requirement] = {}
        for requirement in requirements:
            if not isinstance(requirement, Requirement):
                raise TypeError("requirements must be Requirement instances")
            if requirement.id in self.requirements:
                raise ValueError(f"duplicate requirement {requirement.id!r}")
            self.requirements[requirement.id] = requirement
        self.receipts = receipts
        self._evidence: dict[str, Evidence] = {}
        self._citations: dict[str, list[str]] = {rid: [] for rid in self.requirements}
        self._unresolved: dict[str, str] = {}

    # -- evidence ----------------------------------------------------------
    def _next_id(self, prefix: str) -> str:
        return f"{prefix}-{len(self._evidence) + 1}"

    def record_observation(self, snapshot: Snapshot) -> Evidence:
        if not isinstance(snapshot, Snapshot):
            raise TypeError("snapshot must be a Snapshot")
        evidence = Evidence(
            id=self._next_id("obs"),
            kind="observation",
            seq=snapshot.seq,
            sha256=snapshot.digest(),
            eligible=True,
            detail={"screen_sha256": snapshot.screen_sha256,
                    "fields": sorted(snapshot.fields.keys()),
                    "elements": sorted(snapshot.elements.keys())},
        )
        self._evidence[evidence.id] = evidence
        return evidence

    def record_post_check(self, before: Snapshot, after: Snapshot,
                          requirement_id: str) -> tuple[Evidence, PostCheck]:
        requirement = self._requirement(requirement_id)
        if requirement.expectation is None:
            raise ValueError(f"requirement {requirement_id!r} has no expectation")
        checks = verify_expectations(before, after, [requirement.expectation])
        check = checks[0]
        evidence = Evidence(
            id=self._next_id("chk"),
            kind="post_check",
            seq=after.seq,
            sha256=hashlib.sha256(
                json.dumps({"before": check.before_sha256,
                            "after": check.after_sha256,
                            "ok": check.ok}, sort_keys=True).encode("utf-8")
            ).hexdigest(),
            eligible=check.ok,
            detail={"requirement_id": requirement_id, "ok": check.ok,
                    "reason_code": "passed" if check.ok else "failed"},
        )
        self._evidence[evidence.id] = evidence
        return evidence, check

    def evidence(self, evidence_id: str) -> Evidence:
        try:
            return self._evidence[evidence_id]
        except KeyError:
            raise KeyError(f"no evidence {evidence_id!r}") from None

    # -- citations and resolution -----------------------------------------
    def _requirement(self, requirement_id: str) -> Requirement:
        try:
            return self.requirements[requirement_id]
        except KeyError:
            raise KeyError(f"no requirement {requirement_id!r}") from None

    def cite(self, requirement_id: str, evidence_id: str) -> None:
        self._requirement(requirement_id)
        evidence = self.evidence(evidence_id)
        if not evidence.eligible:
            raise ValueError(f"evidence {evidence_id!r} is not eligible (failed check)")
        cited = self._citations[requirement_id]
        if evidence_id not in cited:
            cited.append(evidence_id)

    def mark_unresolved(self, requirement_id: str, reason_code: str = "uncertain") -> None:
        self._requirement(requirement_id)
        self._unresolved[requirement_id] = str(reason_code or "uncertain")

    def clear_unresolved(self, requirement_id: str) -> None:
        self._requirement(requirement_id)
        self._unresolved.pop(requirement_id, None)

    # -- completion --------------------------------------------------------
    def complete(self) -> dict[str, Any]:
        """Complete only when every requirement cites eligible evidence."""
        missing: list[str] = []
        cited_counts: dict[str, int] = {}
        for requirement_id in self.requirements:
            cited = self._citations[requirement_id]
            cited_counts[requirement_id] = len(cited)
            if not cited:
                missing.append(requirement_id)
        missing.sort()
        unresolved = dict(self._unresolved)
        ok = not missing and not unresolved
        status = "complete" if ok else "unverified"
        report = {
            "status": status,
            "requirements": sorted(self.requirements),
            "cited": cited_counts,
            "missing": missing,
            "unresolved": unresolved,
            "evidence_count": len(self._evidence),
            "evidence_ids": sorted(self._evidence),
        }
        if self.receipts is not None:
            report["receipt_hash"] = self.receipts.append("completion", {
                "status": status,
                "requirements": len(self.requirements),
                "missing": len(missing),
                "unresolved": len(unresolved),
                "evidence": len(self._evidence),
            })["hash"]
        return report
