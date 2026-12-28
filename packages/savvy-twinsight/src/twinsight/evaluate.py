"""Single counterfactual pair evaluation.

Backs the ``savvy evaluate-pair`` facade: given a dataset directory, a
``pair_id`` and the model's answers for the base and twin frames, score both
frames against the pack's ground truth and emit one bounded-evidence record.
An item counts only when both frames are answered correctly; the
decomposition names which failure mode a miss falls into.
"""
from __future__ import annotations

import json
from pathlib import Path

from .gate import dataset_digest
from .score.metrics import is_correct

SCHEMA = "savvy.evaluation.pair/1"
DECOMPOSITION = {
    (True, True): "grounded",
    (True, False): "prior_guess",
    (False, True): "anti_prior",
    (False, False): "blind_fail",
}


def load_tasks(dataset_dir: Path) -> list[dict]:
    path = Path(dataset_dir) / "tasks.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def evaluate_pair(dataset_dir: Path, pair_id: str, base_answer: str,
                  twin_answer: str) -> dict:
    root = Path(dataset_dir)
    tasks = load_tasks(root)
    rows = {t["variant"]: t for t in tasks if t.get("pair_id") == pair_id}
    if "base" not in rows or "twin" not in rows:
        raise ValueError(f"pair_id {pair_id!r} not found in {root} (expected base and twin rows)")
    base_row, twin_row = rows["base"], rows["twin"]
    base_ok = is_correct(base_answer, base_row["ground_truth"], base_row["answer_type"])
    twin_ok = is_correct(twin_answer, twin_row["ground_truth"], twin_row["answer_type"])
    meta_path = root / "dataset.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    return {
        "schema": SCHEMA,
        "kind": "PAIR_EVALUATION",
        "pair_id": pair_id,
        "property": base_row["property"],
        "answer_type": base_row["answer_type"],
        "instruction": base_row.get("instruction"),
        "base": {"answer": base_answer, "ground_truth": base_row["ground_truth"],
                 "correct": base_ok},
        "twin": {"answer": twin_answer, "ground_truth": twin_row["ground_truth"],
                 "correct": twin_ok},
        "paired_correct": base_ok and twin_ok,
        "decomposition": DECOMPOSITION[(base_ok, twin_ok)],
        "dataset": {"name": meta.get("name") or root.name,
                    "digest": dataset_digest(root)},
        "bounded_evidence": True,
    }
