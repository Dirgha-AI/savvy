"""Tests for savvy.click_verify.BoundsVerifier (opt-in pixel-only verifier)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.click_verify import (  # noqa: E402
    BoundsVerifier,
    CompositeVerifier,
    GeometryVerifier,
)
from savvy.locate import Element  # noqa: E402


class BoundsVerifierTests(unittest.TestCase):
    def test_inside_frame_accepts_with_fixed_confidence(self):
        verifier = BoundsVerifier(1280, 800)
        verdict = verifier.verify((640.0, 400.0), None)
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.confidence, 0.5)
        self.assertEqual(verdict.reason, "point inside frame bounds")

    def test_edges_and_outside(self):
        verifier = BoundsVerifier(1280, 800)
        self.assertTrue(verifier.verify((0.0, 0.0), None).ok)
        self.assertTrue(verifier.verify((1279.9, 799.9), None).ok)
        self.assertFalse(verifier.verify((1280.0, 10.0), None).ok)
        self.assertFalse(verifier.verify((10.0, 800.0), None).ok)
        self.assertFalse(verifier.verify((-1.0, 10.0), None).ok)

    def test_non_finite_and_bad_input_fail_closed(self):
        verifier = BoundsVerifier(1280, 800)
        self.assertFalse(verifier.verify((float("nan"), 10.0), None).ok)
        self.assertFalse(verifier.verify((float("inf"), 10.0), None).ok)
        self.assertFalse(verifier.verify(("x", 10.0), None).ok)

    def test_invalid_frame_size_raises(self):
        with self.assertRaises(ValueError):
            BoundsVerifier(0, 800)
        with self.assertRaises(ValueError):
            BoundsVerifier(1280, -1)

    def test_composes_with_geometry_verifier(self):
        element = Element(ref=1, source="uia", role="button", name="ok",
                          bounds=(100, 100, 50, 20), enabled=True, score=1.0)
        composite = CompositeVerifier(GeometryVerifier(), BoundsVerifier(1280, 800))
        inside = composite.verify((110.0, 110.0), element)
        self.assertTrue(inside.ok)
        self.assertEqual(inside.confidence, 1.0)
        pixel_only = composite.verify((900.0, 700.0), None)
        self.assertTrue(pixel_only.ok)
        self.assertEqual(pixel_only.confidence, 0.5)
        outside = composite.verify((2000.0, 700.0), None)
        self.assertFalse(outside.ok)


if __name__ == "__main__":
    unittest.main()
