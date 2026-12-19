"""Offline unit tests for the pure functions in scripts/check_screenspot_split.py."""

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_screenspot_split as css  # noqa: E402


def _synth(n, prefix="i"):
    keys = [(f"{prefix}{i}", (0.1 * i, 0.0, 0.1 * i + 0.05, 0.5)) for i in range(n)]
    raws = [
        {"instruction": k[0], "key": list(k[1]), "index": i, "bbox_xyxy_norm": list(k[1])}
        for i, k in enumerate(keys)
    ]
    return keys, raws


class NormalizationTests(unittest.TestCase):
    def test_normalize_instruction(self):
        self.assertEqual(css.normalize_instruction("  close   this\twindow\n"), "close this window")
        # NFKC folds full-width space; runs collapse and strip
        self.assertEqual(css.normalize_instruction("cli\u00a0ck\u3000here"), "cli ck here")
        self.assertEqual(css.normalize_instruction(""), "")

    def test_normalize_bevaya_bbox_and_rounding(self):
        b = css.normalize_bevaya_bbox([
            0.9479166666666666, 0.14444444444444443,
            0.99375, 0.2074074074074074,
        ])
        self.assertEqual(css.round_bbox(b), (0.9479, 0.1444, 0.9938, 0.2074))

    def test_normalize_v2_bbox_matches_bevaya_for_known_row(self):
        # Row 0 of ScreenSpot-v2: pixel xywh [910, 78, 44, 34] on a 960x540 image.
        v2 = css.normalize_v2_bbox([910, 78, 44, 34], 960, 540)
        bevaya = css.normalize_bevaya_bbox([
            0.9479166666666666, 0.14444444444444443,
            0.99375, 0.2074074074074074,
        ])
        self.assertEqual(css.round_bbox(v2), css.round_bbox(bevaya))
        self.assertEqual(
            css.canonical_key("close this window", v2),
            css.canonical_key(" close  this window ", bevaya),
        )

    def test_normalize_v2_bbox_rejects_bad_dims(self):
        with self.assertRaises(ValueError):
            css.normalize_v2_bbox([1, 2, 3, 4], 0, 100)

    def test_hash_key_is_stable_and_rounding_tolerant(self):
        k1 = css.canonical_key("click ok", (0.1, 0.2, 0.3, 0.4))
        k2 = css.canonical_key("click  ok", (0.1000001, 0.2000001, 0.3, 0.4))
        self.assertEqual(css.hash_key(k1), css.hash_key(k2))
        k3 = css.canonical_key("click cancel", (0.1, 0.2, 0.3, 0.4))
        self.assertNotEqual(css.hash_key(k1), css.hash_key(k3))
        self.assertEqual(len(css.hash_key(k1)), 64)

    def test_bbox_iou(self):
        a = (0.0, 0.0, 1.0, 1.0)
        self.assertEqual(css.bbox_iou(a, a), 1.0)
        self.assertEqual(css.bbox_iou(a, (2.0, 2.0, 3.0, 3.0)), 0.0)
        self.assertAlmostEqual(css.bbox_iou((0, 0, 2, 2), (1, 1, 3, 3)), 1.0 / 7.0, places=9)


class CompareKeyListsTests(unittest.TestCase):
    def test_identical(self):
        keys, raws = _synth(3)
        out = css.compare_key_lists(keys, list(keys), raws, list(raws))
        self.assertEqual(out["multiset_exact_matched"], 3)
        self.assertEqual(out["unmatched_bevaya"], 0)
        self.assertEqual(out["unmatched_screenspot_v2"], 0)
        self.assertTrue(out["ordered_identical"])
        self.assertTrue(out["ordered_set_identical"])

    def test_identical_up_to_order(self):
        keys, raws = _synth(3)
        out = css.compare_key_lists(keys, keys[::-1], raws, None)
        self.assertEqual(out["multiset_exact_matched"], 3)
        self.assertFalse(out["ordered_identical"])
        self.assertFalse(out["ordered_set_identical"])

    def test_partial_overlap(self):
        b, _ = _synth(4, "shared")
        v, _ = _synth(4, "shared")
        v[3] = ("changed", (0.9, 0.9, 0.95, 0.95))
        out = css.compare_key_lists(b, v)
        self.assertEqual(out["multiset_exact_matched"], 3)
        self.assertEqual(out["unmatched_bevaya"], 1)
        self.assertEqual(out["unmatched_screenspot_v2"], 1)
        self.assertEqual(out["ordered_exact_match_count"], 3)
        self.assertFalse(out["ordered_identical"])

    def test_multiset_duplicates(self):
        key = ("same", (0.1, 0.1, 0.2, 0.2))
        out = css.compare_key_lists([key, key], [key])
        self.assertEqual(out["multiset_exact_matched"], 1)
        self.assertEqual(out["unmatched_bevaya"], 1)
        self.assertEqual(out["unmatched_screenspot_v2"], 0)

    def test_different(self):
        b, _ = _synth(2, "a")
        v, _ = _synth(2, "b")
        out = css.compare_key_lists(b, v)
        self.assertEqual(out["multiset_exact_matched"], 0)
        self.assertEqual(out["unmatched_bevaya"], 2)
        self.assertEqual(out["unmatched_screenspot_v2"], 2)


class ImageHeaderTests(unittest.TestCase):
    def test_parse_png_dimensions(self):
        head = (
            b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", 960, 540) + b"\x08\x02\x00\x00\x00"
        )
        self.assertEqual(css.parse_image_dimensions(head), (960, 540))
        self.assertIsNone(css.parse_image_dimensions(b"not an image"))

    def test_parse_jpeg_dimensions(self):
        # SOI, APP0-like segment, then SOF0 (0xFFC0) with height=540, width=960.
        app = b"\xff\xe0" + struct.pack(">H", 6) + b"abcd"
        sof = (
            b"\xff\xc0" + struct.pack(">H", 11) + b"\x08"
            + struct.pack(">HH", 540, 960) + b"\x03\x01\x22\x00"
        )
        self.assertEqual(css.parse_image_dimensions(b"\xff\xd8" + app + sof), (960, 540))
        self.assertIsNone(css.parse_image_dimensions(b"\xff\xd8" + app))


if __name__ == "__main__":
    unittest.main()
