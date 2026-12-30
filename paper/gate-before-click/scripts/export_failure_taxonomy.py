#!/usr/bin/env python3
"""Export the live-GUI failure taxonomy receipt (Table 6).

Classifies the stored 40-task live-GUI runs (27 Dec 2026, single-action Base,
Savvy single, Savvy state loop) and the post-#65 OSWorld-Verified matrix
(SANC-339 full run with the 13 SANC-422 re-run task-conditions overlaid) with
``savvy.failure_classifier``.

Usage: python export_failure_taxonomy.py \
         --osworld-sanc339 <SANC-339>/full/results \
         --osworld-rerun-tgz <SANC-422>/new_results.tgz \
         --out paper/gate-before-click/receipts/failure-taxonomy.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path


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


def local_taxonomy(repo: Path) -> dict:
    sys.path.insert(0, str(repo / "src"))
    from savvy.failure_classifier import classify_local_record, summarize  # noqa: E402

    out = {}
    base_dir = repo / "benchmarks" / "gui_tasks" / "results" / "2026-12-27"
    for run in ("base", "savvy", "state-loop"):
        path = base_dir / run / "results.jsonl"
        if not path.exists():
            continue
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        records = [classify_local_record(row) for row in rows]
        summary = summarize(records)
        done_total = sum(1 for r in records if r["signals"].get("done_emitted"))
        failed_done = sum(1 for r in records
                          if not r["passed"] and r["signals"].get("done_emitted"))
        out[run] = {
            "source": str(path.relative_to(repo)),
            "summary": summary,
            "done_claims": {
                "done_emitted_total": done_total,
                "failed_with_done_claim": failed_done,
                "passed_with_done_claim": done_total - failed_done,
            },
            "tasks": [
                {
                    "id": r["id"], "passed": r["passed"],
                    "failure_class": r["failure_class"],
                    "signals": r["signals"],
                }
                for r in records
            ],
        }
    return out


def osworld_taxonomy(res_dir: Path, rerun_tgz: Path | None) -> dict:
    from savvy.failure_classifier import classify_osworld_results  # noqa: E402

    with tempfile.TemporaryDirectory(prefix="osworld-taxonomy-") as tmp:
        merged = Path(tmp) / "results"
        shutil.copytree(res_dir, merged)
        if rerun_tgz is not None and rerun_tgz.exists():
            with tarfile.open(rerun_tgz, "r:gz") as tf:
                tf.extractall(merged, filter="data")
        result = classify_osworld_results(merged)
    conditions = {}
    for cond, summary in result["conditions"].items():
        tasks = [t for t in result["tasks"] if t.get("condition") == cond]
        done_total = sum(1 for t in tasks if t["signals"].get("done_emitted"))
        failed_done = sum(1 for t in tasks
                          if not t["passed"] and t["signals"].get("done_emitted"))
        by_domain: dict[str, Counter] = {}
        for t in tasks:
            cls = t["failure_class"] or "passed"
            by_domain.setdefault(t.get("domain", ""), Counter())[cls] += 1
        conditions[cond] = {
            "summary": summary,
            "done_claims": {
                "done_emitted_total": done_total,
                "failed_with_done_claim": failed_done,
                "passed_with_done_claim": done_total - failed_done,
            },
            "by_domain": {d: dict(c) for d, c in sorted(by_domain.items())},
        }
    return {
        "conditions": conditions,
        "tasks": [
            {
                "id": t["id"], "condition": t.get("condition"), "domain": t.get("domain"),
                "passed": t["passed"], "failure_class": t["failure_class"],
                "signals": t["signals"],
            }
            for t in result["tasks"]
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--osworld-sanc339", required=True)
    ap.add_argument("--osworld-rerun-tgz", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    repo = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    out_path = Path(args.out) if args.out else (
        repo / "paper" / "gate-before-click" / "receipts" / "failure-taxonomy.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    local = local_taxonomy(repo)
    osworld = osworld_taxonomy(
        Path(args.osworld_sanc339),
        Path(args.osworld_rerun_tgz) if args.osworld_rerun_tgz else None,
    )
    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "failure-taxonomy",
        "generated_at": utc_now(),
        "commit": git_head(repo),
        "host": {
            "cpu_count": __import__("os").cpu_count(),
            "cpu_model": cpu_model(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "commands": [
            "python paper/gate-before-click/scripts/export_failure_taxonomy.py "
            "--osworld-sanc339 <SANC-339>/full/results "
            "--osworld-rerun-tgz <SANC-422>/new_results.tgz "
            "--out paper/gate-before-click/receipts/failure-taxonomy.json",
        ],
        "data": {
            "classifier": {
                "module": "savvy.failure_classifier",
                "priority_order": [
                    "setup_error", "gate_refusal", "ui_state_precondition",
                    "parse_failure", "premature_done", "max_steps", "grounding",
                ],
                "note": "A failed task gets exactly one class in priority order; "
                        "premature_done means the model emitted done/finished and the task failed.",
            },
            "local_gui_40": local,
            "osworld_verified_150": osworld,
        },
    }
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = {run: data["summary"] for run, data in local.items()}
    osw = {cond: data["summary"] for cond, data in osworld["conditions"].items()}
    print(json.dumps({"out": str(out_path), "local": summary, "osworld": osw}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
