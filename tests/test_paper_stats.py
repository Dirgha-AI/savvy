"""Tests for scripts/paper_stats.py pure statistical functions."""
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from paper_stats import (  # noqa: E402
    area_bucket,
    bbox_distance,
    distance_bucket,
    mcnemar_chi2_cc,
    mcnemar_exact_p,
    paired_bootstrap_ci,
    rel_area_bucket,
    wilson_interval,
)


class McNemarTests(unittest.TestCase):
    def test_zero_discordant(self):
        self.assertEqual(mcnemar_exact_p(0, 0), 1.0)
        self.assertEqual(mcnemar_chi2_cc(0, 0), (0.0, 1.0))

    def test_symmetry(self):
        self.assertAlmostEqual(mcnemar_exact_p(146, 103), mcnemar_exact_p(103, 146), places=15)
        stat1, p1 = mcnemar_chi2_cc(146, 103)
        stat2, p2 = mcnemar_chi2_cc(103, 146)
        self.assertAlmostEqual(stat1, stat2, places=15)
        self.assertAlmostEqual(p1, p2, places=15)

    def test_small_known_values(self):
        # m=1, b=1, c=0: two-sided p = 2 * (1/2)^1 = 1.0
        self.assertAlmostEqual(mcnemar_exact_p(1, 0), 1.0, places=15)
        # m=5, b=5, c=0: p = 2/2^5 = 0.0625
        self.assertAlmostEqual(mcnemar_exact_p(5, 0), 0.0625, places=15)
        # b=c=3: p = 1.0
        self.assertAlmostEqual(mcnemar_exact_p(3, 3), 1.0, places=15)

    def test_known_pair_value(self):
        # Fara vs UI-TARS ScreenSpot-v2 strict: b=146, c=103, m=249.
        p = mcnemar_exact_p(146, 103)
        self.assertAlmostEqual(p, 0.007651, places=5)
        self.assertGreater(p, 0.0)
        self.assertLess(p, 0.01)

    def test_extreme_value_is_small_not_zero(self):
        p = mcnemar_exact_p(628, 55)
        self.assertGreater(p, 0.0)
        self.assertLess(p, 1e-100)
        self.assertLess(p, mcnemar_exact_p(146, 103))

    def test_chi2_continuity_correction(self):
        stat, p = mcnemar_chi2_cc(146, 103)
        self.assertAlmostEqual(stat, (43 - 1) ** 2 / 249, places=10)
        expected_p = math.erfc(math.sqrt(stat / 2.0))
        self.assertAlmostEqual(p, expected_p, places=12)
        # |b-c| == 1 -> continuity-corrected statistic is zero, p=1.
        self.assertEqual(mcnemar_chi2_cc(10, 11), (0.0, 1.0))
        # Symmetric case b=c -> zero statistic, p=1.
        stat_sym, p_sym = mcnemar_chi2_cc(20, 20)
        self.assertEqual(stat_sym, 0.0)
        self.assertEqual(p_sym, 1.0)


class WilsonTests(unittest.TestCase):
    def test_known_wilson(self):
        # adapter@4MP full-set: 776/1581.
        lo, hi = wilson_interval(776, 1581)
        self.assertAlmostEqual(lo, 0.4662, places=4)
        self.assertAlmostEqual(hi, 0.5155, places=4)
        self.assertLess(lo, 776 / 1581)
        self.assertGreater(hi, 776 / 1581)

    def test_boundaries(self):
        lo, hi = wilson_interval(0, 10)
        self.assertEqual(lo, 0.0)
        self.assertGreater(hi, 0.2)
        self.assertLess(hi, 0.35)
        lo, hi = wilson_interval(10, 10)
        self.assertAlmostEqual(hi, 1.0, places=12)
        self.assertLess(lo, 0.8)
        self.assertGreater(lo, 0.65)

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            wilson_interval(0, 0)
        with self.assertRaises(ValueError):
            wilson_interval(11, 10)
        with self.assertRaises(ValueError):
            wilson_interval(-1, 10)

    def test_interval_narrows_with_n(self):
        lo_small, hi_small = wilson_interval(50, 100)
        lo_big, hi_big = wilson_interval(500, 1000)
        self.assertLess(hi_big - lo_big, hi_small - lo_small)


