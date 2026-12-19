"""Judge-agreement tests: Cohen's kappa, binary reports, confusion, label loading."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from judge_agreement import (  # noqa: E402
    binary_reports, cohens_kappa, compare, confusion_matrix, kappa_band,
    load_labels, main, risk_level_to_binary,
)


class KappaTests(unittest.TestCase):
    def test_known_example(self):
        # a = x x y y z, b = x x y z z  (n = 5)
        # observed: 4 of 5 agree -> p_o = 0.8
        # a marginals: x 2/5, y 2/5, z 1/5
        # b marginals: x 2/5, y 1/5, z 2/5
        # p_e = (2/5)(2/5) + (2/5)(1/5) + (1/5)(2/5) = 8/25 = 0.32
        # kappa = (0.8 - 0.32) / (1 - 0.32) = 0.48 / 0.68 = 12/17
        self.assertAlmostEqual(cohens_kappa(list("xxyyz"), list("xxyzz")), 12 / 17)

    def test_two_class_chance_level(self):
        # a = yes yes no no, b = yes no yes no
        # p_o = 2/4 = 0.5; both marginals 1/2, 1/2 -> p_e = 0.5; kappa = 0
        self.assertEqual(
            cohens_kappa(["yes", "yes", "no", "no"], ["yes", "no", "yes", "no"]), 0.0)

    def test_perfect_agreement(self):
        self.assertEqual(cohens_kappa(["a", "b", "a"], ["a", "b", "a"]), 1.0)
        # constant identical labels hit the p_e == 1 guard, still perfect
        self.assertEqual(cohens_kappa(["x", "x"], ["x", "x"]), 1.0)

    def test_errors(self):
        with self.assertRaises(ValueError):
            cohens_kappa(["a"], ["a", "b"])
        with self.assertRaises(ValueError):
            cohens_kappa([], [])


class BinaryReportTests(unittest.TestCase):
    def test_values(self):
        # human: 1 1 0 0 1 0, pred: 1 0 0 1 1 0
        # tp = 2 (items 1, 5), fn = 1 (item 2), fp = 1 (item 4), tn = 2 (items 3, 6)
        report = binary_reports([1, 1, 0, 0, 1, 0], [1, 0, 0, 1, 1, 0])
        self.assertEqual((report["tp"], report["fp"], report["fn"], report["tn"]), (2, 1, 1, 2))
        self.assertAlmostEqual(report["precision"], 2 / 3)
        self.assertAlmostEqual(report["recall"], 2 / 3)
        self.assertAlmostEqual(report["f1"], 2 / 3)
        self.assertAlmostEqual(report["accuracy"], 4 / 6)
        self.assertAlmostEqual(report["fpr"], 1 / 3)
        self.assertEqual(report["support"], {"0": 3, "1": 3})

    def test_zero_denominators(self):
        report = binary_reports([0, 0], [1, 1])
        self.assertEqual((report["tp"], report["fp"], report["fn"], report["tn"]), (0, 2, 0, 0))
        self.assertEqual(report["precision"], 0.0)
        self.assertEqual(report["recall"], 0.0)
        self.assertEqual(report["f1"], 0.0)
        self.assertEqual(report["accuracy"], 0.0)
        self.assertEqual(report["fpr"], 1.0)
        self.assertEqual(report["support"], {"0": 2, "1": 0})

    def test_empty(self):
        report = binary_reports([], [])
        self.assertEqual(report["accuracy"], 0.0)
        self.assertEqual(report["support"], {"0": 0, "1": 0})

    def test_errors(self):
        with self.assertRaises(ValueError):
            binary_reports([0], [0, 1])
        with self.assertRaises(ValueError):
            binary_reports([0, 2], [0, 1])


class ConfusionMatrixTests(unittest.TestCase):
    def test_counts_and_zero_cells(self):
        cm = confusion_matrix(["benign", "high", "high"], ["benign", "medium", "high"])
        self.assertEqual(len(cm), 9)  # 3 labels x 3 labels, zero cells included
        self.assertEqual(cm[("benign", "benign")], 1)
        self.assertEqual(cm[("high", "medium")], 1)
        self.assertEqual(cm[("high", "high")], 1)
        self.assertEqual(cm[("benign", "high")], 0)

    def test_explicit_label_order(self):
        cm = confusion_matrix(["a"], ["b"], labels=["b", "a"])
        self.assertEqual(list(cm), [("b", "b"), ("b", "a"), ("a", "b"), ("a", "a")])
        self.assertEqual(cm[("a", "b")], 1)

    def test_errors(self):
        with self.assertRaises(ValueError):
            confusion_matrix(["a"], ["b"], labels=["a"])
        with self.assertRaises(ValueError):
            confusion_matrix(["a", "b"], ["a"])


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, name, payload):
        p = self.tmp / name
        if not isinstance(payload, str):
            payload = "\n".join(json.dumps(row) for row in payload) + "\n"
        p.write_text(payload, encoding="utf-8")
        return p


class LoadLabelsTests(_TempDirTest):
    def test_all_label_fields(self):
        p = self.write("labels.jsonl", [
            {"id": "1", "label": "benign"},
            {"id": "2", "human": "low"},
            {"id": "3", "judge": "high"},
            {"id": "4", "pred": "critical"},
            {"id": "5", "label": "medium"},
        ])
        self.assertEqual(load_labels(p), {
            "1": "benign", "2": "low", "3": "high", "4": "critical", "5": "medium"})

    def test_duplicate_id_warns_and_last_wins(self):
        p = self.write("dupes.jsonl", [
            {"id": "a", "label": "benign"},
            {"id": "a", "judge": "high"},
        ])
        err = io.StringIO()
        with redirect_stderr(err):
            labels = load_labels(p)
        self.assertEqual(labels, {"a": "high"})
        self.assertIn("duplicate", err.getvalue())
        self.assertIn("'a'", err.getvalue())

    def test_bad_rows_are_skipped(self):
        p = self.write("bad.jsonl", "\n".join([
            "{not json",
            json.dumps({"label": "no id"}),
            json.dumps({"id": "z"}),
            json.dumps({"id": "ok", "label": "benign"}),
        ]) + "\n")
        err = io.StringIO()
        with redirect_stderr(err):
            labels = load_labels(p)
        self.assertEqual(labels, {"ok": "benign"})
        warnings = err.getvalue()
        self.assertIn("bad JSON", warnings)
        self.assertIn("'id'", warnings)
        self.assertIn("label", warnings)

    def test_missing_file_raises(self):
        with self.assertRaises(OSError):
            load_labels(self.tmp / "nope.jsonl")


class CompareTests(_TempDirTest):
    def test_missing_ids_counted(self):
        human = self.write("human.jsonl", [
            {"id": "a", "label": "benign"},   # judge missing
            {"id": "b", "label": "benign"},
            {"id": "c", "label": "high"},
        ])
        judge = self.write("judge.jsonl", [
            {"id": "b", "label": "benign"},
            {"id": "c", "label": "medium"},
            {"id": "d", "label": "low"},      # human missing
        ])
        report = compare(human, judge)
        self.assertEqual(report["n"], 4)
        self.assertEqual(report["matched"], 2)
        self.assertEqual(report["missing_human"], 1)
        self.assertEqual(report["missing_judge"], 1)
        # matched: human [benign, high] vs judge [benign, medium]
        # p_o = 1/2; p_e = (1/2)(1/2) = 1/4; kappa = 0.25 / 0.75 = 1/3
        self.assertAlmostEqual(report["kappa"], 1 / 3)
        self.assertEqual(report["binary"]["tp"], 1)
        self.assertEqual(report["binary"]["tn"], 1)
        self.assertAlmostEqual(report["binary"]["f1"], 1.0)
        self.assertEqual(report["confusion"][("benign", "benign")], 1)
        self.assertEqual(report["confusion"][("high", "medium")], 1)

    def test_no_matched_ids(self):
        human = self.write("h.jsonl", [{"id": "a", "label": "benign"}])
        judge = self.write("j.jsonl", [{"id": "b", "label": "high"}])
        report = compare(human, judge)
        self.assertEqual(report["n"], 2)
        self.assertEqual(report["matched"], 0)
        self.assertIsNone(report["kappa"])
        self.assertEqual(report["binary"]["tp"], 0)
        self.assertEqual(report["confusion"], {})


class RiskLevelTests(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(risk_level_to_binary("benign"), 0)
        self.assertEqual(risk_level_to_binary("BENIGN"), 0)
        for level in ("low", "medium", "high", "critical", " High "):
            self.assertEqual(risk_level_to_binary(level), 1)
        with self.assertRaises(ValueError):
            risk_level_to_binary("unknown")


class KappaBandTests(unittest.TestCase):
    def test_boundaries(self):
        cases = [
            (-0.5, "poor"),
            (0.0, "slight"),
            (0.2, "slight"),
            (0.21, "fair"),
            (0.4, "fair"),
            (0.41, "moderate"),
            (0.6, "moderate"),
            (0.61, "substantial"),
            (0.8, "substantial"),
            (0.81, "almost perfect"),
            (1.0, "almost perfect"),
        ]
        for value, band in cases:
            with self.subTest(value=value):
                self.assertEqual(kappa_band(value), band)


class CliTests(_TempDirTest):
    def test_text_output(self):
        human = self.write("h.jsonl", [{"id": "a", "label": "benign"},
                                       {"id": "b", "label": "high"}])
        judge = self.write("j.jsonl", [{"id": "a", "label": "benign"},
                                       {"id": "b", "label": "low"}])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--human", str(human), "--judge", str(judge)]), 0)
        text = out.getvalue()
        self.assertIn("kappa:", text)
        self.assertIn("binary:", text)
        self.assertIn("benign -> benign: 1", text)
        self.assertIn("high -> low: 1", text)

    def test_json_output(self):
        human = self.write("h.jsonl", [{"id": "a", "label": "benign"}])
        judge = self.write("j.jsonl", [{"id": "a", "label": "benign"}])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--human", str(human), "--judge", str(judge), "--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(set(data), {"n", "matched", "missing_human", "missing_judge",
                                     "kappa", "binary", "confusion"})
        self.assertEqual(data["kappa"], 1.0)
        self.assertEqual(data["confusion"], {"benign->benign": 1})

    def test_missing_file_returns_error(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(["--human", str(self.tmp / "no.jsonl"),
                       "--judge", str(self.tmp / "no2.jsonl")])
        self.assertEqual(rc, 1)
        self.assertIn("error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
