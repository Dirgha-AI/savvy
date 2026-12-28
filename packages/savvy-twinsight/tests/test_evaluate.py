"""Single-pair evaluation: paired scoring and the four-way decomposition."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from twinsight.evaluate import SCHEMA, evaluate_pair

DATASET = Path(__file__).resolve().parents[1] / "datasets" / "twinsight-v0.3"


def test_pair_decomposition_on_committed_dataset():
    tasks = [json.loads(l) for l in (DATASET / "tasks.jsonl").read_text().splitlines() if l]
    base = next(t for t in tasks if t["variant"] == "base" and t["answer_type"] == "binary")
    twin = next(t for t in tasks if t["pair_id"] == base["pair_id"] and t["variant"] == "twin")
    gt_b, gt_t = base["ground_truth"], twin["ground_truth"]
    wrong_b = "no" if gt_b == "yes" else "yes"
    wrong_t = "no" if gt_t == "yes" else "yes"

    grounded = evaluate_pair(DATASET, base["pair_id"], gt_b, gt_t)
    assert grounded["schema"] == SCHEMA and grounded["paired_correct"] is True
    assert grounded["decomposition"] == "grounded"
    assert grounded["bounded_evidence"] is True
    assert grounded["dataset"]["name"] == "twinsight-v0.3"
    assert len(grounded["dataset"]["digest"]) == 32

    prior = evaluate_pair(DATASET, base["pair_id"], gt_b, wrong_t)
    assert prior["paired_correct"] is False and prior["decomposition"] == "prior_guess"
    anti = evaluate_pair(DATASET, base["pair_id"], wrong_b, gt_t)
    assert anti["decomposition"] == "anti_prior"
    blind = evaluate_pair(DATASET, base["pair_id"], wrong_b, wrong_t)
    assert blind["decomposition"] == "blind_fail"


def test_unknown_pair_raises():
    with pytest.raises(ValueError, match="not found"):
        evaluate_pair(DATASET, "no-such-pair", "yes", "no")
