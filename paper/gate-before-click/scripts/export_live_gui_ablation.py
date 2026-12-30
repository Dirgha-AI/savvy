#!/usr/bin/env python3
"""Export the live 40-task GUI ablation receipt (Tables 4, 5 and 6).

Scans a results root laid out as ``<model-key>__<arm>/{results.jsonl,summary.json,
receipts.jsonl}`` (one directory per model x arm), recomputes success, Wilson 95%
intervals (exact z), per-stage timing percentiles, failure classes with
``savvy.failure_classifier`` and paired exact McNemar tests between arms.

Usage: python export_live_gui_ablation.py --results-root /data/paper/g2 \
         --out paper/gate-before-click/receipts/live-gui-ablation.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import platform
import subprocess
import sys
from collections import Counter
from pathlib import Path

Z = 1.959963984540054
STAGES = ("screenshot", "model", "gate", "zoom", "exec", "state")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found")


def git_head(root: Path) -> str:
    p = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                       text=True, capture_output=True)
    return p.stdout.strip()


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def wilson(k: int, n: int, z: float = Z) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    idx = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
    return round(float(values[idx]), 2)


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def verify_ledger(path: Path) -> tuple[bool, int, str]:
    try:
        from benchmarks.gui_tasks.harness.lokahi_gate import verify_ledger_file
    except Exception as exc:  # noqa: BLE001
        return False, 0, f"import error: {exc}"
    try:
        ok, n = verify_ledger_file(path)
        return bool(ok), int(n), ""
    except Exception as exc:  # noqa: BLE001
        return False, 0, f"verify error: {exc}"


def run_summary(repo: Path, run_dir: Path, model_key: str, arm: str) -> dict:
    sys.path.insert(0, str(repo / "src"))
    from savvy.failure_classifier import classify_local_record, summarize  # noqa: E402

    rows = read_jsonl(run_dir / "results.jsonl")
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    passed = sum(1 for r in rows if r.get("success"))
    n = len(rows)
    ledger_ok, ledger_n, ledger_err = verify_ledger(run_dir / "receipts.jsonl")

    stage_values: dict[str, list[float]] = {s: [] for s in STAGES}
    for r in rows:
        for a in r.get("actions") or []:
            tm = a.get("timing_ms") or {}
            for s in STAGES:
                v = tm.get(s)
                if isinstance(v, (int, float)):
                    stage_values[s].append(float(v))
    timing = {}
    for s in STAGES:
        vals = sorted(stage_values[s])
        if vals:
            timing[s] = {
                "n": len(vals),
                "median_ms": pct(vals, 0.5),
                "p95_ms": pct(vals, 0.95),
                "mean_ms": round(sum(vals) / len(vals), 2),
            }
        else:
            timing[s] = {"n": 0, "median_ms": None, "p95_ms": None, "mean_ms": None}

    records = [classify_local_record(r) for r in rows]
    taxonomy = summarize(records)
    done_total = sum(1 for r in records if r["signals"].get("done_emitted"))
    failed_done = sum(1 for r in records
                      if not r["passed"] and r["signals"].get("done_emitted"))

    def total(key: str) -> int:
        return sum(int(r.get(key, 0) or 0) for r in rows)

    model_calls = max(total("model_calls"), int(summary.get("model_calls", 0) or 0))
    by_app: dict[str, dict] = {}
    for r in rows:
        b = by_app.setdefault(r.get("app", "unknown"), {"n": 0, "passed": 0})
        b["n"] += 1
        b["passed"] += int(bool(r.get("success")))
    for b in by_app.values():
        b["success_rate"] = round(b["passed"] / b["n"], 4) if b["n"] else 0.0

    return {
        "model_key": model_key,
        "arm": arm,
        "dir": str(run_dir),
        "tasks": n,
        "passed": passed,
        "success_rate": round(passed / n, 4) if n else 0.0,
        "wilson95": wilson(passed, n),
        "mean_steps": round(sum(int(r.get("steps", 0)) for r in rows) / n, 2) if n else 0.0,
        "total_actions": sum(len(r.get("actions") or []) for r in rows),
        "refusals": total("refusals"),
        "parse_errors": total("parse_errors"),
        "done_emitted": done_total,
        "done_claims": {
            "done_emitted_total": done_total,
            "failed_with_done_claim": failed_done,
            "passed_with_done_claim": done_total - failed_done,
        },
        "precondition_repairs": total("precondition_repairs"),
        "precondition_blocks": total("precondition_blocks"),
        "noop_clicks": total("noop_clicks"),
        "noop_blocked": total("noop_blocked"),
        "overlay_shown": total("overlay_shown"),
        "overlay_stopped": total("overlay_stopped"),
        "history_images_sent": total("history_images_sent"),
        "model_calls": model_calls,
        "zoom_calls": total("zoom_calls"),
        "zoom_pass2": total("zoom_pass2"),
        "zoom_agreed": total("zoom_agreed"),
        "finished_verified": total("finished_verified"),
        "finished_unverified": total("finished_unverified"),
        "best_of_n_samples": total("best_of_n_samples"),
        "receipts": int(summary.get("receipts", 0) or 0),
        "ledger_verified": bool(summary.get("ledger_verified")) and ledger_ok,
        "ledger_verify": {"summary": bool(summary.get("ledger_verified")),
                          "from_file": ledger_ok, "entries": ledger_n,
                          "error": ledger_err},
        "wall_s": summary.get("wall_s"),
        "prompt_sha256": summary.get("prompt_sha256"),
        "arm_config": {
            "loop": summary.get("loop"),
            "loop_config": summary.get("loop_config"),
            "two_pass_zoom": summary.get("two_pass_zoom"),
            "finished_verify": summary.get("finished_verify"),
            "best_of_n": summary.get("best_of_n"),
            "temperature": summary.get("temperature"),
            "seed": summary.get("seed"),
        },
        "timing_ms": timing,
        "by_app": by_app,
        "failure_classes": taxonomy,
        "task_outcomes": {r["id"]: bool(r.get("success")) for r in rows},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results-root", required=True)
    ap.add_argument("--controls-root", default=None,
                    help="optional dir of <model>__<arm> protocol-failure controls")
    ap.add_argument("--out", required=True)
    ap.add_argument("--commit", default=None)
    args = ap.parse_args()
    repo = find_repo(Path(__file__).resolve())
    root = Path(args.results_root).resolve()
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    sys.path.insert(0, str(repo))
    from benchmarks.gui_tasks.harness import runner  # noqa: E402

    runs: dict[str, dict[str, dict]] = {}
    dirs = sorted(p for p in root.iterdir()
                  if p.is_dir() and (p / "results.jsonl").exists())
    for d in dirs:
        if "__" not in d.name:
            raise SystemExit(f"run dir name must be <model>__<arm>: {d.name}")
        model_key, arm = d.name.split("__", 1)
        if arm not in runner.ARM_PRESETS:
            raise SystemExit(f"unknown arm {arm!r} in {d.name}")
        runs.setdefault(model_key, {})[arm] = run_summary(repo, d, model_key, arm)

    controls: dict[str, dict] = {}
    if args.controls_root:
        croot = Path(args.controls_root).resolve()
        for d in sorted(p for p in croot.iterdir()
                        if p.is_dir() and (p / "results.jsonl").exists()):
            model_key, arm = d.name.split("__", 1)
            controls.setdefault(model_key, {})[arm] = run_summary(repo, d, model_key, arm)

    arms = list(runner.ARM_PRESETS)
    models = sorted(runs)
    paired: dict[str, dict] = {}
    for model_key in models:
        by_arm = runs[model_key]
        model_pairs: dict[str, dict] = {}
        for a in arms:
            if a == "base" or a not in by_arm or "base" not in by_arm:
                continue
            ra, rb = by_arm[a]["task_outcomes"], by_arm["base"]["task_outcomes"]
            ids = sorted(set(ra) & set(rb))
            both = only_a = only_b = neither = 0
            for tid in ids:
                xa, xb = ra[tid], rb[tid]
                if xa and xb:
                    both += 1
                elif xa:
                    only_a += 1
                elif xb:
                    only_b += 1
                else:
                    neither += 1
            model_pairs[f"{a}__vs__base"] = {
                "tasks": len(ids), "both": both, "a_only": only_a, "base_only": only_b,
                "neither": neither, "mcnemar_exact_p": mcnemar_exact(only_a, only_b),
            }
        for a in arms:
            if a in ("base", "preconditions") or a not in by_arm \
                    or "preconditions" not in by_arm:
                continue
            ra, rb = by_arm[a]["task_outcomes"], by_arm["preconditions"]["task_outcomes"]
            ids = sorted(set(ra) & set(rb))
            both = only_a = only_b = neither = 0
            for tid in ids:
                xa, xb = ra[tid], rb[tid]
                if xa and xb:
                    both += 1
                elif xa:
                    only_a += 1
                elif xb:
                    only_b += 1
                else:
                    neither += 1
            model_pairs[f"{a}__vs__preconditions"] = {
                "tasks": len(ids), "both": both, "a_only": only_a, "precond_only": only_b,
                "neither": neither, "mcnemar_exact_p": mcnemar_exact(only_a, only_b),
            }
        paired[model_key] = model_pairs

    checks = {
        "all_models_present": all(set(runs[m]) == set(arms) for m in models),
        "all_runs_40_tasks": all(runs[m][a]["tasks"] == 40 for m in models for a in runs[m]),
        "all_ledgers_verified": all(runs[m][a]["ledger_verified"] for m in models for a in runs[m]),
        "arm_definitions_frozen": runner.ARM_PRESETS["base"]["loop"] == "single"
        and runner.ARM_PRESETS["preconditions"]["loop"] == "state",
    }
    data = {
        "models": models,
        "arms": arms,
        "arm_definitions": {k: dict(v) for k, v in runner.ARM_PRESETS.items()},
        "runs": runs,
        "paired": paired,
        "protocol_controls": controls,
        "checks": checks,
    }
    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "live-gui-ablation",
        "generated_at": utc_now(),
        "commit": args.commit or git_head(repo),
        "host": {
            "cpu_count": __import__("os").cpu_count(),
            "cpu_model": cpu_model(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "commands": [
            "python -m benchmarks.gui_tasks.harness.runner --tasks benchmarks/gui_tasks/tasks.jsonl "
            "--policy openai --model-url http://127.0.0.1:8000/v1 --model-name <served> "
            "--arm <arm> --out <results-root>/<model>__<arm>",
            "python paper/gate-before-click/scripts/export_live_gui_ablation.py "
            "--results-root <results-root> --out paper/gate-before-click/receipts/live-gui-ablation.json",
        ],
        "data": data,
    }
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({
        "out": str(out_path),
        "models": models,
        "runs": {m: {a: [runs[m][a]["passed"], runs[m][a]["tasks"]] for a in runs[m]}
                 for m in models},
        "checks": checks,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
