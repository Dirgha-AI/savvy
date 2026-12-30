"""`savvy pool` CLI: validate a job queue file and print its dispatch plan."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .worker_pool import MAX_WORKERS, WorkerPoolError, plan_jobs


def _load_jobs(path: str) -> list:
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise WorkerPoolError(f"cannot read jobs file: {exc}")
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as exc:
            raise WorkerPoolError(f"line {number} is not JSON: {exc}")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy pool",
        description="Validate a JSONL job queue and print the priority dispatch plan (dry run).")
    sub = parser.add_subparsers(dest="verb", required=True)
    p_plan = sub.add_parser("plan", help="show the deterministic priority order")
    p_plan.add_argument("--jobs", required=True, help="JSONL file of {job_id, priority}")
    p_plan.add_argument("--workers", type=int, default=2, help=f"worker slots (1..{MAX_WORKERS})")
    p_plan.add_argument("--json", action="store_true", help="print the plan as JSON")
    args = parser.parse_args(argv)
    try:
        plan = plan_jobs(_load_jobs(args.jobs), workers=args.workers)
    except WorkerPoolError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "code": exc.code},
                             sort_keys=True))
        else:
            print(f"savvy pool: {exc} [{exc.code}]", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True))
    else:
        print(f"{plan['count']} jobs, {plan['workers']} workers")
        for slot, job_ids in enumerate(plan["slots"]):
            print(f"  worker {slot}: {', '.join(job_ids)}")
    return 0
