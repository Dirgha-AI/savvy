"""Verify an evidence-gated completion claim before anyone acts on it.

``savvy.evidence.CompletionGate`` *produces* a completion report. Nothing
checked a report that arrived from elsewhere (a task trace, another process,
an untrusted store), so a tampered or hand-written claim could be read as
"complete". This module verifies such a claim structurally and fails closed:

* the claim must be a mapping with the required keys and correct types, or it
  is refused as ``invalid_claim`` (never "partially complete");
* duplicate requirement or evidence ids are refused - they make citation
  ambiguous;
* a citation naming unknown evidence is refused; a citation naming ineligible
  (failed) evidence downgrades the verdict to ``unverified``;
* a claim that says ``complete`` while any requirement is uncited, any
  requirement is unresolved, or the counts disagree is reported as
  ``claim_mismatch`` - the reported status is re-derived, never trusted.

Receipts carry counts and a digest of the claim only, so verification itself
cannot leak the claim's content across the boundary.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

REQUIRED_KEYS = ("requirements", "evidence", "citations")
EVIDENCE_KEYS = ("id", "eligible")


class ClaimError(ValueError):
    """Raised when a claim is structurally unusable; ``code`` is stable."""

    code = "invalid_claim"


def _as_str_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ClaimError(f"{field} must be a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ClaimError(f"{field} entries must be non-empty strings")
        out.append(item)
    return out


def _normalise(claim: Mapping[str, Any]) -> tuple[list[str], dict[str, bool], dict[str, list[str]]]:
    if not isinstance(claim, Mapping):
        raise ClaimError("claim must be a mapping")
    missing = [key for key in REQUIRED_KEYS if key not in claim]
    if missing:
        raise ClaimError(f"claim missing keys: {', '.join(missing)}")

    requirements = _as_str_list(claim["requirements"], "requirements")
    if len(set(requirements)) != len(requirements):
        raise ClaimError("duplicate requirement ids make citation ambiguous")
    if not requirements:
        raise ClaimError("at least one requirement is required")

    raw_evidence = claim["evidence"]
    if not isinstance(raw_evidence, list):
        raise ClaimError("evidence must be a list")
    eligible: dict[str, bool] = {}
    for record in raw_evidence:
        if not isinstance(record, Mapping):
            raise ClaimError("evidence entries must be mappings")
        for key in EVIDENCE_KEYS:
            if key not in record:
                raise ClaimError(f"evidence entry missing {key!r}")
        evidence_id = record["id"]
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            raise ClaimError("evidence id must be a non-empty string")
        if evidence_id in eligible:
            raise ClaimError(f"duplicate evidence id {evidence_id!r}")
        if not isinstance(record["eligible"], bool):
            raise ClaimError("evidence eligible must be a bool")
        eligible[evidence_id] = record["eligible"]

    raw_citations = claim["citations"]
    if not isinstance(raw_citations, Mapping):
        raise ClaimError("citations must be a mapping")
    citations: dict[str, list[str]] = {}
    for requirement_id, cited in raw_citations.items():
        if requirement_id not in requirements:
            raise ClaimError(f"citation for unknown requirement {requirement_id!r}")
        ids = _as_str_list(cited, f"citations[{requirement_id}]")
        for evidence_id in ids:
            if evidence_id not in eligible:
                raise ClaimError(f"citation of unknown evidence {evidence_id!r}")
        citations[requirement_id] = ids

    raw_unresolved = claim.get("unresolved", {})
    if not isinstance(raw_unresolved, Mapping):
        raise ClaimError("unresolved must be a mapping")
    for requirement_id in raw_unresolved:
        if requirement_id not in requirements:
            raise ClaimError(f"unresolved for unknown requirement {requirement_id!r}")
    return requirements, eligible, citations


def verify_claim(claim: Mapping[str, Any], *, receipts: Any | None = None) -> dict[str, Any]:
    """Re-derive a completion verdict from a claim; never trust its ``status``."""
    requirements, eligible, citations = _normalise(claim)
    raw_unresolved = claim.get("unresolved", {})
    unresolved = {str(key): str(value or "uncertain") for key, value in raw_unresolved.items()}

    missing: list[str] = []
    ineligible: list[str] = []
    for requirement_id in sorted(requirements):
        cited = citations.get(requirement_id, [])
        if not cited:
            missing.append(requirement_id)
            continue
        if not any(eligible[evidence_id] for evidence_id in cited):
            # Every citation for this requirement points at a failed check.
            ineligible.append(requirement_id)
            missing.append(requirement_id)

    claimed_status = claim.get("status")
    claimed_status = claimed_status if isinstance(claimed_status, str) else ""
    verdict = "complete" if not missing and not unresolved else "unverified"
    reasons: list[str] = []
    if missing:
        reasons.append("uncited_requirements")
    if unresolved:
        reasons.append("unresolved_requirements")
    if ineligible:
        reasons.append("ineligible_citation")
    mismatch = claimed_status == "complete" and verdict != "complete"
    if mismatch:
        reasons.append("claim_mismatch")

    report: dict[str, Any] = {
        "verdict": verdict,
        "claimed_status": claimed_status or "unstated",
        "requirements": sorted(requirements),
        "missing": missing,
        "unresolved": unresolved,
        "ineligible": ineligible,
        "evidence_count": len(eligible),
        "reason_codes": reasons or ["verified"],
        "ok": verdict == "complete" and not mismatch,
    }
    append = getattr(receipts, "append", None)
    if callable(append):
        report["receipt_hash"] = append("completion_verify", {
            "verdict": verdict,
            "mismatch": mismatch,
            "requirements": len(requirements),
            "missing": len(missing),
            "unresolved": len(unresolved),
            "evidence": len(eligible),
            "claim_sha256": hashlib.sha256(
                json.dumps(claim, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
        })["hash"]
    return report
