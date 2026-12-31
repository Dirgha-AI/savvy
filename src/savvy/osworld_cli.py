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


def _cmd_live(args) -> int:
    from .osworld import run_task
    from .osworld_live import (
        DEFAULT_EVALUATOR_SCRIPT, DEFAULT_RESULT_PATH, LiveOsWorldProvider,
    )
    from .receipts import ReceiptLog

    tasks = load_tasks(args.tasks)
    provider = LiveOsWorldProvider(
        args.target, transport=args.transport, live=True if args.live else None,
        timeout=args.timeout,
        evaluator_script=args.evaluator or DEFAULT_EVALUATOR_SCRIPT,
        result_path=args.result_path or DEFAULT_RESULT_PATH)
    if not provider.live_enabled:
        plans = [provider.plan(task) for task in tasks]
        if args.json:
            print(json.dumps({"live": False, "plans": plans}, indent=2, sort_keys=True))
        else:
            for plan in plans:
                for key in ("reset", "evaluate"):
                    for argv in plan[key]:
                        print(f"{key}: {' '.join(argv)}")
                print(f"execute: {' '.join(plan['execute'])}")
            print("dry run: pass --live or set SAVVY_LIVE=1 to execute")
        return 0
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log = ReceiptLog(Path(args.receipts) if args.receipts else out / "receipts.jsonl")
    provider.receipts = log
    actions = list(args.action or [])
    max_steps = max(1, args.max_steps, len(actions) + 1)

    def agent(task, step, observation):
        return actions[step] if step < len(actions) else "DONE"

    records = [run_task(task, provider=provider, agent=agent, out_dir=out,
                        max_steps=max_steps, receipts=log) for task in tasks]
    passed = sum(1 for record in records if record.get("passed"))
    if args.json:
        print(json.dumps({"passed": passed, "total": len(records), "tasks": records},
                         indent=2, sort_keys=True))
    else:
        for record in records:
            print(f"{record['id']}: passed={bool(record.get('passed'))} "
                  f"result={record.get('result')} class={record.get('failure_class')}")
        print(f"{passed}/{len(records)} passed")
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
    live = sub.add_parser(
        "live", help="drive a real container/VM desktop (dry-run unless --live)")
    live.add_argument("--target", required=True, help="container name or ssh host")
    live.add_argument("--transport", choices=("docker", "podman", "ssh"), default="docker")
    live.add_argument("--tasks", required=True)
    live.add_argument("--out", default="osworld-live-out")
    live.add_argument("--receipts", default=None)
    live.add_argument("--evaluator", default=None)
    live.add_argument("--result-path", default=None)
    live.add_argument("--timeout", type=float, default=60.0)
    live.add_argument("--max-steps", type=int, default=15)
    live.add_argument("--action", action="append", default=[],
                      help="pyautogui action to run (repeatable, before DONE)")
    live.add_argument("--live", action="store_true")
    live.add_argument("--json", action="store_true")
    live.set_defaults(func=_cmd_live)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except OsworldError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)},
                         sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
