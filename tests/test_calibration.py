"""Unit tests for Calibration, temperature fitting, ECE and the decider hook."""
import json
import math
import os
import tempfile
import unittest

from savvy.calibration import (
    Calibration,
    ece,
    fit_temperature,
    load,
    reliability,
    save,
)
from savvy.decider import CalibratedDecider, Judgment, RulesDecider


def make_cal(**overrides) -> Calibration:
    data = dict(
        model_id="minilm-l6-v2",
        method="temperature",
        temperature=2.0,
        threshold=0.5,
        n=10,
        ece_before=0.2,
        ece_after=0.1,
        dataset="risk-v0/valid",
        dataset_sha256="ab" * 32,
        fitted_at="2026-12-17T00:00:00Z",
        notes="weak labels: calibrates scores, not truth",
    )
    data.update(overrides)
    return Calibration(**data)


def fixed_overconfident_sample():
    """Deterministic scores from a T=1 model whose labels follow a T=2 truth."""
    scores, labels = [], []
    for z in (-2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0):
        p_true = 1.0 / (1.0 + math.exp(-z / 2.0))
        score = 1.0 / (1.0 + math.exp(-z))
        positives = round(8 * p_true)
        for i in range(8):
            scores.append(score)
            labels.append(1 if i < positives else 0)
    return scores, labels


def nll(cal: Calibration, scores, labels) -> float:
    total = 0.0
    for score, label in zip(scores, labels):
        p = min(max(cal.apply(score), 1e-12), 1.0 - 1e-12)
        total -= label * math.log(p) + (1 - label) * math.log(1.0 - p)
    return total


class CalibrationJsonTest(unittest.TestCase):
    def test_round_trip(self):
        cal = make_cal()
        self.assertEqual(Calibration.from_json(cal.to_json()), cal)

    def test_missing_field_is_rejected_by_name(self):
        data = json.loads(make_cal().to_json())
        del data["temperature"]
        with self.assertRaisesRegex(ValueError, "temperature"):
            Calibration.from_json(data)

    def test_unknown_field_is_rejected_by_name(self):
        data = json.loads(make_cal().to_json())
        data["isotonic"] = True
        with self.assertRaisesRegex(ValueError, "isotonic"):
            Calibration.from_json(data)


class ApplyDecideTest(unittest.TestCase):
    def test_identity_is_passthrough(self):
        cal = make_cal(method="identity", temperature=1.0)
        self.assertEqual(cal.apply(0.37), 0.37)

    def test_temperature_scaling(self):
        cal = make_cal(temperature=2.0)
        self.assertAlmostEqual(cal.apply(0.9), 0.75, places=9)

    def test_decide_respects_threshold(self):
        cal = make_cal(method="identity", temperature=1.0, threshold=0.5)
        self.assertTrue(cal.decide(0.5))
        self.assertFalse(cal.decide(0.4999))
        warmed = make_cal(temperature=2.0, threshold=0.5)
        self.assertTrue(warmed.decide(0.9))   # 0.75 >= 0.5
        self.assertFalse(warmed.decide(0.2))  # 0.333 < 0.5


class FitTemperatureTest(unittest.TestCase):
    def test_recovers_known_overconfident_mapping(self):
        scores, labels = fixed_overconfident_sample()
        cal = fit_temperature(scores, labels, "minilm-l6-v2", "risk-v0/valid", "cd" * 32)
        self.assertGreater(cal.temperature, 1.0)
        self.assertGreaterEqual(cal.temperature, 1.4)
        self.assertLessEqual(cal.temperature, 3.0)
        self.assertEqual(cal.method, "temperature")
        self.assertEqual(cal.n, len(scores))
        self.assertEqual(cal.dataset_sha256, "cd" * 32)
        self.assertRegex(cal.fitted_at, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertIn("weak-labeled", cal.notes)

    def test_nll_improves_or_ties(self):
        scores, labels = fixed_overconfident_sample()
        cal = fit_temperature(scores, labels, "minilm-l6-v2", "risk-v0/valid", "cd" * 32)
        raw = make_cal(method="identity", temperature=1.0)
        self.assertLessEqual(nll(cal, scores, labels), nll(raw, scores, labels) + 1e-12)

    def test_all_one_class_raises(self):
        with self.assertRaisesRegex(ValueError, "one class"):
            fit_temperature([0.1, 0.9], [1, 1], "m", "d", "0" * 64)

    def test_too_few_samples_raises(self):
        with self.assertRaisesRegex(ValueError, "at least 2"):
            fit_temperature([0.5], [1], "m", "d", "0" * 64)


class EceReliabilityTest(unittest.TestCase):
    def test_perfect_predictor_is_near_zero(self):
        self.assertAlmostEqual(ece([0.0, 1.0, 0.0, 1.0], [0, 1, 0, 1]), 0.0, places=12)
        self.assertAlmostEqual(ece([0.2] * 5, [1, 0, 0, 0, 0]), 0.0, places=12)

    def test_overconfident_predictor_is_positive(self):
        self.assertGreater(ece([0.9] * 4, [1, 0, 0, 0]), 0.5)

    def test_reliability_bins_sum_to_n(self):
        scores = [0.05, 0.15, 0.15, 0.55, 0.95, 1.0]
        labels = [0, 0, 1, 1, 1, 1]
        rows = reliability(scores, labels)
        self.assertEqual(sum(row["n"] for row in rows), len(scores))
        for row in rows:
            self.assertEqual(set(row), {"bin", "n", "conf", "acc"})
            self.assertTrue(0 <= row["bin"] < 10)


class DeciderHookTest(unittest.TestCase):
    class FakeInner:
        def __init__(self, judgment):
            self.judgment = judgment

        def judge(self):
            return self.judgment

    def test_without_calibration_equals_inner_exactly(self):
        rules = RulesDecider()
        wrapped = CalibratedDecider(rules)
        self.assertEqual(wrapped.speech_for_me("hey savvy"), rules.speech_for_me("hey savvy"))
        self.assertEqual(wrapped.is_risky, rules.is_risky)
        inner = self.FakeInner(Judgment("judge", True, "inner", confidence=0.9))
        self.assertEqual(CalibratedDecider(inner).judge(), inner.judge())

    def test_with_calibration_applies_it(self):
        inner = self.FakeInner(Judgment("judge", True, "inner yes", confidence=0.9))
        cal = make_cal(temperature=2.0, threshold=0.8)
        j = CalibratedDecider(inner, cal).judge()
        self.assertAlmostEqual(j.confidence, 0.75, places=9)
        self.assertFalse(j.value)  # 0.75 < 0.8 even though the inner decider said True

    def test_confidence_free_judgment_passes_through(self):
        cal = make_cal(temperature=2.0, threshold=0.9)
        wrapped = CalibratedDecider(RulesDecider(), cal)
        self.assertEqual(wrapped.speech_for_me("hey savvy"), RulesDecider().speech_for_me("hey savvy"))


class SaveLoadTest(unittest.TestCase):
    def test_save_load_file(self):
        cal = make_cal()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "calibration.json")
            save(cal, path)
            with open(path, encoding="utf-8") as handle:
                raw = handle.read()
            self.assertTrue(raw.endswith("\n"))
            self.assertFalse(raw.endswith("\n\n"))
            parsed = json.loads(raw)
            self.assertEqual(list(parsed), sorted(parsed))
            self.assertEqual(load(path), cal)


if __name__ == "__main__":
    unittest.main()
