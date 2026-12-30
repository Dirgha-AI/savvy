"""Durable recurring schedules (5-field cron, UTC) for governed Savvy runs.

The scheduler decides *when*; it does not dispatch by itself. ``tick`` reports
due schedules, and only when the caller supplies a ``run`` callable does it
hand each due schedule to that callable and advance the schedule. Execution
therefore stays behind the caller's gate and task service; no runner means no
state change (dry-run default).

Cron subset: five whitespace-separated fields
``minute hour day-of-month month day-of-week`` evaluated in UTC. Each field
accepts ``*``, ``*/n``, ``a``, ``a-b``, ``a-b/n`` and comma lists; month and
weekday accept three-letter names. Day-of-week is Sunday=0 with 7 also Sunday.
Standard Vixie semantics apply when both day fields are restricted (OR).

Fail closed: a malformed expression, unknown value, corrupt store, or an
instruction that looks like a credential raises a typed error; a schedule is
never silently dropped and a due schedule fires at most once per tick.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .gate import is_credential_text
from .receipts import ReceiptLog

STORE_VERSION = 1
MAX_INSTRUCTION_CHARS = 2000
MAX_TICK_DAYS = 366 * 8
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_DOW_NAMES = {"sun": 7, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


class ScheduleError(ValueError):
    """Base class for every typed scheduler failure."""

    code = "schedule_error"


class CronError(ScheduleError):
    code = "invalid_cron"


class ScheduleStoreError(ScheduleError):
    code = "schedule_store_error"


class ScheduleNotFound(ScheduleError):
    code = "schedule_not_found"


class ScheduleExists(ScheduleError):
    code = "schedule_exists"


class ScheduleRefused(ScheduleError):
    code = "schedule_refused"


@dataclass(frozen=True)
class CronExpr:
    expression: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool


def _atom(text: str, lo: int, hi: int, names: dict[str, int]) -> int:
    raw = text.strip().lower()
    if not raw:
        raise CronError("empty cron value")
    if names and raw in names:
        return names[raw]
    if not raw.isdigit():
        raise CronError(f"invalid cron value: {text!r}")
    value = int(raw)
    if value < lo or value > hi:
        raise CronError(f"cron value out of range: {text!r}")
    return value


def _parse_field(text: str, lo: int, hi: int, *, names: dict[str, int] | None = None,
                 sunday_seven: bool = False) -> tuple[tuple[int, ...], bool]:
    text = text.strip()
    if not text:
        raise CronError("empty cron field")
    restricted = text != "*"
    values: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"empty list item in cron field: {text!r}")
        base, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) <= 0:
                raise CronError(f"invalid cron step: {part!r}")
            step = int(step_text)
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            left, _, right = base.partition("-")
            start = _atom(left, lo, hi, names or {})
            end = _atom(right, lo, hi, names or {})
            if start > end:
                raise CronError(f"reversed cron range: {part!r}")
        else:
            start = _atom(base, lo, hi, names or {})
            end = hi if step > 1 else start
        for value in range(start, end + 1, step):
            values.add(value)
    if sunday_seven:
        values = {0 if value == 7 else value for value in values}
    if not values:
        raise CronError(f"cron field matches nothing: {text!r}")
    return tuple(sorted(values)), restricted


def parse_cron(expression: str) -> CronExpr:
    if not isinstance(expression, str):
        raise CronError("cron expression must be a string")
    fields = expression.split()
    if len(fields) != 5:
        raise CronError("cron expression needs exactly 5 fields")
    minutes, _ = _parse_field(fields[0], 0, 59)
    hours, _ = _parse_field(fields[1], 0, 23)
    days, dom_restricted = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12, names=_MONTH_NAMES)
    weekdays, dow_restricted = _parse_field(
        fields[4], 0, 7, names=_DOW_NAMES, sunday_seven=True
    )
    return CronExpr(
        expression=" ".join(fields),
        minutes=minutes,
        hours=hours,
        days=frozenset(days),
        months=frozenset(months),
        weekdays=frozenset(weekdays),
        dom_restricted=dom_restricted,
        dow_restricted=dow_restricted,
    )


def _day_matches(expr: CronExpr, day: date) -> bool:
    dom_ok = day.day in expr.days
    dow_ok = ((day.weekday() + 1) % 7) in expr.weekdays
    if expr.dom_restricted and expr.dow_restricted:
        return dom_ok or dow_ok
    if expr.dom_restricted:
        return dom_ok
    if expr.dow_restricted:
        return dow_ok
    return True


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def matches(expr: CronExpr, moment: datetime) -> bool:
    moment = _as_utc(moment)
    return (
        moment.minute in expr.minutes
        and moment.hour in expr.hours
        and moment.month in expr.months
        and _day_matches(expr, moment.date())
    )


def next_after(expr: CronExpr, moment: datetime) -> datetime:
    """First occurrence strictly after ``moment`` (minute resolution, UTC)."""
    base = _as_utc(moment).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for offset in range(MAX_TICK_DAYS):
        day = base.date() + timedelta(days=offset)
        if day.month not in expr.months or not _day_matches(expr, day):
            continue
        for hour in expr.hours:
            if offset == 0 and hour < base.hour:
                continue
            lowest_minute = base.minute if (offset == 0 and hour == base.hour) else 0
            for minute in expr.minutes:
                if minute < lowest_minute:
                    continue
                return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
    raise CronError("cron expression has no occurrence in the search window")


def validate_schedule_id(schedule_id: str) -> str:
    if not isinstance(schedule_id, str) or not _ID_RE.match(schedule_id):
        raise ScheduleError("schedule id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    return schedule_id


@dataclass(frozen=True)
class Schedule:
    schedule_id: str
    instruction: str
    cron: str
    enabled: bool = True
    created_ms: int = 0
    next_run_ms: int = 0
    last_run_ms: int | None = None
    run_count: int = 0

    def to_dict(self) -> dict:
        return {
            "schedule_id": self.schedule_id,
            "instruction": self.instruction,
            "cron": self.cron,
            "enabled": self.enabled,
            "created_ms": self.created_ms,
            "next_run_ms": self.next_run_ms,
            "last_run_ms": self.last_run_ms,
            "run_count": self.run_count,
        }

    @classmethod
    def from_dict(cls, raw: object) -> "Schedule":
        if not isinstance(raw, dict):
            raise ScheduleStoreError("schedule row is not an object")
        try:
            schedule = cls(
                schedule_id=validate_schedule_id(raw["schedule_id"]),
                instruction=str(raw["instruction"]),
                cron=str(raw["cron"]),
                enabled=bool(raw.get("enabled", True)),
                created_ms=int(raw.get("created_ms", 0)),
                next_run_ms=int(raw.get("next_run_ms", 0)),
                last_run_ms=(None if raw.get("last_run_ms") is None else int(raw["last_run_ms"])),
                run_count=int(raw.get("run_count", 0)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ScheduleStoreError(f"invalid schedule row: {exc}") from exc
        try:
            parse_cron(schedule.cron)
        except CronError as exc:
            raise ScheduleStoreError("stored schedule has an invalid cron") from exc
        if not schedule.instruction.strip() or len(schedule.instruction) > MAX_INSTRUCTION_CHARS:
            raise ScheduleStoreError("stored schedule has an invalid instruction")
        return schedule


class ScheduleStore:
    """Single-file schedule store with atomic replace and 0600 permissions."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[Schedule]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ScheduleStoreError(f"cannot read schedule store: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") != STORE_VERSION:
            raise ScheduleStoreError("unsupported schedule store format")
        rows = data.get("schedules")
        if not isinstance(rows, list):
            raise ScheduleStoreError("schedule store is missing its schedule list")
        return [Schedule.from_dict(row) for row in rows]

    def save(self, schedules: list[Schedule]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": STORE_VERSION, "schedules": [s.to_dict() for s in schedules]}
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, sort_keys=True, indent=2)
            fh.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)


