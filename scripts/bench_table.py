"""Benchmark table from Savvy receipt JSONs (Modal volume format).

Each receipt file is ``{"receipt": {...}, "rows": [...]}``; only the receipt
summary is needed here. Accuracy must be interpreted per suite: ScreenSpot-Pro
uses xyxy boxes (``accuracy_xyxy`` is the meaningful field), while
ScreenSpot-v2 uses xywh boxes (``accuracy_xywh`` is the meaningful field), so
``normalize`` picks the matching field by suite name.

Usage:
  python bench_table.py results/*.json [--out table.md]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Modal list rates, USD per GPU-hour (modal.com/pricing, 2026-12-16).
RATES = {"L4": 0.742, "A10": 0.99, "L40S": 1.991,
         "A100-40": 2.189, "H100": 4.291, "T4": 0.54}

COLUMNS = ("Model", "Suite", "N", "Accuracy", "GPU", "GPU-h", "Est. cost")
_NUMERIC = {"N", "Accuracy", "GPU-h", "Est. cost"}


def load_receipts(paths):
    """Read receipt dicts from ``{"receipt": ..., "rows": ...}`` files.

    Malformed or unreadable files are skipped with a warning on stderr; this
    never raises for bad input.
    """
    out = []
    for path in paths:
        p = Path(path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            receipt = data["receipt"]
            if not isinstance(receipt, dict):
                raise ValueError("'receipt' is not a JSON object")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"warning: skipping {p}: {exc}", file=sys.stderr)
            continue
        out.append(receipt)
    return out


def normalize(receipt):
    """Flatten one receipt into table fields, choosing the suite's accuracy space."""
    kind = str(receipt.get("kind") or "")
    pro = "pro" in kind.lower()
    accuracy = receipt.get("accuracy_xyxy" if pro else "accuracy_xywh")
    if accuracy is None:  # fall back to the other space rather than dropping the value
        accuracy = receipt.get("accuracy_xywh" if pro else "accuracy_xyxy")
    return {
        "model": receipt.get("model") or "n/a",
        "kind": kind or "n/a",
        "samples": receipt.get("samples"),
        "accuracy": accuracy,
        "gpu": receipt.get("gpu"),
        "gpu_hours_wall": receipt.get("gpu_hours_wall"),
    }


def cost(gpu_hours, gpu):
    """USD estimate for ``gpu_hours`` on ``gpu``; None if either is unknown."""
    rate = RATES.get(gpu)
    hours = _num(gpu_hours)
    if rate is None or hours is None:
        return None
    return rate * hours


def to_markdown(receipts):
    """Render receipts as a markdown table plus a totals line.

    Accepts raw receipt dicts (as returned by ``load_receipts``) or rows
    already run through ``normalize``. Rows sort by suite, then accuracy
    descending (ties: model, GPU), so output is deterministic for any input
    order.
    """
    rows = [r if "accuracy" in r else normalize(r) for r in receipts]
    rows.sort(key=_sort_key)

    lines = [
        "| " + " | ".join(COLUMNS) + " |",
        "| " + " | ".join("---:" if c in _NUMERIC else "---" for c in COLUMNS) + " |",
    ]
    total_hours = 0.0
    total_cost = 0.0
    for row in rows:
        hours = _num(row["gpu_hours_wall"])
        estimate = cost(hours, row["gpu"])
        total_hours += hours or 0.0
        total_cost += estimate or 0.0
        lines.append("| " + " | ".join([
            _text(row["model"]),
            _text(row["kind"]),
            _count(row["samples"]),
            _pct(row["accuracy"]),
            _text(row["gpu"]),
            _fixed(hours),
            _money(estimate),
        ]) + " |")
    lines += ["", f"**Totals: {total_hours:.2f} GPU-h, ${total_cost:.2f} est. cost**"]
    return "\n".join(lines)


def _sort_key(row):
    accuracy = _num(row["accuracy"])
    return (
        row["kind"],
        -(accuracy if accuracy is not None else float("-inf")),
        str(row["model"]),
        str(row["gpu"] or ""),
    )


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value):
    if value is None or value == "":
        return "n/a"
    return str(value).replace("|", "\\|")


def _count(value):
    v = _num(value)
    return "n/a" if v is None else f"{v:.0f}"


def _pct(value):
    v = _num(value)
    return "n/a" if v is None else f"{v * 100:.2f}%"


def _fixed(value):
    return "n/a" if value is None else f"{value:.2f}"


def _money(value):
    return "n/a" if value is None else f"${value:.2f}"


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Build a benchmark table from Savvy receipt JSONs.")
    parser.add_argument("receipts", nargs="+", metavar="receipt.json")
    parser.add_argument("--out", metavar="table.md",
                        help="also write the table to this file")
    args = parser.parse_args(argv)

    table = to_markdown(load_receipts(args.receipts))
    print(table)
    if args.out:
        Path(args.out).write_text(table + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
