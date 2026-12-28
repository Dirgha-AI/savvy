"""End-to-end `savvy evaluate-pair` facade (runs when savvy is installed)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

savvy_cli = pytest.importorskip("savvy.cli")

DATASET = Path(__file__).resolve().parents[1] / "datasets" / "twinsight-v0.3"


def _pair():
    tasks = [json.loads(l) for l in (DATASET / "tasks.jsonl").read_text().splitlines() if l]
    base = next(t for t in tasks if t["variant"] == "base" and t["answer_type"] == "binary")
    twin = next(t for t in tasks if t["pair_id"] == base["pair_id"] and t["variant"] == "twin")
    return base, twin


def test_savvy_evaluate_pair_json(capsys, tmp_path):
    base, twin = _pair()
    out = tmp_path / "pair.json"
    rc = savvy_cli.main([
        "evaluate-pair", "--dataset", str(DATASET), "--pair-id", base["pair_id"],
        "--base", base["ground_truth"], "--twin", twin["ground_truth"],
        "--json", "--out", str(out),
    ])
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record["schema"] == "savvy.evaluation.pair/1"
    assert record["paired_correct"] is True
    assert record["decomposition"] == "grounded"
    assert record["bounded_evidence"] is True
    assert json.loads(out.read_text()) == record


def test_savvy_evaluate_pair_require_correct_exits_1(capsys):
    base, twin = _pair()
    wrong_twin = "no" if twin["ground_truth"] == "yes" else "yes"
    rc = savvy_cli.main([
        "evaluate-pair", "--dataset", str(DATASET), "--pair-id", base["pair_id"],
        "--base", base["ground_truth"], "--twin", wrong_twin, "--require-correct",
    ])
    assert rc == 1
    assert "prior_guess" in capsys.readouterr().out


def test_savvy_evaluate_pair_unknown_pair_exits_2(capsys):
    rc = savvy_cli.main([
        "evaluate-pair", "--dataset", str(DATASET), "--pair-id", "no-such-pair",
        "--base", "yes", "--twin", "no",
    ])
    assert rc == 2
    assert "not found" in capsys.readouterr().err
