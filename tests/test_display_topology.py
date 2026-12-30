"""Display topology tests: validation, multi-monitor queries, DPI mapping, detection."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.display_topology import (  # noqa: E402
    Display, DisplayTopology, TopologyError, detect_topology,
)
from savvy.perception import Rect  # noqa: E402


def dual():
    return DisplayTopology((
        Display("left", 0, 0, 1920, 1080, scale=1.0, primary=True, name="Left"),
        Display("right", 1920, 0, 2560, 1440, scale=2.0, name="Right"),
    ))


class ValidationTests(unittest.TestCase):
    def test_empty_topology_rejected(self):
        with self.assertRaises(TopologyError):
            DisplayTopology(())

    def test_duplicate_id_rejected(self):
        with self.assertRaises(TopologyError):
            DisplayTopology((
                Display("a", 0, 0, 100, 100, primary=True),
                Display("a", 100, 0, 100, 100),
            ))

    def test_requires_exactly_one_primary(self):
        with self.assertRaises(TopologyError):
            DisplayTopology((Display("a", 0, 0, 100, 100),))
        with self.assertRaises(TopologyError):
            DisplayTopology((
                Display("a", 0, 0, 100, 100, primary=True),
                Display("b", 100, 0, 100, 100, primary=True),
            ))

    def test_overlap_rejected(self):
        with self.assertRaises(TopologyError):
            DisplayTopology((
                Display("a", 0, 0, 100, 100, primary=True),
                Display("b", 50, 0, 100, 100),
            ))

    def test_invalid_geometry_rejected(self):
        for kwargs in ({"width": 0}, {"height": -5}, {"x": "10"}, {"x": True},
                       {"scale": 0}, {"scale": -1}, {"scale": float("inf")},
                       {"scale": 99}, {"display_id": ""}, {"name": 5}):
            base = {"display_id": "a", "x": 0, "y": 0, "width": 100, "height": 100,
                    "primary": True}
            base.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TopologyError):
                    Display(**base)

    def test_adjacent_displays_do_not_overlap(self):
        topo = DisplayTopology((
            Display("a", 0, 0, 100, 100, primary=True),
            Display("b", 100, 0, 100, 100),
        ))
        self.assertEqual(len(topo.displays), 2)


class GeometryTests(unittest.TestCase):
    def test_virtual_bounds_and_point_lookup(self):
        topo = dual()
        self.assertEqual(topo.virtual_bounds, Rect(0, 0, 4480, 1440))
        self.assertEqual(topo.display_for_point(10, 10).display_id, "left")
        self.assertEqual(topo.display_for_point(2000, 10).display_id, "right")
        self.assertIsNone(topo.display_for_point(-1, 10))
        self.assertIsNone(topo.display_for_point(0, 1440))

    def test_display_for_rect_uses_largest_area_and_primary_on_tie(self):
        topo = dual()
        self.assertEqual(topo.display_for_rect(Rect(1800, 100, 400, 100)).display_id, "right")
        # exactly half on each side -> tie resolves to the primary
        self.assertEqual(topo.display_for_rect(Rect(1820, 100, 200, 100)).display_id, "left")
        with self.assertRaises(TopologyError):
            topo.display_for_rect(Rect(-500, -500, 100, 100))

    def test_clamp_to_keeps_rect_inside_display(self):
        topo = dual()
        clipped = topo.clamp_to(Rect(-100, -100, 400, 300), "left")
        self.assertEqual(clipped, Rect(0, 0, 300, 200))
        moved = topo.clamp_to(Rect(6000, 10, 500, 400), "right")
        self.assertEqual(moved.x + moved.w, 1920 + 2560)
        outside = topo.clamp_to(Rect(9000, 10, 500, 400), "right")
        self.assertEqual(outside.x + outside.w, 1920 + 2560)
        self.assertGreaterEqual(outside.w, 1)

    def test_dpi_logical_and_physical_roundtrip(self):
        right = dual().get("right")
        self.assertEqual(right.logical_width, 1280)
        self.assertEqual(right.logical_height, 720)
        self.assertEqual(right.to_logical(1920 + 200, 300), (100.0, 150.0))
        self.assertEqual(right.to_physical(100.0, 150.0), (2120, 300))
        self.assertAlmostEqual(right.relative(1920, 0), (0.0, 0.0))
        with self.assertRaises(TopologyError):
            right.relative(0, 0)

    def test_translate_preserves_relative_position_and_scales(self):
        topo = dual()
        src = Rect(960, 540, 400, 300)
        moved = topo.translate(src, "left", "right")
        self.assertEqual(moved.w, 800)
        self.assertEqual(moved.h, 600)
        self.assertTrue(topo.get("right").intersects(moved))
        back = topo.translate(moved, "right", "left")
        self.assertEqual((back.w, back.h), (400, 300))

    def test_to_dict_roundtrip(self):
        topo = dual()
        payload = topo.to_dict()
        rebuilt = DisplayTopology.from_dicts(payload["displays"])
        self.assertEqual(rebuilt, topo)


class ParsingTests(unittest.TestCase):
    def test_from_dicts_aliases(self):
        topo = DisplayTopology.from_dicts([
            {"id": "m1", "left": 0, "top": 0, "w": 800, "h": 600, "dpi_scale": 1.5,
             "primary": True},
            {"display_id": "m2", "x": 800, "y": 0, "width": 800, "height": 600},
        ])
        self.assertEqual(topo.primary.logical_width, 533)
        self.assertEqual(topo.get("m2").scale, 1.0)

    def test_from_json_accepts_list_or_object(self):
        rows = [{"id": "a", "x": 0, "y": 0, "width": 100, "height": 100, "primary": True}]
        self.assertEqual(DisplayTopology.from_json(json.dumps(rows)).primary.display_id, "a")
        self.assertEqual(DisplayTopology.from_json(json.dumps({"displays": rows}))
                         .primary.display_id, "a")

    def test_from_json_fails_closed(self):
        for raw in ("{not json", json.dumps({"displays": []}), json.dumps({"nope": 1}),
                    json.dumps([1, 2])):
            with self.subTest(raw=raw):
                with self.assertRaises(TopologyError):
                    DisplayTopology.from_json(raw)


class DetectTests(unittest.TestCase):
    def test_env_json_wins(self):
        rows = [{"id": "env", "x": 0, "y": 0, "width": 100, "height": 100, "primary": True}]
        topo = detect_topology(probe=lambda: [], env={"SAVVY_DISPLAYS": json.dumps(rows)})
        self.assertEqual(topo.primary.display_id, "env")

    def test_probe_used_when_env_missing(self):
        rows = [{"id": "probe", "x": 0, "y": 0, "width": 100, "height": 100, "primary": True}]
        topo = detect_topology(probe=lambda: rows, env={})
        self.assertEqual(topo.primary.display_id, "probe")

    def test_missing_source_and_probe_failure_fail_closed(self):
        with self.assertRaises(TopologyError):
            detect_topology(env={})

        def boom():
            raise RuntimeError("no display server")

        with self.assertRaises(TopologyError):
            detect_topology(probe=boom, env={})
        with self.assertRaises(TopologyError):
            detect_topology(probe=lambda: "nope", env={})


if __name__ == "__main__":
    unittest.main()
