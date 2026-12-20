"""The append-only event log and its retention policy.

Event ids are unique per task and ``seq`` is allocated inside the caller's
``BEGIN IMMEDIATE`` transaction, so a replayed ``event_id`` returns the stored
record (idempotent retry) while a replayed id with a different payload fails
closed. Retention never renumbers sequences: after pruning, gaps only appear at
the start of a task's log, which keeps ``seq`` a valid idempotency key.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from ..noca_tasks import MAX_EVENT_BYTES, sanitize_event_data
from .constants import MAX_EVENT_ID_CHARS, TERMINAL_STATE_VALUES
from .db import execute, execute_rowcount, fetch_all, fetch_one
from .errors import EventConflictError, PersistenceError
from .tasks import upsert_task


def event_record(
    task_id: str, seq: int, event_id: str, kind: str, ts: float,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "seq": int(seq),
        "task_id": task_id,
        "kind": kind,
        "ts": float(ts),
        "event_id": event_id,
        "data": dict(data),
    }


def row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": int(row["seq"]),
        "task_id": str(row["task_id"]),
        "kind": str(row["kind"]),
        "ts": float(row["ts"]),
        "event_id": str(row["event_id"]),
        "data": dict(json.loads(row["data"])),
    }


def validate_event_id(event_id: Any) -> str | None:
    if event_id is None:
        return None
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id must be a non-empty string")
    event_id = event_id.strip()
    if len(event_id) > MAX_EVENT_ID_CHARS:
        raise ValueError(f"event_id exceeds {MAX_EVENT_ID_CHARS} characters")
    return event_id


def insert_event(
    conn: sqlite3.Connection,
    task_id: str,
    kind: str,
    parsed_data: Mapping[str, Any],
    timestamp: float,
    event_id: str | None,
) -> tuple[dict[str, Any], bool]:
    """Append one event; ``(record, created)`` where ``created`` is False on retry."""
    if event_id is not None:
        row = fetch_one(
            conn,
            "SELECT * FROM events WHERE task_id = ? AND event_id = ?",
            (task_id, event_id),
        )
        if row is not None:
            if str(row["kind"]) != kind \
                    or json.loads(row["data"]) != dict(parsed_data):
                raise EventConflictError("event_id reused with a different payload")
            return row_to_event(row), False
    row = fetch_one(
        conn,
        "SELECT COALESCE(MAX(seq), -1) AS max_seq FROM events WHERE task_id = ?",
        (task_id,),
    )
    seq = int(row["max_seq"]) + 1
    final_event_id = event_id if event_id is not None else f"{task_id}:{seq}"
    record = event_record(task_id, seq, final_event_id, kind, timestamp, parsed_data)
    encoded = json.dumps(record, sort_keys=True, ensure_ascii=True)
    if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
        raise PersistenceError("event exceeds the size limit")
    execute(
        conn,
        "INSERT INTO events (task_id, seq, event_id, kind, ts, data) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, seq, final_event_id, kind, timestamp,
         json.dumps(parsed_data, sort_keys=True, ensure_ascii=True)),
    )
    return record, True


def advance_snapshot(
    snapshot: Mapping[str, Any], record: Mapping[str, Any], timestamp: float,
) -> dict[str, Any]:
    """Copy a snapshot forward over a freshly appended event.

    ``event_count`` and ``last_event_seq`` only move forward, so replaying an
    event never rewinds the counters the service reports.
    """
    updated = dict(snapshot)
    updated["task_id"] = record["task_id"]
    updated["event_count"] = max(
        int(updated.get("event_count") or 0) + 1, int(record["seq"]) + 1
    )
    updated["last_event_seq"] = max(
        int(updated.get("last_event_seq", -1)), int(record["seq"])
    )
    updated["updated_at"] = timestamp
    return updated


def prune_task_events(
    conn: sqlite3.Connection, task_id: str, max_events: int,
) -> int:
    row = fetch_one(
        conn, "SELECT COUNT(*) AS count FROM events WHERE task_id = ?", (task_id,)
    )
    if int(row["count"]) <= max_events:
        return 0
    cutoff_row = fetch_one(
        conn,
        "SELECT seq FROM events WHERE task_id = ? ORDER BY seq DESC "
        "LIMIT 1 OFFSET ?",
        (task_id, max_events),
    )
    if cutoff_row is None:
        return 0
    return execute_rowcount(
        conn,
        "DELETE FROM events WHERE task_id = ? AND seq <= ?",
        (task_id, int(cutoff_row["seq"])),
    )


def prune_terminal_tasks(conn: sqlite3.Connection, max_terminal: int) -> int:
    """Drop the oldest terminal tasks and everything that references them."""
    placeholders = ",".join("?" for _ in TERMINAL_STATE_VALUES)
    rows = fetch_all(
        conn,
        f"SELECT task_id FROM tasks WHERE state IN ({placeholders}) "
        "ORDER BY updated_at DESC, rowid DESC LIMIT -1 OFFSET ?",
        (*TERMINAL_STATE_VALUES, max_terminal),
    )
    removed = 0
    for row in rows:
        task_id = str(row["task_id"])
        execute(conn, "DELETE FROM events WHERE task_id = ?", (task_id,))
        execute(conn, "DELETE FROM transitions WHERE task_id = ?", (task_id,))
        execute(
            conn,
            "DELETE FROM approval_decisions WHERE task_id = ? "
            "OR approval_id IN (SELECT approval_id FROM approvals "
            "WHERE task_id = ?)",
            (task_id, task_id),
        )
        execute(conn, "DELETE FROM approvals WHERE task_id = ?", (task_id,))
        execute(conn, "DELETE FROM tasks WHERE task_id = ?", (task_id,))
        removed += 1
    return removed


class EventLog:
    """Mixin: append, transition, read and prune events."""

    _validate_event_id = staticmethod(validate_event_id)
    _event_record = staticmethod(event_record)
    _row_to_event = staticmethod(row_to_event)

    def _insert_event_conn(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        kind: str,
        parsed_data: Mapping[str, Any],
        timestamp: float,
        event_id: str | None,
    ) -> tuple[dict[str, Any], bool]:
        return insert_event(conn, task_id, kind, parsed_data, timestamp, event_id)

    def _prune_task_events_conn(
        self, conn: sqlite3.Connection, task_id: str, max_events: int,
    ) -> int:
        return prune_task_events(conn, task_id, max_events)

    def _prune_terminal_tasks_conn(
        self, conn: sqlite3.Connection, max_terminal: int,
    ) -> int:
        return prune_terminal_tasks(conn, max_terminal)

    def append_event(
        self,
        task_id: str,
        kind: str,
        data: Mapping[str, Any],
        *,
        event_id: str | None = None,
        ts: float | None = None,
        task_snapshot: Mapping[str, Any] | None = None,
        return_created: bool = False,
    ) -> Any:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind must be a non-empty string")
        kind = kind.strip()
        if not isinstance(data, Mapping):
            raise TypeError("event data must be a mapping")
        event_id = validate_event_id(event_id)
        sanitized = sanitize_event_data(data)
        timestamp = round(float(ts if ts is not None else self._clock()), 3)

        def operation(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            record, created = insert_event(
                conn, task_id, kind, sanitized, timestamp, event_id
            )
            if created:
                if task_snapshot is not None:
                    upsert_task(
                        conn, advance_snapshot(task_snapshot, record, timestamp)
                    )
                prune_task_events(conn, task_id, self.max_events_per_task)
            return record, created

        record, created = self._run_write(operation)
        return (record, created) if return_created else record

    def apply_transition(
        self,
        task_id: str,
        from_state: str,
        to_state: str,
        event: str,
        event_kind: str,
        data: Mapping[str, Any],
        *,
        reason_code: str = "",
        event_id: str | None = None,
        ts: float | None = None,
        task_snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically record a state transition, its event and task snapshot."""
        for name, value in (("task_id", task_id), ("from_state", from_state),
                            ("to_state", to_state), ("event", event),
                            ("event_kind", event_kind)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(data, Mapping):
            raise TypeError("event data must be a mapping")
        event_id = validate_event_id(event_id)
        sanitized = sanitize_event_data(data)
        timestamp = round(float(ts if ts is not None else self._clock()), 3)
        reason = str(reason_code or "")[:64]
        kind = event_kind.strip()

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            # A replayed transition must not write a second transition row.
            if event_id is not None:
                existing = fetch_one(
                    conn,
                    "SELECT * FROM events WHERE task_id = ? AND event_id = ?",
                    (task_id, event_id),
                )
                if existing is not None:
                    if str(existing["kind"]) != kind \
                            or json.loads(existing["data"]) != dict(sanitized):
                        raise EventConflictError(
                            "event_id reused with a different payload"
                        )
                    return row_to_event(existing)
            execute(
                conn,
                "INSERT INTO transitions (task_id, from_state, to_state, event, "
                "reason_code, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, from_state, to_state, event, reason, timestamp),
            )
            record, created = insert_event(
                conn, task_id, kind, sanitized, timestamp, event_id
            )
            if created and task_snapshot is not None:
                snapshot = advance_snapshot(task_snapshot, record, timestamp)
                snapshot["state"] = to_state
                upsert_task(conn, snapshot)
            prune_task_events(conn, task_id, self.max_events_per_task)
            return record

        return self._run_write(operation)

    def events(
        self, task_id: str | None = None, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if limit is not None and (not isinstance(limit, int)
                                  or isinstance(limit, bool) or limit < 0):
            raise ValueError("limit must be an integer >= 0")
        if task_id is None:
            rows = self._query("SELECT * FROM events ORDER BY rowid")
        else:
            rows = self._query(
                "SELECT * FROM events WHERE task_id = ? ORDER BY seq", (task_id,)
            )
        events = [row_to_event(row) for row in rows]
        if limit is not None:
            events = events[-limit:] if limit else []
        return events

    def prune(
        self,
        *,
        max_events_per_task: int | None = None,
        max_terminal_tasks: int | None = None,
    ) -> dict[str, int]:
        event_cap = (self.max_events_per_task
                     if max_events_per_task is None else int(max_events_per_task))
        task_cap = (self.max_terminal_tasks
                    if max_terminal_tasks is None else int(max_terminal_tasks))
        if event_cap <= 0:
            raise ValueError("max_events_per_task must be positive")
        if task_cap <= 0:
            raise ValueError("max_terminal_tasks must be positive")

        def operation(conn: sqlite3.Connection) -> dict[str, int]:
            removed_events = 0
            for row in fetch_all(conn, "SELECT task_id FROM tasks ORDER BY rowid"):
                removed_events += prune_task_events(
                    conn, str(row["task_id"]), event_cap
                )
            return {
                "events": removed_events,
                "tasks": prune_terminal_tasks(conn, task_cap),
            }

        return self._run_write(operation)
