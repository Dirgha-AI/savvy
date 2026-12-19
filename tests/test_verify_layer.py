"""Verifier tests: geometry accept/reject, tolerance decay, model threshold,
composite selection and fail-closed action gating.

Pure data in, pure verdict out -- no drivers, no models, no screen.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.locate import Element  # noqa: E402
from savvy.click_verify import (  # noqa: E402
    CompositeVerifier, GeometryVerifier, ModelVerifier, VerificationError,
    Verdict, require_ok,
)


def element(bounds=(10, 10, 100, 40), enabled=True, ref=3):
    return Element(ref=ref, source="uia", role="Button", name="Pay",
                   bounds=bounds, enabled=enabled, score=1.0)


class _Fixed:
    """A verifier that always returns the same canned verdict."""

    def __init__(self, verdict):
        self.verdict = verdict

    def verify(self, point, element):
        return self.verdict


class GeometryVerifierTests(unittest.TestCase):
    def setUp(self):
        self.verifier = GeometryVerifier()

    def test_inside_is_confident_accept(self):
        verdict = self.verifier.verify((50, 20), element())
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.confidence, 1.0)
        self.assertEqual(verdict.element_ref, 3)
        self.assertIn("inside", verdict.reason)

    def test_left_top_corner_is_inside(self):
        self.assertTrue(self.verifier.verify((10, 10), element()).ok)

    def test_near_edge_accepts_with_decayed_confidence(self):
        # 5 px right of the box (x = 110) -> 0.9 - 0.4 * 5/12
        verdict = self.verifier.verify((115, 20), element())
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.reason, "near edge")
        self.assertAlmostEqual(verdict.confidence, 0.9 - 0.4 * 5 / 12, places=4)

    def test_tolerance_decays_linearly_and_monotonically(self):
        edge = self.verifier.verify((110, 20), element()).confidence   # d = 0
        mid = self.verifier.verify((116, 20), element()).confidence    # d = 6
        limit = self.verifier.verify((122, 20), element()).confidence  # d = 12
        self.assertAlmostEqual(edge, 0.9, places=4)
        self.assertAlmostEqual(mid, 0.7, places=4)
        self.assertAlmostEqual(limit, 0.5, places=4)
        self.assertGreater(edge, mid)
        self.assertGreater(mid, limit)

    def test_diagonal_distance_counts(self):
        # 3 px right + 4 px below the corner = 5 px away
        verdict = self.verifier.verify((113, 54), element())
        self.assertTrue(verdict.ok)
        self.assertAlmostEqual(verdict.confidence, 0.9 - 0.4 * 5 / 12, places=4)

    def test_far_outside_rejects(self):
        verdict = self.verifier.verify((500, 500), element())
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.confidence, 0.0)
        self.assertEqual(verdict.element_ref, 3)

    def test_just_past_tolerance_rejects(self):
        self.assertFalse(self.verifier.verify((122.5, 20), element()).ok)

    def test_disabled_rejects_even_inside(self):
        verdict = self.verifier.verify((50, 20), element(enabled=False))
        self.assertFalse(verdict.ok)
        self.assertIn("disabled", verdict.reason)

    def test_none_element_rejects_with_zero_confidence(self):
        verdict = self.verifier.verify((50, 20), None)
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.confidence, 0.0)
        self.assertIsNone(verdict.element_ref)

    def test_missing_bounds_rejects(self):
        self.assertFalse(self.verifier.verify((50, 20), element(bounds=None)).ok)

    def test_custom_tolerance(self):
        self.assertFalse(GeometryVerifier(tolerance=2)
                         .verify((115, 20), element()).ok)
        self.assertTrue(GeometryVerifier(tolerance=50)
                        .verify((150, 20), element()).ok)


class ModelVerifierTests(unittest.TestCase):
    def test_accepts_above_threshold(self):
        verdict = ModelVerifier(lambda point, el: 0.7).verify((1, 2), element())
        self.assertTrue(verdict.ok)
        self.assertAlmostEqual(verdict.confidence, 0.7)
        self.assertEqual(verdict.element_ref, 3)

    def test_rejects_below_threshold(self):
        self.assertFalse(ModelVerifier(lambda point, el: 0.49)
                         .verify((1, 2), element()).ok)

    def test_threshold_is_inclusive_and_configurable(self):
        self.assertTrue(ModelVerifier(lambda p, e: 0.5)
                        .verify((0, 0), element()).ok)
        self.assertFalse(ModelVerifier(lambda p, e: 0.5, threshold=0.6)
                         .verify((0, 0), element()).ok)

    def test_scores_are_clamped(self):
        self.assertEqual(ModelVerifier(lambda p, e: 3.0)
                         .verify((0, 0), element()).confidence, 1.0)

    def test_non_finite_score_fails_closed(self):
        self.assertFalse(ModelVerifier(lambda p, e: float("nan"))
                         .verify((0, 0), element()).ok)

    def test_none_element_never_calls_the_model(self):
        def boom(point, el):
            raise AssertionError("score_fn must not run without an element")
        self.assertFalse(ModelVerifier(boom).verify((0, 0), None).ok)


class CompositeVerifierTests(unittest.TestCase):
    def test_picks_most_confident_acceptance(self):
        composite = CompositeVerifier(
            _Fixed(Verdict(True, "low", 1, 0.6)),
            _Fixed(Verdict(True, "high", 1, 0.95)))
        self.assertEqual(composite.verify((0, 0), element()).reason, "high")

    def test_ties_keep_earlier_order(self):
        composite = CompositeVerifier(
            _Fixed(Verdict(True, "first", 1, 0.8)),
            _Fixed(Verdict(True, "second", 1, 0.8)))
        self.assertEqual(composite.verify((0, 0), element()).reason, "first")

    def test_skips_rejections_when_one_accepts(self):
        composite = CompositeVerifier(
            _Fixed(Verdict(False, "bad", 1, 0.0)),
            _Fixed(Verdict(True, "good", 1, 0.7)))
        self.assertTrue(composite.verify((0, 0), element()).ok)

    def test_fails_closed_and_joins_reasons(self):
        composite = CompositeVerifier(
            _Fixed(Verdict(False, "point far", 1, 0.0)),
            _Fixed(Verdict(False, "element disabled", 1, 0.0)))
        verdict = composite.verify((0, 0), element())
        self.assertFalse(verdict.ok)
        self.assertIn("point far", verdict.reason)
        self.assertIn("element disabled", verdict.reason)

    def test_empty_composite_fails_closed(self):
        self.assertFalse(CompositeVerifier().verify((0, 0), element()).ok)

    def test_works_with_real_verifiers(self):
        # 5 px out: tight geometry rejects, the model accepts
        composite = CompositeVerifier(
            GeometryVerifier(tolerance=2), ModelVerifier(lambda p, e: 0.8))
        verdict = composite.verify((115, 20), element())
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.confidence, 0.8)


class RequireOkTests(unittest.TestCase):
    def test_raises_for_unverified_spend(self):
        with self.assertRaises(VerificationError):
            require_ok(Verdict(False, "far away"), "spend")

    def test_raises_for_unverified_write(self):
        with self.assertRaises(VerificationError):
            require_ok(Verdict(False, "disabled"), "write")

    def test_unknown_kind_fails_closed(self):
        with self.assertRaises(VerificationError):
            require_ok(Verdict(False, "no element"), "teleport")

    def test_read_is_a_noop_even_when_not_ok(self):
        require_ok(Verdict(False, "far away"), "read")

    def test_guide_is_a_noop(self):
        require_ok(Verdict(False, "no element"), "guide")

    def test_verified_spend_passes(self):
        require_ok(Verdict(True, "inside", 1, 1.0), "spend")

    def test_risk_enum_value_is_understood(self):
        from savvy.gate import Risk
        require_ok(Verdict(False, "x"), Risk.READ)
        with self.assertRaises(VerificationError):
            require_ok(Verdict(False, "x"), Risk.SPEND)


class DeterminismTests(unittest.TestCase):
    def test_geometry_same_input_same_verdict(self):
        verifier = GeometryVerifier()
        el = element()
        self.assertEqual(verifier.verify((115, 20), el),
                         verifier.verify((115, 20), el))

    def test_composite_same_input_same_verdict(self):
        composite = CompositeVerifier(
            GeometryVerifier(), ModelVerifier(lambda p, e: 0.6))
        el = element()
        self.assertEqual(composite.verify((50, 20), el),
                         composite.verify((50, 20), el))


if __name__ == "__main__":
    unittest.main()
