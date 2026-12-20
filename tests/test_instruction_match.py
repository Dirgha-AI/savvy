"""Deterministic instruction-match tests: happy path, refusals, boundaries."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.click_verify import Verdict  # noqa: E402
from savvy.gui_actor_verify import ClickCandidate, guarded_click  # noqa: E402
from savvy.gate import Action  # noqa: E402
from savvy.instruction_match import (  # noqa: E402
    LexicalMatchVerifier,
    normalise_words,
    rank_candidates,
    score_pair,
)
from savvy.locate import Element  # noqa: E402


def el(ref, name, role="button"):
    return Element(ref=ref, source="a11y", role=role, name=name, bounds=None,
                   enabled=True, score=1.0)


def click(instruction, element, kind="save"):
    return ClickCandidate(instruction=instruction, element=element,
                          point=(1, 1), action=Action(kind, text=instruction,
                                                      target="app"))


class ScoringTests(unittest.TestCase):
    def test_stop_words_dropped_and_normalised(self):
        self.assertEqual(normalise_words("Click the Save Button"), ("save",))

    def test_overlap_scores_between_zero_and_one(self):
        self.assertAlmostEqual(score_pair("save draft", "Save draft"), 1.0)
        self.assertEqual(score_pair("logout", "save draft"), 0.0)
        self.assertEqual(score_pair("", "save draft"), 0.0)

    def test_ranking_reports_runner_up_margin(self):
        ranked = rank_candidates("delete conversation",
                                 ["Delete all", "Delete conversation"])
        self.assertEqual(ranked[0].label, "Delete conversation")
        self.assertAlmostEqual(ranked[0].score, 1.0)
        self.assertGreater(ranked[0].margin, 0.0)


class VerifierTests(unittest.TestCase):
    def test_matching_label_accepted(self):
        verifier = LexicalMatchVerifier([el(1, "Save draft"), el(2, "Log out")])
        verdict = verifier.verify(click("save the draft", el(1, "Save draft")))
        self.assertIsInstance(verdict, Verdict)
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.element_ref, 1)

    def test_unrelated_element_refused(self):
        verifier = LexicalMatchVerifier([el(1, "Save draft", "button")])
        verdict = verifier.verify(click("log out of the app",
                                        el(1, "Save draft")))
        self.assertFalse(verdict.ok)
        self.assertIn("label match", verdict.reason)

    def test_no_element_and_blank_label_fail_closed(self):
        verifier = LexicalMatchVerifier()
        self.assertFalse(verifier.verify(click("save", None)).ok)
        self.assertFalse(verifier.verify(click("save", el(3, "   "))).ok)
        self.assertFalse(verifier.verify(click("the of it",
                                               el(4, "Save"))).ok)


class BoundaryTests(unittest.TestCase):
    def test_ambiguous_field_refused(self):
        # Choosing between equally good labels is not evidence.
        verifier = LexicalMatchVerifier([el(1, "Delete chat"),
                                        el(2, "chat delete")])
        verdict = verifier.verify(click("delete chat", el(1, "Delete chat")))
        self.assertFalse(verdict.ok)
        self.assertIn("ambiguous", verdict.reason)

    def test_better_match_elsewhere_refused(self):
        verifier = LexicalMatchVerifier([el(1, "Save draft"),
                                        el(2, "Save invoice draft")])
        verdict = verifier.verify(click("save the invoice draft",
                                        el(1, "Save draft")))
        self.assertFalse(verdict.ok)
        self.assertIn("better match", verdict.reason)

    def test_threshold_bounds_checked(self):
        with self.assertRaises(ValueError):
            LexicalMatchVerifier(threshold=0.0)
        with self.assertRaises(ValueError):
            LexicalMatchVerifier(min_margin=-1)

    def test_composes_with_guarded_click_for_spend_risk(self):
        verifier = LexicalMatchVerifier([el(1, "Pay now")])
        candidate = ClickCandidate(
            instruction="pay the invoice now", element=el(1, "Pay now"),
            point=(1, 1), action=Action("click", text="pay now", target="shop"))
        # A mismatched field never yields an allow, whatever the risk class.
        self.assertNotEqual(guarded_click(candidate, verifier).value, "allow")
        verifier = LexicalMatchVerifier([el(1, "Pay now")])
        candidate.element = el(1, "Pay now")
        self.assertTrue(verifier.verify(candidate).ok)


if __name__ == "__main__":
    unittest.main()
