"""`savvy schedule` CLI: add, list, remove and dry-run tick durable cron schedules."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from .onboarding import default_home
from .scheduler import Schedule, ScheduleError, ScheduleStore, Scheduler


def _parse_now(raw: str | None) -> int:
    if raw is None:
        return int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    if raw.lstrip("-").isdigit():
        return int(raw)
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ScheduleError(f"--now must be epoch milliseconds or ISO 8601: {raw!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _store_path() -> Path:
    return default_home() / "schedules.json"


def _schedule_row(schedule: Schedule) -> dict:
    return {
        "schedule_id": schedule.schedule_id,
        "cron": schedule.cron,
        "instruction": schedule.instruction,
        "enabled": schedule.enabled,
        "created_ms": schedule.created_ms,
        "next_run_ms": schedule.next_run_ms,
        "last_run_ms": schedule.last_run_ms,
        "run_count": schedule.run_count,
    }


def _cmd_add(args) -> int:
    scheduler = Scheduler(ScheduleStore(_store_path()))
    schedule = scheduler.add(args.schedule_id, args.cron, args.instruction,
                             now_ms=_parse_now(args.now))
    result = {"ok": True, "schedule": _schedule_row(schedule)}
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else
          f"added {schedule.schedule_id}: {schedule.cron} next {schedule.next_run_ms}")
    return 0


def _cmd_list(args) -> int:
    rows = [_schedule_row(s) for s in Scheduler(ScheduleStore(_store_path())).list()]
    if args.json:
        print(json.dumps({"schedules": rows}, indent=2, sort_keys=True))
    elif not rows:
        print("no schedules")
    else:
        for row in rows:
            print(f"{row['schedule_id']}\t{row['cron']}\tnext={row['next_run_ms']}")
    return 0


def _cmd_remove(args) -> int:
    removed = Scheduler(ScheduleStore(_store_path())).remove(args.schedule_id)
    result = {"ok": True, "removed": _schedule_row(removed)}
    print(json.dumps(result, indent=2, sort_keys=True) if args.json
          else f"removed {removed.schedule_id}")
    return 0


def _cmd_tick(args) -> int:
    result = Scheduler(ScheduleStore(_store_path())).tick(_parse_now(args.now))
    rows = [{"schedule_id": f.schedule_id, "due_ms": f.due_ms, "outcome": f.outcome,
             "next_run_ms": f.next_run_ms, "error_code": f.error_code} for f in result.fired]
    payload = {"now_ms": result.now_ms, "dry_run": True, "due": rows}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif not rows:
        print("no schedules due")
    else:
        for row in rows:
            print(f"due {row['schedule_id']}\tfrom {row['due_ms']}\t(outcome={row['outcome']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="savvy schedule",
                                     description="Durable cron schedules for governed Savvy runs.")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="add a schedule")
    add.add_argument("schedule_id")
    add.add_argument("cron")
    add.add_argument("--instruction", required=True)
    add.add_argument("--now", default=None)
    add.add_argument("--json", action="store_true")
    add.set_defaults(func=_cmd_add)
    listing = sub.add_parser("list", help="list schedules")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(func=_cmd_list)
    remove = sub.add_parser("remove", help="remove a schedule")
    remove.add_argument("schedule_id")
    remove.add_argument("--json", action="store_true")
    remove.set_defaults(func=_cmd_remove)
    tick = sub.add_parser("tick", help="report (never execute) schedules due now")
    tick.add_argument("--now", default=None)
    tick.add_argument("--json", action="store_true")
    tick.set_defaults(func=_cmd_tick)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ScheduleError as exc:
        print(f"savvy schedule: {exc.code}: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"savvy schedule: io_error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
