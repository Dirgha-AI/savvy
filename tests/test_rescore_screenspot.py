"""Offline tests for ScreenSpot-Pro scoring and evidence export."""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "savvy_b03_rescore", ROOT / "scripts" / "rescore_screenspot.py",
)
assert SPEC is not None and SPEC.loader is not None
scorer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scorer)


def fixture() -> dict:
    """Synthetic, asymmetric geometry exercises both coordinate axes."""
    return {
        "receipt": {
            "samples": 2,
            "kind": "savvy-phase0-screenspot-pro",
            "model": "test-model",
            "prompt_mode": "savvy_structured_v1",
            "accuracy_xyxy": 0.5,
            "accuracy_xywh": 1.0,
            "by_group_box": "xyxy",
        },
        "rows": [
            {
                "group": "editor",
                "width": 3200,
                "height": 800,
                "bbox": [700, 200, 900, 600],
                "raw": json.dumps({"point": "[0.25, 0.5]"}),
            },
            {
                "group": "editor",
                "width": 64,
                "height": 32,
                "bbox": [2, 4, 12, 24],
                "raw": json.dumps({"point": "[0.5, 0.5]"}),
            },
        ],
    }


class ScoreRowsTests(unittest.TestCase):
    def setUp(self):
        self.rows = fixture()["rows"]

    def test_trained_point_uses_each_image_size_and_first_point_denominator(self):
        result = scorer.score_rows(self.rows, protocol="savvy-trained")
        self.assertEqual(result["n"], 2)
        self.assertEqual(result["strict_hits"], 1)
        self.assertEqual(result["strict_accuracy"], 0.5)
        self.assertEqual(result["parse_failures"], 0)
        self.assertEqual(result["strict_acc"], 0.5)
        self.assertEqual(result["by_group"]["editor"]["n"], 2)
        self.assertEqual(result["by_group"]["editor"]["strict_hits"], 1)
        self.assertIsNone(result["lenient_acc"])
        self.assertFalse(result["criterion_met"])

    def test_asymmetric_dimensions_are_not_reference_monitor_dimensions(self):
        row = {
            "image_size_px": [3200, 800],
            "bbox": [750, 350, 850, 450],
            "raw": '{"point_2d": [250, 500], "label": "target"}',
        }
        result = scorer.score_rows([row], protocol="qwen3-native")
        self.assertEqual(result["strict_hits"], 1)
        self.assertEqual(scorer._point_px(row["raw"], "qwen3-native", 3200, 800), [(800, 400)])

    def test_qwen_parser_is_the_same_as_modal_native_parser(self):
        from savvy.grounding_prompts import parse_native_point

        raw = 'thinking\n{"point_2d": [500, 250], "label": "target"}'
        parsed = scorer._protocol_candidates(raw, "qwen3-native")
        expected = parse_native_point(
            "Qwen/Qwen3-VL-4B-Instruct", raw, image_width=1000, image_height=1000,
        )
        self.assertEqual(parsed, [expected])

    def test_explicit_xyxy_differs_from_wrong_xywh(self):
        point = (350, 350)
        bbox = [100, 100, 300, 300]
        self.assertFalse(scorer.inside(point, bbox, 3200, 800))
        self.assertTrue(scorer.inside(point, bbox, 3200, 800, "xywh"))

    def test_point_on_xyxy_edge_is_inclusive(self):
        self.assertTrue(scorer.inside((900, 600), self.rows[0]["bbox"], 3200, 800))
        self.assertFalse(scorer.inside((900.01, 600), self.rows[0]["bbox"], 3200, 800))

    def test_normalized_bbox_requires_explicit_opt_in(self):
        row = {
            "width": 3200, "height": 800,
            "bbox": [0.25, 0.25, 0.5, 0.75], "raw": '{"x": 0.375, "y": 0.5}',
        }
        result = scorer.score_rows([row], normalized_bbox=True)
        self.assertEqual(result["strict_hits"], 1)
        self.assertTrue(result["bbox_normalized"])
        # Pro numeric coordinates remain pixels; this is deliberately not a hit.
        self.assertEqual(scorer.score_rows([row])["strict_hits"], 0)

    def test_missing_dimensions_fail_instead_of_using_1920_by_1080(self):
        row = {"bbox": [0, 0, 10, 10], "raw": '{"x": 0, "y": 0}'}
        with self.assertRaisesRegex(ValueError, "no default 1920x1080"):
            scorer.score_rows([row])
        self.assertEqual(
            scorer.score_rows([row], image_size=(640, 480))["strict_hits"], 1,
        )
        with self.assertRaisesRegex(ValueError, "two positive integers"):
            scorer.score_rows([row], image_size=[640, 480])

    def test_conflicting_dimension_override_and_invalid_geometry_fail(self):
        with self.assertRaisesRegex(ValueError, "cannot contradict"):
            scorer.score_rows(self.rows, image_size=(3200, 800))
        for box in ([900, 100, 700, 300], [100, 100, 700], None, [0, 0, float("inf"), 10]):
            with self.subTest(box=box), self.assertRaises(scorer.InputError):
                scorer.score_rows([{"width": 1000, "height": 1000, "bbox": box, "raw": ""}])
        with self.assertRaisesRegex(ValueError, "negative width"):
            scorer.score_rows([
                {"width": 1000, "height": 1000, "bbox": [1, 1, -2, 2], "raw": ""}
            ], bbox_mode="xywh")

    def test_zero_rows_and_unknown_protocol_are_errors_not_zero_scores(self):
        with self.assertRaisesRegex(ValueError, "contains no rows"):
            scorer.score_rows([])
        with self.assertRaisesRegex(ValueError, "protocol"):
            scorer.score_rows(self.rows, protocol="other")
        for threshold in (-0.1, 1.1, float("nan")):
            with self.subTest(threshold=threshold), self.assertRaises(scorer.InputError):
                scorer.score_rows(self.rows, criterion=threshold)

    def test_first_wrong_candidate_is_not_silently_repaired(self):
        rows = [{
            "image_size_px": [1000, 1000], "bbox": [800, 800, 900, 900],
            "raw": '[10, 10] then [850, 850]', "group": "a",
        }]
        strict = scorer.score_rows(rows)
        self.assertEqual(strict["strict_hits"], 0)
        self.assertIsNone(strict["lenient_acc"])
        lenient = scorer.score_rows(rows, lenient=True)
        self.assertEqual(lenient["strict_hits"], 0)
        self.assertEqual(lenient["lenient_hits"], 1)
        self.assertEqual(lenient["lenient_acc"], 1.0)
        self.assertFalse(lenient["criterion_met"])

    def test_parse_misses_and_invalid_protocol_replies_stay_in_denominator(self):
        row = {
            "width": 1000, "height": 1000,
            "bbox": [100, 100, 900, 900], "raw": None,
        }
        result = scorer.score_rows([row, copy.deepcopy(row)], protocol="savvy-trained")
        self.assertEqual((result["n"], result["no_candidate"], result["strict_hits"]), (2, 2, 0))
        for raw in ('{"point":"[1e999,0]"}', '{"point":"[0,0]"} trailing', '{"point":"[NaN,0]"}'):
            row["raw"] = raw
            self.assertEqual(scorer.score_rows([row], protocol="savvy-trained")["strict_hits"], 0)
        # Never feed a retained bbox into the point grammar as a lenient hit.
        row["raw"] = '{"bbox": [ ... ], "x": 100, "y": 100}'
        self.assertEqual(scorer.score_rows([row], protocol="savvy-trained")["parse_failures"], 1)


class FileAndCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.path = self.write_fixture()

    def tearDown(self):
        self.temp.cleanup()

    def write_fixture(self, directory=None, filename="predictions.json"):
        directory = directory or self.directory
        path = directory / filename
        path.write_text(json.dumps(fixture(), ensure_ascii=False), encoding="utf-8")
        return path

    def invoke(self, arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = scorer.main(arguments)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_rescore_stable_digest_and_recomputed_groups(self):
        report = scorer.rescore(self.path, protocol="savvy-trained")
        self.assertEqual(report["schema"], "savvy.screenspot-pro-score/v1")
        self.assertEqual(report["input_sha256"], __import__("hashlib").sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(report["recorded_acc_xywh"], 1.0)
        self.assertEqual(report["recorded_accuracy_xyxy"], 0.5)
        self.assertEqual(report["by_group"]["editor"]["strict_acc"], 0.5)
        self.assertTrue(report["groups_recomputed_from_rows"])
        with self.assertRaisesRegex(ValueError, "both width and height"):
            scorer.rescore(self.path, width=3200)

    def test_cli_gate_writes_new_report_and_returns_not_met(self):
        report_path = self.directory / "score.json"
        result, stdout, stderr = self.invoke([
            str(self.path), "--protocol", "savvy-trained", "--require-gate", "--out", str(report_path),
        ])
        self.assertEqual(result, 1)
        self.assertEqual((stdout, stderr), ("", ""))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertFalse(report["criterion_met"])
        self.assertEqual(report["strict_hits"], 1)
        self.assertNotIn("raw", report)
        result, _, stderr = self.invoke([
            str(self.path), "--protocol", "savvy-trained", "--out", str(report_path),
        ])
        self.assertEqual(result, 2)
        self.assertIn("File exists", stderr)

    def test_cli_met_threshold_and_normalized_geometry(self):
        report_path = self.directory / "normalized.json"
        data = fixture()
        data["receipt"]["samples"] = 1
        data["rows"] = [{
            "group": "äpp", "width": 3200, "height": 800,
            "bbox": [0.25, 0.25, 0.5, 0.75], "raw": '{"x": 0.375, "y": 0.5}',
        }]
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        code, stdout, stderr = self.invoke([
            str(self.path), "--normalized-bbox", "--require-gate", "--out", str(report_path),
        ])
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual((report["strict_hits"], report["n"]), (1, 1))
        self.assertTrue(report["criterion_met"])
        self.assertTrue(report["bbox_normalized"])

    def test_cli_rejects_bad_input_without_replacing_unrelated_file(self):
        report_path = self.directory / "existing.json"
        report_path.write_text("keep me", encoding="utf-8")
        self.path.write_text('{"rows": []}', encoding="utf-8")
        code, stdout, stderr = self.invoke([str(self.path), "--out", str(report_path)])
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("contains no rows", stderr)
        self.assertEqual(report_path.read_text(encoding="utf-8"), "keep me")

    def test_cli_rejects_malformed_json_nonfinite_and_missing_manifest_members(self):
        self.path.write_text('{"rows": [NaN]}', encoding="utf-8")
        code, _, stderr = self.invoke([str(self.path)])
        self.assertEqual(code, 2)
        self.assertIn("finite", stderr)
        data = fixture()
        data["receipt"]["samples"] = 3
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "retained row count"):
            scorer.rescore(self.path, protocol="savvy-trained")

    def test_retained_full_pro_receipt_audits_unmet_criterion_without_inventing_rows(self):
        source = ROOT / "modal" / "receipts" / "phase1-adapter-pro-full-8mp-2026-12-18.json"
        report = scorer.rescore(source)
        self.assertEqual(report["n"], 1581)
        self.assertEqual(report["strict_hits"], 793)
        self.assertAlmostEqual(report["strict_accuracy"], 793 / 1581)
        self.assertEqual(report["recorded_accuracy_xyxy"], 0.5016)
        self.assertEqual(report["criterion"], 0.55)
        self.assertFalse(report["criterion_met"])
        self.assertFalse(report["full_split_membership_verified"])
        self.assertFalse(report["groups_recomputed_from_rows"])
        self.assertEqual(report["accuracy_mode"], "recorded-aggregate-not-row-recomputed")
        report_path = self.directory / "actual-pro-audit.json"
        code, _, stderr = self.invoke([
            str(source), "--require-gate", "--out", str(report_path),
        ])
        self.assertEqual((code, stderr), (1, ""))
        self.assertEqual(json.loads(report_path.read_text(encoding="utf-8")), report)

    def test_predictions_alias_and_height_width_validations(self):
        data = fixture()
        data["predictions"] = data.pop("rows")
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(scorer.rescore(self.path, protocol="savvy-trained")["n"], 2)
        data = fixture()
        data["rows"][0].pop("height")
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "both image width and height"):
            scorer.rescore(self.path)


if __name__ == "__main__":
    unittest.main()
