"""`savvy osworld` CLI: list OSWorld tasks and classify OSWorld results."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .failure_classifier import classify_osworld_results
from .osworld import OsworldError, load_tasks


def _task_row(task) -> dict:
    return {"id": task.task_id, "domain": task.domain,
            "snapshot": task.snapshot, "related_apps": list(task.related_apps),
            "instruction_chars": len(task.instruction),
            "evaluator": task.evaluator.get("func", "") if task.evaluator else ""}


def _cmd_list(args) -> int:
    tasks = load_tasks(args.tasks)
    rows = [_task_row(task) for task in tasks]
    if args.json:
        print(json.dumps({"count": len(rows), "tasks": rows}, indent=2, sort_keys=True))
    else:
        for row in rows:
            domain = f"[{row['domain']}] " if row["domain"] else ""
            print(f"{row['id']}\t{domain}{row['evaluator'] or '-'}")
        print(f"{len(rows)} task(s)")
    return 0


def _cmd_classify(args) -> int:
    if not Path(args.results).is_dir():
        raise OsworldError(f"results directory not found: {args.results}",
                           "osworld_results_missing")
    result = classify_osworld_results(args.results, max_steps=args.max_steps)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for condition, summary in sorted(result["conditions"].items()):
            print(f"{condition}: {summary['passed']}/{summary['total']} passed")
            for name, count in sorted(summary["classes"].items()):
                if count:
                    print(f"  {name}: {count}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy osworld",
        description="List OSWorld-style tasks, or classify OSWorld result directories.")
    sub = parser.add_subparsers(dest="command", required=True)
    lst = sub.add_parser("list", help="list tasks from a task directory or JSON/JSONL file")
    lst.add_argument("--tasks", required=True)
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(func=_cmd_list)
    cls = sub.add_parser("classify", help="classify gate-on/gate-off result directories")
    cls.add_argument("--results", required=True)
    cls.add_argument("--max-steps", type=int, default=15)
    cls.add_argument("--json", action="store_true")
    cls.set_defaults(func=_cmd_classify)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except OsworldError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)},
                         sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
