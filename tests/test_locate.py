"""Perception fusion tests: normalization, dedupe, agreement, determinism.

Pure data in, pure table out -- no drivers, no models, no screen.
"""
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.locate import (  # noqa: E402
    Element, describe, fuse, iou, pixel_candidate, to_element_table,
)


def uia(role, name, bounds=None, enabled=True, offscreen=False, ref=1):
    return {"ref": ref, "role": role, "name": name, "bounds": bounds,
            "enabled": enabled, "offscreen": offscreen}


def dom(role, name, bounds=None, enabled=True, value=""):
    return {"ref": 1, "role": role, "name": name, "value": value,
            "enabled": enabled}


class IoUTests(unittest.TestCase):
    def test_identical_is_one(self):
        self.assertEqual(iou((10, 10, 20, 20), (10, 10, 20, 20)), 1.0)

    def test_disjoint_is_zero(self):
        self.assertEqual(iou((0, 0, 10, 10), (20, 20, 10, 10)), 0.0)

    def test_half_overlap(self):
        # inter 5*10=50, union 100+100-50=150
        self.assertAlmostEqual(iou((0, 0, 10, 10), (5, 0, 10, 10)), 50 / 150)

    def test_containment_and_empty(self):
        self.assertAlmostEqual(iou((0, 0, 10, 10), (2, 2, 4, 4)), 16 / 100)
        self.assertEqual(iou((0, 0, 0, 5), (0, 0, 10, 10)), 0.0)
        self.assertEqual(iou((0, 0, 0, 0), (0, 0, 0, 0)), 0.0)


class FuseTests(unittest.TestCase):
    def test_dedupe_across_uia_dom_keeps_uia_and_boosts(self):
        table = fuse(
            [uia("Button", "Save", [0, 0, 100, 40])],
            [dom("button", " save ", [2, 2, 100, 40])],
        )
        self.assertEqual(len(table), 1)
        el = table[0]
        self.assertIsInstance(el, Element)
        self.assertEqual(el.source, "uia")
        self.assertEqual(el.ref, 1)
        self.assertAlmostEqual(el.score, 1.1)

    def test_same_name_different_place_is_not_deduped(self):
        table = fuse([uia("Button", "OK", [0, 0, 40, 20]),
                      uia("Button", "OK", [300, 0, 40, 20])])
        self.assertEqual(len(table), 2)
        self.assertEqual([e.score for e in table], [1.0, 1.0])

    def test_three_sources_agree(self):
        table = fuse(
            [uia("Button", "Send", [10, 10, 60, 24])],
            [dom("Button", "Send", [11, 11, 60, 24])],
            [pixel_candidate(20, 20, role="Button", name="Send")],
        )
        self.assertEqual(len(table), 1)
        self.assertAlmostEqual(table[0].score, 1.2)

    def test_disabled_and_offscreen_dropped(self):
        table = fuse([
            uia("Button", "Disabled", [0, 0, 10, 10], enabled=False),
            uia("Button", "Hidden", [0, 0, 10, 10], offscreen=True),
            uia("Button", "Live", [0, 0, 10, 10]),
        ])
        self.assertEqual([e.name for e in table], ["Live"])

    def test_missing_role_or_name_dropped(self):
        table = fuse([
            {"role": "Button", "bounds": [0, 0, 10, 10]},
            {"name": "ghost", "bounds": [0, 0, 10, 10]},
            {"role": "   ", "name": "blank role"},
            {"role": "Edit", "name": "Text Editor"},
            "not a dict",
            None,
        ])
        self.assertEqual([e.name for e in table], ["Text Editor"])

    def test_pixel_candidate_merges_with_matching_a11y_element(self):
        table = fuse(
            [uia("Button", "Save", [100, 100, 80, 30])],
            [pixel_candidate(120, 110, role="Button", name="Save")],
        )
        self.assertEqual(len(table), 1)
        self.assertEqual(table[0].source, "uia")
        self.assertAlmostEqual(table[0].score, 1.1)

    def test_pixel_candidate_outside_is_its_own_element(self):
        table = fuse(
            [uia("Button", "Save", [100, 100, 80, 30])],
            [pixel_candidate(500, 500)],
        )
        self.assertEqual(len(table), 2)
        pixel = next(e for e in table if e.source == "pixel")
        self.assertEqual(pixel.name, "pixel")
        self.assertEqual(pixel.bounds, (500, 500, 1, 1))

    def test_explicit_source_pair(self):
        table = fuse(("dom", [dom("Link", "Docs")]))
        self.assertEqual(table[0].source, "dom")

    def test_refs_sequential_and_deterministic_across_shuffle(self):
        uia_rows = [uia("Button", "Save", [0, 0, 100, 40]),
                    uia("Edit", "Search", [0, 60, 200, 30])]
        dom_rows = [dom("Button", "Save", [1, 1, 100, 40]),
                    dom("Link", "Docs", [0, 120, 80, 20])]
        pixel_rows = [pixel_candidate(10, 10, role="Button", name="Save"),
                      pixel_candidate(400, 400)]

        def run(u, d, p):
            return [(e.ref, e.source, e.name, e.score)
                    for e in fuse(u, d, p)]

        baseline = run(uia_rows, dom_rows, pixel_rows)
        self.assertEqual([row[0] for row in baseline],
                         list(range(1, len(baseline) + 1)))
        rng = random.Random(7)
        for _ in range(5):
            u, d, p = (list(rows) for rows in (uia_rows, dom_rows, pixel_rows))
            rng.shuffle(u), rng.shuffle(d), rng.shuffle(p)
            self.assertEqual(run(u, d, p), baseline)

    def test_to_element_table_and_describe(self):
        table = fuse([uia("Button", "Save", [0, 0, 100, 40])],
                     [pixel_candidate(10, 10)])
        self.assertEqual(to_element_table(table), {1, 2})
        self.assertEqual(to_element_table([]), set())
        line = describe(table, 1)
        for piece in ("#1", "Button", "Save", "uia"):
            self.assertIn(piece, line)
        self.assertIn("pixel", describe(table, 2))
        self.assertEqual(describe(table, 99), "#99 not found")


if __name__ == "__main__":
    unittest.main()
