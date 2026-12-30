# Schedules

Savvy can hold recurring schedules and report which runs are due. The
scheduler decides *when*, never *what*: a due entry is handed to the caller's
runner only when one is supplied, so every run still goes through the gate and
the task service.

## Cron subset

Five whitespace-separated fields in UTC: `minute hour day-of-month month day-of-week`.

- `*` wildcard, `*/n` step, `a`, `a-b`, `a-b/n`, comma lists.
- Names accepted for month (`jan`..`dec`) and weekday (`sun`..`sat`); Sunday is 0, `7` is also Sunday.
- Both day fields restricted → OR (standard Vixie cron).
- Invalid expressions raise `CronError` (`invalid_cron`); there is no implicit fallback.

## Store and paths

- Store: `$SAVVY_HOME/schedules.json` (default `~/.savvy/schedules.json`), atomic write, mode `0600`.
- Receipts: `$SAVVY_HOME/receipts/schedules.jsonl` when a `ReceiptLog` is passed; payloads carry the instruction hash and length, never the text.
- A corrupt store fails closed (`ScheduleStoreError`) and is never silently reset.

## Library

```python
from pathlib import Path
from savvy.receipts import ReceiptLog
from savvy.scheduler import ScheduleStore, Scheduler

home = Path("~/.savvy").expanduser()
scheduler = Scheduler(
    ScheduleStore(home / "schedules.json"),
    receipts=ReceiptLog(home / "receipts" / "schedules.jsonl"),
)
scheduler.add("morning-email", "0 9 * * 1-5", "open mail", now_ms=1_800_000_000_000)
scheduler.tick(now_ms)                                   # dry run: reports due, changes nothing
scheduler.tick(now_ms, run=lambda s: tasks.start(s))     # executes through the caller
```

`tick` fires each due schedule at most once. A runner error is receipted with
outcome `error` and the schedule still advances, so a failing task cannot hot-loop.

## CLI

```bash
savvy schedule add morning-email "0 9 * * 1-5" --instruction "open mail"
savvy schedule list
savvy schedule tick --now 2026-12-30T09:00:00Z --json
savvy schedule remove morning-email
```

`savvy schedule tick` is always a dry run. Errors print `<code>: <message>` and
exit 1. `--now` takes epoch milliseconds or ISO 8601 (UTC assumed without offset).
