#!/usr/bin/env python3
"""Compare two benchmark runs (e.g. Savvy vs base Qwen3-VL-4B) and write a report.

Usage (from the repo root):
    python -m benchmarks.gui_tasks.harness.score \
        --a benchmarks/gui_tasks/results/2026-12-27/savvy \
        --b benchmarks/gui_tasks/results/2026-12-27/base \
        --label-a Savvy --label-b Base \
        --out benchmarks/gui_tasks/results/2026-12-27/comparison.md
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path


def load_run(path: Path) -> tuple[dict, dict[str, dict]]:
    summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
    rows = {}
    with (path / "results.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                row = json.loads(line)
                rows[row["id"]] = row
    return summary, rows


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value (binomial test on discordant pairs)."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(0, min(b, c) + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def compare(a_dir: Path, b_dir: Path, label_a: str, label_b: str) -> dict:
    sa, ra = load_run(a_dir)
    sb, rb = load_run(b_dir)
    common = sorted(set(ra) & set(rb))
    a_pass = [bool(ra[t]["success"]) for t in common]
    b_pass = [bool(rb[t]["success"]) for t in common]
    b_only = sum(1 for x, y in zip(a_pass, b_pass) if x and not y)
    c_only = sum(1 for x, y in zip(a_pass, b_pass) if y and not x)
    both = sum(1 for x, y in zip(a_pass, b_pass) if x and y)
    neither = sum(1 for x, y in zip(a_pass, b_pass) if not x and not y)
    per_app: dict[str, dict] = {}
    for t in common:
        app = ra[t]["app"]
        bucket = per_app.setdefault(app, {"n": 0, "a": 0, "b": 0, "a_steps": 0, "b_steps": 0})
        bucket["n"] += 1
        bucket["a"] += int(bool(ra[t]["success"]))
        bucket["b"] += int(bool(rb[t]["success"]))
        bucket["a_steps"] += ra[t]["steps"]
        bucket["b_steps"] += rb[t]["steps"]
    for bucket in per_app.values():
        bucket["a_rate"] = round(bucket["a"] / bucket["n"], 4)
        bucket["b_rate"] = round(bucket["b"] / bucket["n"], 4)
        bucket["delta_pp"] = round((bucket["a_rate"] - bucket["b_rate"]) * 100, 2)
        bucket["a_mean_steps"] = round(bucket["a_steps"] / bucket["n"], 2)
        bucket["b_mean_steps"] = round(bucket["b_steps"] / bucket["n"], 2)
    return {
        "label_a": label_a, "label_b": label_b,
        "n": len(common),
        "a_passed": sum(a_pass), "b_passed": sum(b_pass),
        "a_rate": round(sum(a_pass) / len(common), 4) if common else 0.0,
        "b_rate": round(sum(b_pass) / len(common), 4) if common else 0.0,
        "delta_pp": round((sum(a_pass) - sum(b_pass)) / len(common) * 100, 2) if common else 0.0,
        "a_wilson95": sa.get("wilson95"), "b_wilson95": sb.get("wilson95"),
        "paired": {"both_pass": both, "a_only": b_only, "b_only": c_only, "neither": neither,
                   "mcnemar_exact_p": round(mcnemar_exact(b_only, c_only), 6)},
        "a_mean_steps": sa.get("mean_steps"), "b_mean_steps": sb.get("mean_steps"),
        "a_total_actions": sa.get("total_actions"), "b_total_actions": sb.get("total_actions"),
        "a_refusals": sa.get("refusals"), "b_refusals": sb.get("refusals"),
        "a_parse_errors": sa.get("parse_errors"), "b_parse_errors": sb.get("parse_errors"),
        "a_receipts": sa.get("receipts"), "b_receipts": sb.get("receipts"),
        "a_ledger_verified": sa.get("ledger_verified"), "b_ledger_verified": sb.get("ledger_verified"),
        "per_app": per_app,
        "a_wall_s": sa.get("wall_s"), "b_wall_s": sb.get("wall_s"),
    }


def render_markdown(cmp: dict, a_dir: Path, b_dir: Path) -> str:
    la, lb = cmp["label_a"], cmp["label_b"]
    lines = [
        f"# GUI task benchmark — {la} vs {lb}",
        "",
        f"| Metric | {la} | {lb} | Delta |",
        "|---|---:|---:|---:|",
        f"| Tasks passed | {cmp['a_passed']}/{cmp['n']} | {cmp['b_passed']}/{cmp['n']} | {cmp['a_passed'] - cmp['b_passed']:+d} |",
        f"| Success rate | {cmp['a_rate'] * 100:.2f}% | {cmp['b_rate'] * 100:.2f}% | {cmp['delta_pp']:+.2f} pp |",
        f"| Wilson 95% CI | {cmp['a_wilson95']} | {cmp['b_wilson95']} | |",
        f"| Mean steps per task | {cmp['a_mean_steps']} | {cmp['b_mean_steps']} | |",
        f"| Total actions | {cmp['a_total_actions']} | {cmp['b_total_actions']} | |",
        f"| Gate refusals | {cmp['a_refusals']} | {cmp['b_refusals']} | |",
        f"| Parse errors | {cmp['a_parse_errors']} | {cmp['b_parse_errors']} | |",
        f"| Lokahi receipts | {cmp['a_receipts']} | {cmp['b_receipts']} | |",
        f"| Ledger verified | {cmp['a_ledger_verified']} | {cmp['b_ledger_verified']} | |",
        f"| Wall time (s) | {cmp['a_wall_s']} | {cmp['b_wall_s']} | |",
        "",
        f"Paired: both pass {cmp['paired']['both_pass']}, {la} only {cmp['paired']['a_only']}, "
        f"{lb} only {cmp['paired']['b_only']}, neither {cmp['paired']['neither']}; "
        f"exact McNemar p = {cmp['paired']['mcnemar_exact_p']}.",
        "",
        "| App | n | " + la + " | " + lb + " | Delta (pp) | " + la + " steps | " + lb + " steps |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for app, b in sorted(cmp["per_app"].items()):
        lines.append(
            f"| {app} | {b['n']} | {b['a']}/{b['n']} ({b['a_rate'] * 100:.1f}%) | "
            f"{b['b']}/{b['n']} ({b['b_rate'] * 100:.1f}%) | {b['delta_pp']:+.1f} | "
            f"{b['a_mean_steps']} | {b['b_mean_steps']} |"
        )
    lines += ["", f"Runs: `{a_dir}` vs `{b_dir}`.", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--a", required=True)
    parser.add_argument("--b", required=True)
    parser.add_argument("--label-a", default="A")
    parser.add_argument("--label-b", default="B")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    cmp = compare(Path(args.a), Path(args.b), args.label_a, args.label_b)
    md = render_markdown(cmp, Path(args.a), Path(args.b))
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
        Path(args.out).with_suffix(".json").write_text(json.dumps(cmp, indent=2, sort_keys=True), encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
