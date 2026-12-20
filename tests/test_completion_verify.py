"""Tests for evidence-gated completion claim verification (`completion_verify`)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.completion_verify import ClaimError, verify_claim  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402


def complete_claim() -> dict:
    return {
        "status": "complete",
        "requirements": ["saved", "visible"],
        "evidence": [
            {"id": "obs-1", "kind": "observation", "eligible": True},
            {"id": "chk-1", "kind": "post_check", "eligible": True},
        ],
        "citations": {"saved": ["chk-1"], "visible": ["obs-1"]},
        "unresolved": {},
    }


class HappyPathTests(unittest.TestCase):
    def test_a_fully_cited_claim_verifies(self) -> None:
        report = verify_claim(complete_claim())
        self.assertEqual(report["verdict"], "complete")
        self.assertTrue(report["ok"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["reason_codes"], ["verified"])

    def test_verification_receipt_carries_counts_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
            claim = complete_claim()
            claim["citations"]["saved"] = ["chk-1"]
            report = verify_claim(claim, receipts=receipts)
            self.assertIn("receipt_hash", report)
            written = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
            self.assertIn("completion_verify", written)
            self.assertNotIn("obs-1", written)  # evidence ids stay out of the audit log


class RefusalTests(unittest.TestCase):
    def test_missing_keys_are_refused(self) -> None:
        with self.assertRaises(ClaimError):
            verify_claim({"requirements": ["a"], "evidence": []})
        with self.assertRaises(ClaimError):
            verify_claim("not a mapping")

    def test_duplicate_ids_are_refused(self) -> None:
        claim = complete_claim()
        claim["requirements"] = ["saved", "saved"]
        with self.assertRaises(ClaimError):
            verify_claim(claim)
        claim = complete_claim()
        claim["evidence"].append({"id": "obs-1", "eligible": True})
        with self.assertRaises(ClaimError):
            verify_claim(claim)

    def test_citation_of_unknown_evidence_is_refused(self) -> None:
        claim = complete_claim()
        claim["citations"]["saved"] = ["ghost-9"]
        with self.assertRaises(ClaimError):
            verify_claim(claim)

    def test_citation_of_unknown_requirement_is_refused(self) -> None:
        claim = complete_claim()
        claim["citations"]["invented"] = ["obs-1"]
        with self.assertRaises(ClaimError):
            verify_claim(claim)

    def test_uncited_requirement_downgrades_to_unverified(self) -> None:
        claim = complete_claim()
        del claim["citations"]["visible"]
        report = verify_claim(claim)
        self.assertEqual(report["verdict"], "unverified")
        self.assertEqual(report["missing"], ["visible"])
        self.assertIn("uncited_requirements", report["reason_codes"])
        self.assertIn("claim_mismatch", report["reason_codes"])
        self.assertFalse(report["ok"])

    def test_ineligible_citation_is_not_evidence(self) -> None:
        claim = complete_claim()
        claim["evidence"][1]["eligible"] = False  # chk-1 failed
        report = verify_claim(claim)
        self.assertEqual(report["verdict"], "unverified")
        self.assertIn("saved", report["ineligible"])
        self.assertIn("ineligible_citation", report["reason_codes"])

    def test_unresolved_requirement_blocks_completion(self) -> None:
        claim = complete_claim()
        claim["unresolved"] = {"visible": "stale_state_id"}
        report = verify_claim(claim)
        self.assertEqual(report["verdict"], "unverified")
        self.assertEqual(report["unresolved"], {"visible": "stale_state_id"})

    def test_a_tampered_complete_claim_is_reported_as_mismatch(self) -> None:
        claim = complete_claim()
        claim["citations"] = {}
        report = verify_claim(claim)
        self.assertEqual(report["claimed_status"], "complete")
        self.assertEqual(report["verdict"], "unverified")
        self.assertFalse(report["ok"])
        self.assertIn("claim_mismatch", report["reason_codes"])

    def test_cli_refuses_to_trust_a_tampered_claim(self) -> None:
        from savvy.surface_cli import cmd_verify

        claim = complete_claim()
        claim["citations"] = {}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claim.json"
            path.write_text(json.dumps(claim), encoding="utf-8")
            self.assertEqual(cmd_verify(["completion", "--claim", str(path), "--json"]), 1)
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps(complete_claim()), encoding="utf-8")
            self.assertEqual(cmd_verify(["completion", "--claim", str(good), "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
