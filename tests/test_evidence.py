"""Evidence-gated completion tests: completion fails closed without cited,
eligible evidence or with unresolved requirements."""
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.evidence import CompletionGate, Evidence, Requirement  # noqa: E402
from savvy.post_action import Expectation, Snapshot  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


def snap(seq=1, screen="aa", **fields):
    elements = fields.pop("elements", {})
    return Snapshot(seq=seq, screen_sha256=screen, fields=fields, elements=elements)


class CompletionGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = CompletionGate([
            Requirement("saved", "document is saved",
                        Expectation("field_equals", "saved", True)),
            Requirement("dialog", "confirmation dialog is gone",
                        Expectation("element_absent", "dialog")),
        ])

    def test_completion_without_evidence_is_unverified(self):
        report = self.gate.complete()
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["missing"], ["dialog", "saved"])

    def test_observation_and_passing_check_can_be_cited(self):
        before = snap(1, "aa", saved=False, elements={"dialog": {}})
        after = snap(2, "bb", saved=True, elements={})
        obs = self.gate.record_observation(after)
        self.assertTrue(obs.eligible)
        evidence, check = self.gate.record_post_check(before, after, "saved")
        self.assertTrue(check.ok)
        self.assertTrue(evidence.eligible)
        self.assertEqual(evidence.id, "chk-2")
        self.gate.cite("saved", evidence.id)
        report = self.gate.complete()
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["missing"], ["dialog"])
        evidence2, check2 = self.gate.record_post_check(before, after, "dialog")
        self.assertTrue(check2.ok)
        self.gate.cite("dialog", evidence2.id)
        report = self.gate.complete()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["cited"], {"dialog": 1, "saved": 1})

    def test_failed_check_is_ineligible_and_cannot_be_cited(self):
        before = snap(1, "aa", saved=False, elements={"dialog": {}})
        after = snap(2, "aa", saved=False, elements={"dialog": {}})
        evidence, check = self.gate.record_post_check(before, after, "saved")
        self.assertFalse(check.ok)
        self.assertFalse(evidence.eligible)
        with self.assertRaises(ValueError):
            self.gate.cite("saved", evidence.id)
        self.assertEqual(self.gate.complete()["status"], "unverified")

    def test_unresolved_requirement_blocks_completion(self):
        before = snap(1, "aa", saved=False, elements={"dialog": {}})
        after = snap(2, "bb", saved=True, elements={})
        for req in ("saved", "dialog"):
            evidence, _ = self.gate.record_post_check(before, after, req)
            self.gate.cite(req, evidence.id)
        self.assertEqual(self.gate.complete()["status"], "complete")
        self.gate.mark_unresolved("saved", "uncertain_outcome")
        report = self.gate.complete()
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["unresolved"], {"saved": "uncertain_outcome"})
        self.gate.clear_unresolved("saved")
        self.assertEqual(self.gate.complete()["status"], "complete")

    def test_unknown_requirement_evidence_and_duplicates(self):
        with self.assertRaises(KeyError):
            self.gate.cite("nope", "obs-1")
        with self.assertRaises(KeyError):
            self.gate.evidence("obs-99")
        with self.assertRaises(KeyError):
            self.gate.mark_unresolved("nope")
        with self.assertRaises(ValueError):
            CompletionGate([Requirement("a"), Requirement("a")])
        with self.assertRaises(ValueError):
            CompletionGate([])
        with self.assertRaises(ValueError):
            CompletionGate([Requirement("plain")]).record_post_check(
                snap(), snap(2, "bb"), "plain")

    def test_receipts_are_hash_chained(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.jsonl"
            gate = CompletionGate([Requirement("saved", "saved",
                                               Expectation("field_equals", "saved", True))],
                                  receipts=ReceiptLog(path))
            before = snap(1, "aa", saved=False)
            after = snap(2, "bb", saved=True)
            evidence, _ = gate.record_post_check(before, after, "saved")
            gate.cite("saved", evidence.id)
            report = gate.complete()
            self.assertTrue(report["receipt_hash"])
            ok, detail = verify(path)
            self.assertTrue(ok, detail)


if __name__ == "__main__":
    unittest.main()
