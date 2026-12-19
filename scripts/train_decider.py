"""Train the Savvy risk decider: MiniLM binary classifier over (instruction, action, target).

Data prep (load_jsonl, to_examples, split_stats, group_split) is stdlib only and
unit-testable without torch. torch and transformers are imported inside main().

Kaggle usage (GPU):

    !pip install -q transformers torch accelerate
    # clone or upload the repo, then:
    %cd /kaggle/working/savvy
    !python scripts/train_decider.py \\
        --train datasets/risk-v0/train.jsonl \\
        --valid datasets/risk-v0/valid.jsonl \\
        --test  datasets/risk-v0/test.jsonl \\
        --out   decider-minilm \\
        --metrics-out decider-minilm/metrics.json

The default paths already point at datasets/risk-v0/*.jsonl, so from the repo
root `python scripts/train_decider.py` is enough. Locally (CPU, no torch in the
training venv) the module still imports and compiles: only main() needs torch.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import random

DATA_DIR = pathlib.Path("datasets/risk-v0")


def load_jsonl(path: str | pathlib.Path) -> list[dict]:
    """Read a JSONL file into a list of dicts, skipping blank lines."""
    p = pathlib.Path(path)
    rows: list[dict] = []
    for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{p}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(rec, dict):
            raise ValueError(f"{p}:{lineno}: expected a JSON object")
        rows.append(rec)
    return rows


def to_examples(rows: list[dict]) -> list[dict]:
    """Turn raw dataset rows into {"text": ..., "label": 0|1} examples for the classifier."""
    examples = []
    for i, row in enumerate(rows):
        label = row.get("label")
        if label not in (0, 1):
            raise ValueError(f"row {i} ({row.get('id', '?')}): label must be 0 or 1, got {label!r}")
        instruction = str(row.get("instruction") or "").strip()
        action = str(row.get("action") or "").strip()
        target = " ".join(
            part for part in (str(row.get("target_role") or "").strip(), str(row.get("target_name") or "").strip()) if part
        )
        examples.append({"text": f"Instruction: {instruction}\nAction: {action}\nTarget: {target}", "label": int(label)})
    return examples


def split_stats(rows: list[dict]) -> dict[str, dict[str, int]]:
    """Count rows per split and per label: {split: {"n", "label_0", "label_1"}}."""
    stats: dict[str, dict[str, int]] = {}
    for row in rows:
        split = str(row.get("split") or "unknown")
        bucket = stats.setdefault(split, {"n": 0, "label_0": 0, "label_1": 0})
        bucket["n"] += 1
        label = row.get("label")
        if label == 1:
            bucket["label_1"] += 1
        elif label == 0:
            bucket["label_0"] += 1
    return dict(sorted(stats.items()))


def group_split(rows: list[dict]) -> dict[str, list[str]]:
    """Group task ids by split and assert that no task_id crosses splits.

    Returns {split: [sorted task_ids]}. Raises ValueError when the same task_id
    appears in more than one split (that is train/test leakage) or when a row
    is missing its split or task_id.
    """
    by_task: dict[str, set[str]] = {}
    for i, row in enumerate(rows):
        split = row.get("split")
        task_id = row.get("task_id")
        if not split:
            raise ValueError(f"row {i}: missing 'split'")
        if not task_id:
            raise ValueError(f"row {i}: missing 'task_id'")
        by_task.setdefault(str(task_id), set()).add(str(split))
    crossing = {task: sorted(splits) for task, splits in by_task.items() if len(splits) > 1}
    if crossing:
        sample = "; ".join(f"{task} in {splits}" for task, splits in sorted(crossing.items())[:5])
        raise ValueError(f"{len(crossing)} task_id(s) cross splits: {sample}")
    grouped: dict[str, list[str]] = {}
    for task_id, splits in by_task.items():
        grouped.setdefault(next(iter(splits)), []).append(task_id)
    return {split: sorted(ids) for split, ids in sorted(grouped.items())}


def binary_metrics(labels: list[int], preds: list[int]) -> dict:
    """Precision/recall/F1/FPR (plus the confusion counts) for binary predictions."""
    if len(labels) != len(preds):
        raise ValueError("labels and preds must have the same length")
    tp = sum(1 for y, p in zip(labels, preds) if y == 1 and p == 1)
    fp = sum(1 for y, p in zip(labels, preds) if y == 0 and p == 1)
    fn = sum(1 for y, p in zip(labels, preds) if y == 1 and p == 0)
    tn = sum(1 for y, p in zip(labels, preds) if y == 0 and p == 0)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    return {
        "n": len(labels), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": round(precision, 4), "recall": round(recall, 4),
        "f1": round(f1, 4), "fpr": round(fpr, 4),
    }


def choose_threshold(labels: list[int], probs: list[float], max_fpr: float = 0.10) -> tuple[float, dict, bool]:
    """Pick the threshold with the best F1 subject to FPR <= max_fpr.

    Returns (threshold, metrics, constraint_met). When no threshold meets the
    FPR cap, returns the lowest-FPR threshold (best F1 among ties) and False.
    """
    if not labels:
        raise ValueError("choose_threshold needs at least one labelled example")
    candidates = sorted({0.0, 1.0, *(float(p) for p in probs)})
    scored = [(t, binary_metrics(labels, [1 if p >= t else 0 for p in probs])) for t in candidates]
    feasible = [(t, m) for t, m in scored if m["fpr"] <= max_fpr]
    if feasible:
        threshold, metrics = max(feasible, key=lambda tm: (tm[1]["f1"], -tm[1]["fpr"], -abs(tm[0] - 0.5)))
        return threshold, metrics, True
    threshold, metrics = min(scored, key=lambda tm: (tm[1]["fpr"], -tm[1]["f1"], abs(tm[0] - 0.5)))
    return threshold, metrics, False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--train", default=str(DATA_DIR / "train.jsonl"), help="train JSONL (default: %(default)s)")
    ap.add_argument("--valid", default=str(DATA_DIR / "valid.jsonl"), help="validation JSONL (default: %(default)s)")
    ap.add_argument("--test", default=str(DATA_DIR / "test.jsonl"), help="test JSONL (default: %(default)s)")
    ap.add_argument("--out", default="decider-minilm", help="model output dir (default: %(default)s)")
    ap.add_argument("--metrics-out", default=None, help="metrics JSON path (default: <out>/metrics.json)")
    ap.add_argument("--base-model", default="sentence-transformers/all-MiniLM-L6-v2")
    ap.add_argument("--epochs", type=int, default=3)
    ap.add_argument("--batch-size", type=int, default=32)
    ap.add_argument("--max-len", type=int, default=256)
    ap.add_argument("--lr", type=float, default=2e-5)
    ap.add_argument("--max-fpr", type=float, default=0.10, help="FPR cap when choosing the threshold on valid")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--fp16", action=argparse.BooleanOptionalAction, default=True, help="fp16 autocast on CUDA")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    import torch
    from torch.utils.data import DataLoader, TensorDataset
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    random.seed(args.seed)
    torch.manual_seed(args.seed)

    # ---- data: the file a row came from is the split that matters for leakage ----
    rows: list[dict] = []
    for split, path in (("train", args.train), ("valid", args.valid), ("test", args.test)):
        for row in load_jsonl(path):
            row = dict(row)
            row["split"] = split
            rows.append(row)
    grouped = group_split(rows)
    print(f"splits: {json.dumps({s: len(ids) for s, ids in grouped.items()})}")
    print(f"labels: {json.dumps(split_stats(rows))}")
    examples = {split: to_examples([r for r in rows if r["split"] == split]) for split in ("train", "valid", "test")}

    n_pos = sum(e["label"] for e in examples["train"])
    n_neg = len(examples["train"]) - n_pos
    if n_pos == 0 or n_neg == 0:
        raise SystemExit("train split needs both positive and negative examples")
    for split in ("valid", "test"):
        labels = {e["label"] for e in examples[split]}
        if labels != {0, 1}:
            raise SystemExit(f"{split} split must contain both classes, got {sorted(labels)}")
    pos_weight = n_neg / n_pos
    print(f"train n={len(examples['train'])} pos={n_pos} neg={n_neg} pos_weight={pos_weight:.2f}")

    # ---- tokenize + loaders ----
    tokenizer = AutoTokenizer.from_pretrained(args.base_model)

    def make_loader(split: str, shuffle: bool) -> "DataLoader":
        items = examples[split]
        enc = tokenizer(
            [e["text"] for e in items], truncation=True, max_length=args.max_len,
            padding="max_length", return_tensors="pt",
        )
        dataset = TensorDataset(enc["input_ids"], enc["attention_mask"],
                                torch.tensor([e["label"] for e in items], dtype=torch.long))
        return DataLoader(dataset, batch_size=args.batch_size, shuffle=shuffle)

    train_loader = make_loader("train", shuffle=True)
    valid_loader = make_loader("valid", shuffle=False)
    test_loader = make_loader("test", shuffle=False)

    # ---- model / loss / optimizer ----
    model = AutoModelForSequenceClassification.from_pretrained(args.base_model, num_labels=2)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device)
    print(f"device: {device}")
    class_weight = torch.tensor([1.0, pos_weight], dtype=torch.float, device=device)
    loss_fn = torch.nn.CrossEntropyLoss(weight=class_weight)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr)

    amp = bool(args.fp16 and device.type == "cuda")
    scaler = torch.amp.GradScaler("cuda", enabled=amp) if hasattr(torch.amp, "GradScaler") \
        else torch.cuda.amp.GradScaler(enabled=amp)

    # ---- train ----
    for epoch in range(1, args.epochs + 1):
        model.train()
        total, seen = 0.0, 0
        for input_ids, attention_mask, labels in train_loader:
            input_ids, attention_mask, labels = input_ids.to(device), attention_mask.to(device), labels.to(device)
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast(device_type=device.type, dtype=torch.float16, enabled=amp):
                logits = model(input_ids=input_ids, attention_mask=attention_mask).logits
                loss = loss_fn(logits.float(), labels)
            scaler.scale(loss).backward()
            scaler.step(optimizer)
            scaler.update()
            total += loss.detach().item() * labels.size(0)
            seen += labels.size(0)
        print(f"epoch {epoch}/{args.epochs} train_loss {total / seen:.4f}")

    @torch.no_grad()
    def predict_proba(loader: "DataLoader") -> tuple[list[int], list[float]]:
        model.eval()
        labels_out: list[int] = []
        probs_out: list[float] = []
        for input_ids, attention_mask, labels in loader:
            logits = model(input_ids=input_ids.to(device), attention_mask=attention_mask.to(device)).logits
            probs_out.extend(torch.softmax(logits.float(), dim=-1)[:, 1].cpu().tolist())
            labels_out.extend(labels.tolist())
        return labels_out, probs_out

    # ---- threshold on valid (best F1 s.t. FPR <= cap), then evaluate test ----
    valid_labels, valid_probs = predict_proba(valid_loader)
    threshold, valid_metrics, constraint_met = choose_threshold(valid_labels, valid_probs, max_fpr=args.max_fpr)
    test_labels, test_probs = predict_proba(test_loader)
    test_metrics = binary_metrics(test_labels, [1 if p >= threshold else 0 for p in test_probs])

    report = {
        "base_model": args.base_model,
        "device": str(device),
        "threshold": round(threshold, 4),
        "max_fpr": args.max_fpr,
        "fpr_constraint_met_on_valid": constraint_met,
        "class_weight": {"pos_weight": round(pos_weight, 4), "n_pos": n_pos, "n_neg": n_neg},
        "valid": valid_metrics,
        "test": test_metrics,
        "splits": split_stats(rows),
        "args": vars(args),
    }
    print(json.dumps({"threshold": report["threshold"], "valid": valid_metrics, "test": test_metrics}, indent=2))

    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(out_dir)
    tokenizer.save_pretrained(out_dir)
    metrics_path = pathlib.Path(args.metrics_out) if args.metrics_out else out_dir / "metrics.json"
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    metrics_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"saved model -> {out_dir}; metrics -> {metrics_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
