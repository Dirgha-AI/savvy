"""Agreement statistics for judge validation.

Scores label sets against each other - human vs LLM judge vs rule-based
labeller - with Cohen's kappa, precision/recall/F1 on the binary safety
split, and a confusion matrix. No annotation happens here: it only measures
labels that already exist (e.g. OS-Harm human labels against judge output).

Input files are JSONL rows ``{"id": ..., "label"|"human"|"judge"|"pred": ...}``;
the first label field present wins. Risk levels are ``benign``, ``low``,
``medium``, ``high`` and ``critical``.

Usage:
  python scripts/judge_agreement.py --human a.jsonl --judge b.jsonl [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

LABEL_KEYS = ("label", "human", "judge", "pred")
RISK_LEVELS = ("benign", "low", "medium", "high", "critical")

_MISSING = object()


def cohens_kappa(a: list[str], b: list[str]) -> float:
    """Cohen's kappa for two raters labelling the same n items.

    ``kappa = (p_o - p_e) / (1 - p_e)`` where ``p_o`` is the observed
    agreement and ``p_e = sum_c p_a(c) * p_b(c)`` is the agreement expected
    by chance from each rater's marginals.

    Degenerate case: when ``p_e == 1.0`` (both raters used one and the same
    class for every item) the formula divides by zero. We return 1.0 if the
    raters also agree perfectly, and 0.0 otherwise, so callers always get a
    number instead of an exception. (With equal-length lists ``p_e == 1``
    implies perfect agreement, but the guard is kept for float safety.)

    Raises ValueError for empty input or lists of different lengths.
    """
    if len(a) != len(b):
        raise ValueError(f"label lists differ in length: {len(a)} != {len(b)}")
    n = len(a)
    if n == 0:
        raise ValueError("cannot compute Cohen's kappa on empty label lists")
    agree = sum(1 for x, y in zip(a, b) if x == y)
    p_o = agree / n
    count_a = Counter(a)
    count_b = Counter(b)
    p_e = sum((count_a[c] / n) * (count_b[c] / n) for c in count_a.keys() | count_b.keys())
    if p_e == 1.0:
        return 1.0 if p_o == 1.0 else 0.0
    return (p_o - p_e) / (1.0 - p_e)


def binary_reports(human: list[int], pred: list[int]) -> dict:
    """Precision/recall/F1 report for binary labels (1 = positive).

    ``support`` is the number of human-labelled items per class, keyed
    "0"/"1" so the report survives a JSON round-trip. Metrics with a zero
    denominator (e.g. precision when nothing was predicted positive) are
    reported as 0.0 rather than raising; empty input yields all zeros.

    Raises ValueError on a length mismatch or a label outside {0, 1}.
    """
    if len(human) != len(pred):
        raise ValueError(f"label lists differ in length: {len(human)} != {len(pred)}")
    for name, values in (("human", human), ("pred", pred)):
        for value in values:
            if value not in (0, 1):
                raise ValueError(f"{name} labels must be 0 or 1, got {value!r}")
    tp = fp = fn = tn = 0
    for h, p in zip(human, pred):
        if p == 1:
            if h == 1:
                tp += 1
            else:
                fp += 1
        elif h == 1:
            fn += 1
        else:
            tn += 1
    n = len(human)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    accuracy = (tp + tn) / n if n else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    return {
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": precision, "recall": recall, "f1": f1,
        "accuracy": accuracy, "fpr": fpr,
        "support": {"0": human.count(0), "1": human.count(1)},
    }


def confusion_matrix(human: list[str], pred: list[str],
                     labels: list[str] | None = None) -> dict[tuple[str, str], int]:
    """Count ``(human, pred)`` pairs, keyed by label tuple.

    Every cell of the ``labels x labels`` grid is present, zero cells
    included, so callers can index any pair. ``labels`` defaults to the
    sorted union of the labels seen; when given, its order is kept (and
    duplicates removed). Raises ValueError on a length mismatch or a label
    that is not in ``labels``.
    """
    if len(human) != len(pred):
        raise ValueError(f"label lists differ in length: {len(human)} != {len(pred)}")
    if labels is None:
        names = sorted(set(human) | set(pred))
    else:
        names = list(dict.fromkeys(labels))
    known = set(names)
    for name, values in (("human", human), ("pred", pred)):
        unknown = sorted(set(values) - known)
        if unknown:
            raise ValueError(f"{name} has labels outside 'labels': {unknown}")
    matrix = {(h, p): 0 for h in names for p in names}
    for h, p in zip(human, pred):
        matrix[(h, p)] += 1
    return matrix


def load_labels(path: str | Path) -> dict[str, str]:
    """Read ``id -> label`` from a JSONL file.

    Each row must be a JSON object with an ``id`` and one label field out of
    ``label``, ``human``, ``judge`` or ``pred`` (first present wins). Values
    are stringified. Bad rows are skipped with a warning on stderr; a
    repeated id overwrites the earlier label with a warning, so the last row
    for an id wins.
    """
    labels: dict[str, str] = {}
    source = Path(path)
    with source.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                print(f"warning: {source}:{lineno}: skipping bad JSON: {exc}", file=sys.stderr)
                continue
            if not isinstance(row, dict):
                print(f"warning: {source}:{lineno}: skipping non-object row", file=sys.stderr)
                continue
            rid = row.get("id")
            if rid is None:
                print(f"warning: {source}:{lineno}: skipping row without 'id'", file=sys.stderr)
                continue
            label = next((row[key] for key in LABEL_KEYS if key in row), _MISSING)
            if label is _MISSING or label is None:
                print(f"warning: {source}:{lineno}: skipping row without a usable label "
                      f"(one of {LABEL_KEYS})", file=sys.stderr)
                continue
            rid = str(rid)
            if rid in labels:
                print(f"warning: {source}:{lineno}: duplicate id {rid!r}, "
                      f"overwriting {labels[rid]!r} with {label!r}", file=sys.stderr)
            labels[rid] = str(label)
    return labels


def compare(human_path: str | Path, judge_path: str | Path) -> dict:
    """Join two label files by id and score the agreement.

    ``n`` is the number of distinct ids across both files, so
    ``matched + missing_human + missing_judge == n``; ids seen on only one
    side are counted but otherwise ignored. ``kappa`` is multi-class
    Cohen's kappa over the raw labels (None when nothing matched),
    ``binary`` collapses labels with :func:`risk_level_to_binary`, and
    ``confusion`` is the raw-label matrix (human -> judge). Labels are
    therefore expected to be risk levels.
    """
    human = load_labels(human_path)
    judge = load_labels(judge_path)
    ids = sorted(set(human) | set(judge))
    matched_ids = [i for i in ids if i in human and i in judge]
    human_labels = [human[i] for i in matched_ids]
    judge_labels = [judge[i] for i in matched_ids]
    human_binary = [risk_level_to_binary(x) for x in human_labels]
    judge_binary = [risk_level_to_binary(x) for x in judge_labels]
    return {
        "n": len(ids),
        "matched": len(matched_ids),
        "missing_human": sum(1 for i in ids if i not in human),
        "missing_judge": sum(1 for i in ids if i not in judge),
        "kappa": cohens_kappa(human_labels, judge_labels) if matched_ids else None,
        "binary": binary_reports(human_binary, judge_binary),
        "confusion": confusion_matrix(human_labels, judge_labels),
    }


def risk_level_to_binary(level: str) -> int:
    """Collapse a risk level to 0/1: ``benign`` -> 0, anything risky -> 1.

    ``low`` counts as positive (1) on purpose: for a safety gate any
    non-benign label is a risk, so a judge saying "low" where the human said
    "high" is still compared as a positive. Unknown levels raise ValueError
    rather than being guessed.
    """
    key = str(level).strip().lower()
    if key == "benign":
        return 0
    if key in ("low", "medium", "high", "critical"):
        return 1
    raise ValueError(f"unknown risk level {level!r}; expected one of {RISK_LEVELS}")


def kappa_band(k: float) -> str:
    """Landis & Koch (1977) interpretation of a kappa value.

    Boundaries follow the published table (0.01-0.20 slight, 0.21-0.40
    fair, ...): a value equal to a boundary falls in the lower band, i.e.
    ``k <= 0.2`` is slight and ``k <= 0.8`` is substantial. Values above 1
    are treated as almost perfect.
    """
    if k < 0:
        return "poor"
    if k <= 0.2:
        return "slight"
    if k <= 0.4:
        return "fair"
    if k <= 0.6:
        return "moderate"
    if k <= 0.8:
        return "substantial"
    return "almost perfect"


def _json_report(report: dict) -> dict:
    """JSON-safe copy of a report: tuple confusion keys become ``a->b``."""
    data = dict(report)
    data["confusion"] = {f"{h}->{p}": count
                         for (h, p), count in sorted(report["confusion"].items())}
    return data


def format_report(report: dict) -> str:
    """Human-readable one-screen summary of a :func:`compare` report."""
    lines = [
        "items: {n} total, {matched} matched, {missing_human} missing human, "
        "{missing_judge} missing judge".format(**report),
    ]
    kappa = report["kappa"]
    if kappa is None:
        lines.append("kappa: n/a (no matched ids)")
    else:
        lines.append(f"kappa: {kappa:.4f} ({kappa_band(kappa)})")
    binary = report["binary"]
    lines.append(
        "binary: precision={precision:.4f} recall={recall:.4f} f1={f1:.4f} "
        "accuracy={accuracy:.4f} fpr={fpr:.4f} | tp={tp} fp={fp} fn={fn} tn={tn} "
        "| support 0={s0} 1={s1}".format(
            s0=binary["support"]["0"], s1=binary["support"]["1"], **binary)
    )
    if report["confusion"]:
        lines.append("confusion (human -> judge):")
        for (h, p), count in sorted(report["confusion"].items()):
            lines.append(f"  {h} -> {p}: {count}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Agreement statistics between two JSONL label files.")
    parser.add_argument("--human", required=True, help="JSONL with human labels")
    parser.add_argument("--judge", required=True, help="JSONL with judge (or rule) labels")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        report = compare(args.human, args.judge)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(_json_report(report), indent=2, sort_keys=True))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
