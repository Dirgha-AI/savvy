"""Offline tests for savvy.grounding_eval (stdlib only, no network/GPU)."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import cli, grounding_eval as ge  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "grounding" / "synthetic.jsonl"
PRO_FIXTURE = ROOT / "tests" / "fixtures" / "grounding" / "screenspot_pro_sample.json"


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ge.main(argv)
    return code, out.getvalue(), err.getvalue()


def _row(**overrides):
    row = {"instruction": "click ok", "image_size": [1000, 1000],
           "bbox": [100, 100, 200, 200], "platform": "linux",
           "response": '{"x": 0.15, "y": 0.15}'}
    row.update(overrides)
    return row


class CandidateParsingTests(unittest.TestCase):
    def test_json_xy_pair(self):
        self.assertEqual(ge.parse_candidates('{"x": 0.25, "y": 0.5}'), [(0.25, 0.5)])

    def test_multiple_json_candidates_in_order(self):
        raw = '{"x": 0.1, "y": 0.1} or {"x": 0.5, "y": 0.5}'
        self.assertEqual(ge.parse_candidates(raw), [(0.1, 0.1), (0.5, 0.5)])

    def test_number_pair_fallback(self):
        self.assertEqual(ge.parse_candidates("Click at (950, 730)."), [(950.0, 730.0)])

    def test_empty_or_no_numbers_has_no_candidates(self):
        self.assertEqual(ge.parse_candidates(""), [])
        self.assertEqual(ge.parse_candidates("I cannot find the target."), [])


class NormalisationTests(unittest.TestCase):
    def test_auto_spaces(self):
        self.assertEqual(ge.normalise_point((0.5, 0.25), 1920, 1080), (960, 270))
        self.assertEqual(ge.normalise_point((900, 450), 800, 600), (720.0, 270.0))
        self.assertEqual(ge.normalise_point((1500, 900), 1920, 1080), (1500, 900))

    def test_explicit_0_1000_and_ui_tars_hint(self):
        self.assertEqual(ge.normalise_point((500, 500), 1920, 1080, coord_space="0-1000"),
                         (960.0, 540.0))
        raw = "click(start_box='<|box_start|>(500,250)<|box_end|>')"
        self.assertEqual(ge.normalise_point((500, 250), 800, 600, raw=raw), (400.0, 150.0))

    def test_explicit_ranges_fail_closed(self):
        self.assertIsNone(ge.normalise_point((1.5, 0.5), 100, 100, coord_space="0-1"))
        self.assertIsNone(ge.normalise_point((1200, 500), 100, 100, coord_space="0-1000"))
        self.assertIsNone(ge.normalise_point((-1, 5), 100, 100, coord_space="pixel"))
        with self.assertRaises(ValueError):
            ge.normalise_point((1, 1), 10, 10, coord_space="percent")


class BboxModeTests(unittest.TestCase):
    def test_xyxy_inclusive(self):
        self.assertTrue(ge.point_in_bbox((150, 150), [100, 100, 200, 200], "xyxy"))
        self.assertTrue(ge.point_in_bbox((100, 200), [100, 100, 200, 200], "xyxy"))
        self.assertFalse(ge.point_in_bbox((250, 150), [100, 100, 200, 200], "xyxy"))

    def test_xywh(self):
        self.assertTrue(ge.point_in_bbox((950, 730), [900, 700, 100, 60], "xywh"))
        self.assertFalse(ge.point_in_bbox((1050, 730), [900, 700, 100, 60], "xywh"))

    def test_normalised_bbox_scales(self):
        self.assertTrue(ge.point_in_bbox((525, 525), [0.5, 0.5, 0.6, 0.6],
                                         "xyxy", 1000, 1000))

    def test_bad_mode_and_bbox(self):
        with self.assertRaises(ValueError):
            ge.point_in_bbox((1, 1), [0, 0, 2, 2], "cxcywh")
        with self.assertRaises(ge.EvalError):
            ge.score_row(_row(bbox=None))


class StrictLenientTests(unittest.TestCase):
    def test_strict_first_candidate_lenient_any(self):
        rec = ge.score_row(_row(
            response='{"x": 0.9, "y": 0.9} or {"x": 0.15, "y": 0.15}'))
        self.assertFalse(rec["strict_hit"])
        self.assertTrue(rec["lenient_hit"])
        self.assertEqual(rec["candidate_count"], 2)
        rec = ge.score_row(_row())
        self.assertTrue(rec["strict_hit"])
        self.assertTrue(rec["lenient_hit"])

    def test_parse_failure_is_a_miss(self):
        rec = ge.score_row(_row(response="no point here"))
        self.assertTrue(rec["parse_failed"])
        self.assertFalse(rec["strict_hit"])
        self.assertFalse(rec["lenient_hit"])

    def test_xywh_scoring(self):
        rec = ge.score_row(_row(bbox=[900, 700, 100, 60], response='{"x": 950, "y": 730}'),
                           box_mode="xywh")
        self.assertTrue(rec["strict_hit"])
        with self.assertRaises(ge.EvalError):
            ge.score_row(_row(bbox=[900, 700, 100, 60]), box_mode="xyxy")


class ValidationTests(unittest.TestCase):
    def test_bad_rows_are_skipped_with_reasons(self):
        rows = [_row(), _row(bbox=None), _row(bbox=[1, 2, 3]),
                _row(bbox=[1, 2, "x", 4]), _row(image_size=[0, 100]),
                _row(image_size=[100, 100, 100]), _row(response=123),
                _row(coord_space="percent"),
                {"image_size": [100, 100], "bbox": [0, 0, 10, 10], "response": "{}"}]
        result = ge.evaluate_rows(rows)
        self.assertEqual(result["rows"], 1)
        self.assertEqual(result["skipped_rows"], 8)
        self.assertTrue(all(s["reason"] for s in result["skipped"]))

    def test_all_bad_rows_fail_closed(self):
        with self.assertRaises(ge.EvalError):
            ge.evaluate_rows([{"instruction": "x"}])
        with self.assertRaises(ge.EvalError):
            ge.evaluate_rows({"rows": []})

    def test_bad_arguments_fail_closed(self):
        for kwargs in ({"threshold": 1.5}, {"metric": "median"},
                       {"box_mode": "cxcywh"}, {"coord_space": "percent"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ge.EvalError):
                    ge.evaluate_rows([_row()], **kwargs)


class ThresholdGateTests(unittest.TestCase):
    def test_fixture_strict_fails_default_threshold(self):
        result = ge.evaluate_file(FIXTURE)
        self.assertEqual(result["strict_accuracy"], 0.5)
        self.assertFalse(result["gate"]["passed"])
        self.assertEqual(result["gate"]["reason"], "below_threshold")

    def test_threshold_pass_and_lenient_pass(self):
        self.assertTrue(ge.evaluate_file(FIXTURE, threshold=0.5)["gate"]["passed"])
        lenient = ge.evaluate_file(FIXTURE, metric="lenient")
        self.assertEqual(lenient["lenient_accuracy"], 0.625)
        self.assertTrue(lenient["gate"]["passed"])

    def test_gate_note_is_a_yardstick_disclaimer(self):
        result = ge.evaluate_file(FIXTURE)
        note = result["gate"]["note"]
        self.assertIn("yardstick", note)
        self.assertIn("not a claim", note)
        self.assertEqual(result["gate_note"], note)

    def test_fail_on_skipped_fails_gate(self):
        result = ge.evaluate_rows([_row(), _row(bbox=None)], threshold=0.0,
                                  fail_on_skipped=True)
        self.assertFalse(result["gate"]["passed"])
        self.assertEqual(result["gate"]["reason"], "skipped_rows")


class FixtureScoreTests(unittest.TestCase):
    def test_synthetic_fixture_scores(self):
        result = ge.evaluate_file(FIXTURE, include_rows=True)
        self.assertEqual((result["rows"], result["skipped_rows"]), (8, 0))
        self.assertEqual((result["strict_hits"], result["lenient_hits"]), (4, 5))
        self.assertEqual(result["parse_failures"], 1)
        self.assertEqual(len(result["results"]), 8)
        by = result["by_platform"]
        self.assertEqual((by["linux"]["strict_hits"], by["linux"]["rows"]), (3, 3))
        self.assertEqual((by["macos"]["strict_hits"], by["macos"]["rows"]), (1, 2))
        self.assertEqual((by["windows"]["lenient_hits"], by["windows"]["rows"]), (1, 2))
        self.assertEqual((by["android"]["strict_hits"], by["android"]["rows"]), (0, 1))
        self.assertEqual(len(result["input_sha256"]), 64)

    def test_screenspot_pro_schema_file(self):
        result = ge.evaluate_screenspot_pro(PRO_FIXTURE)
        self.assertEqual((result["rows"], result["strict_hits"]), (2, 1))
        self.assertEqual(result["source"], "screenspot-pro")
        self.assertIn("gnome", result["by_platform"])
        self.assertIn("vscode", result["by_platform"])

    def test_malformed_files_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (("bad.json", "{not json"),
                               ("bad.jsonl", '{"instruction": "x"}\nnot json\n'),
                               ("empty.jsonl", "\n\n")):
                path = Path(tmp) / name
                path.write_text(text, encoding="utf-8")
                with self.subTest(name=name):
                    with self.assertRaises(ge.EvalError):
                        ge.evaluate_file(path)


class CliTests(unittest.TestCase):
    def test_json_output_and_failing_exit_code(self):
        code, out, _ = _run(["--dataset", str(FIXTURE), "--json"])
        self.assertEqual(code, 1)
        result = json.loads(out)
        self.assertFalse(result["gate"]["passed"])
        self.assertIn("yardstick", result["gate"]["note"])
        self.assertEqual(result["rows"], 8)

    def test_threshold_override_passes(self):
        self.assertEqual(_run(["--dataset", str(FIXTURE), "--threshold", "0.5"])[0], 0)
        self.assertEqual(_run(["--dataset", str(FIXTURE), "--metric", "lenient"])[0], 0)

    def test_dry_run_text_and_json(self):
        code, out, _ = _run(["--dataset", str(FIXTURE), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("no score computed", out)
        self.assertIn("yardstick", out)
        code, out, _ = _run(["--dataset", str(FIXTURE), "--dry-run", "--json"])
        plan = json.loads(out)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["rows"], 8)

    def test_cli_flag_errors_and_invalid_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps([{"instruction": "x"}]), encoding="utf-8")
            code, _, err = _run(["--dataset", str(bad)])
            self.assertEqual(code, 2)
            self.assertIn("no valid rows", err)
        code, _, err = _run(["--dataset", "/no/such/file.json"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_rows_and_screenspot_pro_flags(self):
        code, out, _ = _run(["--dataset", str(FIXTURE), "--rows", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(len(json.loads(out)["results"]), 8)
        code, out, _ = _run(["--screenspot-pro", str(PRO_FIXTURE),
                             "--threshold", "0.5", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["source"], "screenspot-pro")

    def test_fail_on_skipped_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mixed.jsonl"
            path.write_text(json.dumps(_row()) + "\n" + json.dumps(_row(bbox=None)) + "\n",
                            encoding="utf-8")
            code, out, _ = _run(["--dataset", str(path), "--fail-on-skipped",
                                 "--threshold", "0.0", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["gate"]["reason"], "skipped_rows")

    def test_registered_under_savvy_cli(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["grounding-eval", "--dataset", str(FIXTURE), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())


if __name__ == "__main__":
    unittest.main()