class BBoxDistanceTests(unittest.TestCase):
    def test_inside_is_zero(self):
        self.assertEqual(bbox_distance((15, 25), [10, 20, 30, 40]), (0.0, 0.0, 0.0))
        self.assertEqual(bbox_distance((10, 20), [10, 20, 30, 40]), (0.0, 0.0, 0.0))
        self.assertEqual(bbox_distance((30, 40), [10, 20, 30, 40]), (0.0, 0.0, 0.0))

    def test_horizontal_vertical_diagonal(self):
        d, dx, dy = bbox_distance((5, 25), [10, 20, 30, 40])
        self.assertEqual((d, dx, dy), (5.0, 5.0, 0.0))
        d, dx, dy = bbox_distance((15, 45), [10, 20, 30, 40])
        self.assertEqual((d, dx, dy), (5.0, 0.0, 5.0))
        d, dx, dy = bbox_distance((5, 15), [10, 20, 30, 40])
        self.assertAlmostEqual(d, math.hypot(5, 5), places=12)
        self.assertEqual((dx, dy), (5.0, 5.0))

    def test_above_right_corner(self):
        d, dx, dy = bbox_distance((34, 16), [10, 20, 30, 40])
        self.assertAlmostEqual(d, math.hypot(4, 4), places=12)
        self.assertEqual((dx, dy), (4.0, 4.0))


class BootstrapTests(unittest.TestCase):
    def test_deterministic_given_seed(self):
        diff = [1, 0, -1, 1, 1, 0, -1, 1, 0, 1] * 20
        ci_a = paired_bootstrap_ci(diff, seed=20261218, resamples=2000)
        ci_b = paired_bootstrap_ci(diff, seed=20261218, resamples=2000)
        self.assertEqual(ci_a, ci_b)
        self.assertLessEqual(ci_a[0], ci_a[1])

    def test_all_positive_is_degenerate(self):
        self.assertEqual(paired_bootstrap_ci([1] * 50, seed=7, resamples=500), (100.0, 100.0))

    def test_all_zero_is_degenerate(self):
        self.assertEqual(paired_bootstrap_ci([0] * 50, seed=7, resamples=500), (0.0, 0.0))

    def test_all_negative_is_degenerate(self):
        self.assertEqual(paired_bootstrap_ci([-1] * 50, seed=7, resamples=500), (-100.0, -100.0))

    def test_ci_contains_point_estimate(self):
        diff = [1, 1, 0, -1, 0] * 40  # point estimate = (80-40)/200 = 20 pp
        lo, hi = paired_bootstrap_ci(diff, seed=20261218, resamples=4000)
        self.assertLess(lo, 20.0)
        self.assertGreater(hi, 20.0)
        self.assertLess(lo, hi)

    def test_rejects_non_paired_values(self):
        with self.assertRaises(ValueError):
            paired_bootstrap_ci([2, -1, 0])
        with self.assertRaises(ValueError):
            paired_bootstrap_ci([])


class BucketTests(unittest.TestCase):
    def test_area_buckets(self):
        self.assertEqual(area_bucket(999.9), "<1000 px2")
        self.assertEqual(area_bucket(1000.0), "1k-5k px2")
        self.assertEqual(area_bucket(5000.0), "5k-25k px2")
        self.assertEqual(area_bucket(25000.0), "25k-100k px2")
        self.assertEqual(area_bucket(100000.0), ">=100k px2")

    def test_relative_area_buckets(self):
        self.assertEqual(rel_area_bucket(0.0004), "<0.05% of image")
        self.assertEqual(rel_area_bucket(0.001), "0.05-0.2% of image")
        self.assertEqual(rel_area_bucket(0.002), ">=0.2% of image")

    def test_distance_buckets(self):
        self.assertEqual(distance_bucket(0.0), "0 px (inside)")
        self.assertEqual(distance_bucket(5.0), "<=5 px")
        self.assertEqual(distance_bucket(5.01), "6-15 px")
        self.assertEqual(distance_bucket(15.0), "6-15 px")
        self.assertEqual(distance_bucket(15.01), "16-50 px")
        self.assertEqual(distance_bucket(50.0), "16-50 px")
        self.assertEqual(distance_bucket(50.01), ">50 px")


if __name__ == "__main__":
    unittest.main()
