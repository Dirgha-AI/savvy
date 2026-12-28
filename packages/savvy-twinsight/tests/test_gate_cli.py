"""Gate CLI exit codes: a passing run exits 0, a regressed run exits 1, and a
missing predictions file or baseline exits 2. The committed
``tests/fixtures/regressed`` fixture is the negative fixture CI runs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from twinsight.__main__ import main

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "regressed"
DATASET = FIXTURE / "dataset"


def _gate(tmp_path, monkeypatch, predictions, baseline=None, run_name="regressed-fixture"):
    monkeypatch.chdir(tmp_path)
    return main([
        "gate", "--run-name", run_name, "--dataset", str(DATASET),
        "--predictions", str(predictions), "--manifest", str(FIXTURE / "manifest.json"),
        "--baseline", str(baseline or FIXTURE / "baseline.json"),
    ])


def test_gate_cli_passes_on_good_predictions(tmp_path, monkeypatch):
    assert _gate(tmp_path, monkeypatch, FIXTURE / "good_predictions.jsonl") == 0
    verdict = json.loads((tmp_path / "reports" / "regressed-fixture" / "gate.json").read_text())
    assert verdict["status"] == "pass"
    assert verdict["counts"] == {"checks": 3, "failing": 0}


def test_gate_cli_fails_on_regressed_predictions(tmp_path, monkeypatch):
    assert _gate(tmp_path, monkeypatch, FIXTURE / "predictions.jsonl") == 1
    verdict = json.loads((tmp_path / "reports" / "regressed-fixture" / "gate.json").read_text())
    assert verdict["status"] == "fail"
    assert verdict["counts"]["failing"] == 2
    assert any(c["scope"] == "fixture_model/overall" for c in verdict["failing"])


def test_gate_cli_missing_predictions_exits_2(tmp_path, monkeypatch):
    assert _gate(tmp_path, monkeypatch, FIXTURE / "does-not-exist.jsonl") == 2


def test_gate_cli_requires_a_baseline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc = main(["gate", "--run-name", "x", "--dataset", str(DATASET),
               "--predictions", str(FIXTURE / "good_predictions.jsonl")])
    assert rc == 2


def test_negative_fixture_is_committed_and_fails():
    # The CI negative step depends on these files existing and failing closed.
    for name in ("predictions.jsonl", "good_predictions.jsonl", "baseline.json",
                 "manifest.json", "dataset/tasks.jsonl"):
        assert (FIXTURE / name).is_file(), name
    baseline = json.loads((FIXTURE / "baseline.json").read_text())
    assert baseline["models"]["fixture_model"]["pair_accuracy"] == 1.0