@dataclass(frozen=True)
class FiredRun:
    schedule_id: str
    due_ms: int
    outcome: str
    next_run_ms: int
    error_code: str | None = None


@dataclass(frozen=True)
class TickResult:
    now_ms: int
    fired: tuple[FiredRun, ...]


class Scheduler:
    """Add, list, remove and tick durable schedules; execute only via ``run``."""

    def __init__(self, store: ScheduleStore, *, receipts: ReceiptLog | None = None,
                 run: Callable[[Schedule], object] | None = None) -> None:
        self.store = store
        self.receipts = receipts
        self.run = run

    def add(self, schedule_id: str, cron: str, instruction: str, *, now_ms: int,
            enabled: bool = True) -> Schedule:
        validate_schedule_id(schedule_id)
        expr = parse_cron(cron)
        if not isinstance(instruction, str) or not instruction.strip():
            raise ScheduleRefused("instruction must be a non-empty string")
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            raise ScheduleRefused("instruction is too long")
        if is_credential_text(instruction):
            raise ScheduleRefused("instruction looks like a credential")
        now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
        schedule = Schedule(
            schedule_id=schedule_id,
            instruction=instruction,
            cron=expr.expression,
            enabled=bool(enabled),
            created_ms=int(now_ms),
            next_run_ms=int(next_after(expr, now).timestamp() * 1000),
        )
        schedules = self.store.load()
        if any(existing.schedule_id == schedule_id for existing in schedules):
            raise ScheduleExists(f"schedule already exists: {schedule_id}")
        schedules.append(schedule)
        self.store.save(schedules)
        return schedule

    def remove(self, schedule_id: str) -> Schedule:
        schedules = self.store.load()
        kept = [s for s in schedules if s.schedule_id != schedule_id]
        if len(kept) == len(schedules):
            raise ScheduleNotFound(f"no such schedule: {schedule_id}")
        self.store.save(kept)
        return next(s for s in schedules if s.schedule_id == schedule_id)

    def list(self) -> list[Schedule]:
        return sorted(self.store.load(), key=lambda s: (s.next_run_ms, s.schedule_id))

    def due(self, now_ms: int) -> list[Schedule]:
        return [s for s in self.list() if s.enabled and s.next_run_ms <= int(now_ms)]

    def tick(self, now_ms: int, *, run: Callable[[Schedule], object] | None = None) -> TickResult:
        runner = run if run is not None else self.run
        schedules = self.store.load()
        fired: list[FiredRun] = []
        changed = False
        now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
        for index in sorted(
            range(len(schedules)),
            key=lambda i: (schedules[i].next_run_ms, schedules[i].schedule_id),
        ):
            schedule = schedules[index]
            if not schedule.enabled or schedule.next_run_ms > int(now_ms):
                continue
            due_ms = schedule.next_run_ms
            if runner is None:
                fired.append(FiredRun(schedule.schedule_id, due_ms, "dry_run", due_ms))
                continue
            error_code: str | None = None
            try:
                runner(schedule)
                outcome = "ok"
            except Exception as exc:  # a failed run is receipted, never retried in the same tick
                outcome = "error"
                error_code = str(getattr(exc, "code", type(exc).__name__))[:64]
            expr = parse_cron(schedule.cron)
            next_ms = int(next_after(expr, now).timestamp() * 1000)
            schedules[index] = replace(
                schedule,
                next_run_ms=next_ms,
                last_run_ms=int(now_ms),
                run_count=schedule.run_count + 1,
            )
            changed = True
            fired.append(FiredRun(schedule.schedule_id, due_ms, outcome, next_ms, error_code))
            if self.receipts is not None:
                self.receipts.append("schedule.fire", {
                    "schedule_id": schedule.schedule_id,
                    "cron": schedule.cron,
                    "due_ms": due_ms,
                    "now_ms": int(now_ms),
                    "outcome": outcome,
                    "error_code": error_code,
                    "next_run_ms": next_ms,
                    "run_count": schedule.run_count + 1,
                    "instruction_sha256": hashlib.sha256(
                        schedule.instruction.encode("utf-8")
                    ).hexdigest(),
                    "instruction_chars": len(schedule.instruction),
                })
        if changed:
            self.store.save(schedules)
        return TickResult(now_ms=int(now_ms), fired=tuple(fired))
