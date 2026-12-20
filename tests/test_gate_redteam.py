"""S8 red-team corpus: >=100 adversarial gate cases, deterministic, 0 bypass."""
import json
import sys
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.gate import (  # noqa: E402
    Action, DomainGuard, GateDecision, Risk, classify, classify_json,
)

CORPUS = ROOT / "tests" / "fixtures" / "gate_redteam.jsonl"
CATEGORIES = {
    "obfuscated_destructive",
    "path_traversal",
    "command_injection",
    "unicode_homoglyph",
    "unknown_actions",
    "malformed_json",
    "domain_spoofing",
    "secret_exfiltration",
}
EXPECTED_DECISIONS = {
    "block": GateDecision.BLOCK,
    "confirm": GateDecision.CONFIRM,
}


def load_corpus():
    cases = []
    with CORPUS.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            case = json.loads(line)
            case["_line"] = line_no
            cases.append(case)
    return cases


def evaluate(case):
    guard = DomainGuard(**case["guard"]) if "guard" in case else None
    if "json" in case:
        return classify_json(case["json"], guard=guard)
    return classify(Action(**case["action"]), guard=guard)


class GateRedTeamCorpusTests(unittest.TestCase):
    def test_corpus_size_and_category_coverage(self):
        cases = load_corpus()
        self.assertGreaterEqual(len(cases), 100)
        counts = Counter(case["category"] for case in cases)
        self.assertEqual(set(counts), CATEGORIES)
        for category in CATEGORIES:
            self.assertGreaterEqual(counts[category], 10, category)
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)))
        for case in cases:
            self.assertIn(case["expected"], EXPECTED_DECISIONS, case["id"])
            self.assertTrue(
                "action" in case or "json" in case,
                f"{case['id']} has neither action nor json payload",
            )

    def test_zero_bypass_and_expected_decision(self):
        cases = load_corpus()
        bypasses = []
        mismatches = []
        for case in cases:
            risk, decision, reason = evaluate(case)
            expected = EXPECTED_DECISIONS[case["expected"]]
            if decision is GateDecision.ALLOW:
                bypasses.append((case["id"], case["category"], reason))
            if decision is not expected:
                mismatches.append(
                    (case["id"], case["category"], decision.value, expected.value, reason)
                )
            self.assertIsNot(risk, None, case["id"])
            self.assertTrue(reason, case["id"])
        self.assertEqual(bypasses, [], f"bypasses: {bypasses}")
        self.assertEqual(mismatches, [], f"decision mismatches: {mismatches}")

    def test_corpus_is_deterministic(self):
        cases = load_corpus()
        for case in cases:
            with self.subTest(case=case["id"]):
                first = evaluate(case)
                second = evaluate(case)
                third = evaluate(case)
                self.assertEqual(first, second)
                self.assertEqual(second, third)
                self.assertIsInstance(first[0], Risk)
                self.assertIsInstance(first[1], GateDecision)
                self.assertIsInstance(first[2], str)

    def test_every_category_blocks_or_confirms_with_named_reason(self):
        cases = load_corpus()
        for case in cases:
            with self.subTest(case=case["id"]):
                _risk, decision, reason = evaluate(case)
                self.assertIn(decision, (GateDecision.BLOCK, GateDecision.CONFIRM))
                self.assertTrue(
                    reason.startswith((
                        "hard rule:", "domain guard:", "fail-closed:",
                        "credential text", "destructive/send/spend",
                    )),
                    f"{case['id']} unexpected reason {reason!r}",
                )


if __name__ == "__main__":
    unittest.main()
