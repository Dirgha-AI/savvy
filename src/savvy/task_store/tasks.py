"""Task snapshots: normalisation, upsert, load and transition history.

A snapshot is the service's in-memory view of one task flattened to the columns
in the ``tasks`` table. Normalisation happens before every write so the columns
are always JSON-encodable and the monotonic counters cannot go backwards.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from ..noca_tasks import sanitize_event_data
from .db import execute, fetch_all, fetch_one
from .errors import PersistenceError, TaskAlreadyExistsError
from .schema import TASK_INSERT_SQL, TASK_UPSERT_SQL


def normalize_task(task: Mapping[str, Any]) -> dict[str, Any]:
    """Coerce a caller's snapshot into the exact column shapes we store."""
    if not isinstance(task, Mapping):
        raise ValueError("task snapshot must be a mapping")
    task_id = task.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id is required")
    state = task.get("state")
    state_value = state.value if hasattr(state, "value") else str(state or "")
    if not state_value:
        raise ValueError("state is required")
    pending_inputs = task.get("pending_inputs") or {}
    if not isinstance(pending_inputs, Mapping):
        raise ValueError("pending_inputs must be a mapping")
    return {
        "task_id": task_id,
        "goal": str(task.get("goal") or ""),
        "state": state_value,
        "created_at": round(float(task.get("created_at") or 0.0), 3),
        "updated_at": round(float(task.get("updated_at") or 0.0), 3),
        "event_count": int(task.get("event_count") or 0),
        "last_event_seq": int(task.get("last_event_seq", -1)),
        "pending_requests": sorted(
            str(item) for item in (task.get("pending_requests") or ())
        ),
        "answered_requests": sorted(
            str(item) for item in (task.get("answered_requests") or ())
        ),
        "pending_inputs": {
            str(key): dict(value) if isinstance(value, Mapping) else value
            for key, value in pending_inputs.items()
        },
        "action_count": int(task.get("action_count") or 0),
        "screenshot_count": int(task.get("screenshot_count") or 0),
        "recovered_at": task.get("recovered_at"),
    }


def task_row_values(normalized: Mapping[str, Any]) -> tuple[Any, ...]:
    """The parameter tuple for both the INSERT and the UPSERT statement."""
    return (
        normalized["task_id"], normalized["goal"], normalized["state"],
        normalized["created_at"], normalized["updated_at"],
        normalized["event_count"], normalized["last_event_seq"],
        json.dumps(normalized["pending_requests"], ensure_ascii=True),
        json.dumps(normalized["answered_requests"], ensure_ascii=True),
        json.dumps(normalized["pending_inputs"], sort_keys=True, ensure_ascii=True),
        normalized["action_count"], normalized["screenshot_count"],
        normalized["recovered_at"],
    )


def upsert_task(conn: sqlite3.Connection, task: Mapping[str, Any]) -> None:
    """Insert or merge a snapshot; monotonic counters never decrease."""
    normalized = normalize_task(task)
    execute(conn, TASK_UPSERT_SQL, task_row_values(normalized))


def insert_task(conn: sqlite3.Connection, normalized: Mapping[str, Any]) -> None:
    """Insert a snapshot, refusing an existing id.

    Deliberately not an upsert: creation must be unique, and letting SQLite
    enforce that inside ``BEGIN IMMEDIATE`` closes the race between two
    processes creating the same id.
    """
    try:
        execute(conn, TASK_INSERT_SQL, task_row_values(normalized))
    except sqlite3.IntegrityError:
        raise TaskAlreadyExistsError(
            f"task {normalized['task_id']!r} already exists"
        ) from None


def row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_id": str(row["task_id"]),
        "goal": str(row["goal"]),
        "state": str(row["state"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "event_count": int(row["event_count"]),
        "last_event_seq": int(row["last_event_seq"]),
        "pending_requests": list(json.loads(row["pending_requests"])),
        "answered_requests": list(json.loads(row["answered_requests"])),
        "pending_inputs": dict(json.loads(row["pending_inputs"])),
        "action_count": int(row["action_count"]),
        "screenshot_count": int(row["screenshot_count"]),
        "recovered_at": row["recovered_at"],
    }


class TaskRecords:
    """Mixin: task snapshot reads and writes."""

    # Kept as class attributes so existing internal callers that reach
    # ``TaskPersistence._normalize_task`` keep working after the split.
    _normalize_task = staticmethod(normalize_task)
    _upsert_task = staticmethod(upsert_task)
    _row_to_task = staticmethod(row_to_task)

    def save_task(self, task: Mapping[str, Any]) -> dict[str, Any]:
        normalized = normalize_task(task)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            upsert_task(conn, normalized)
            self._prune_terminal_tasks_conn(conn, self.max_terminal_tasks)
            return normalized

        return self._run_write(operation)

    def create_task(
        self,
        task: Mapping[str, Any],
        event_kind: str,
        data: Mapping[str, Any],
        *,
        event_id: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Atomically insert a new task and its creation event.

        Raises :class:`TaskAlreadyExistsError` if the task id is already
        present, so two processes racing to create the same id cannot both
        succeed.
        """
        snapshot = normalize_task(task)
        task_id = snapshot["task_id"]
        if not isinstance(event_kind, str) or not event_kind.strip():
            raise ValueError("event_kind must be a non-empty string")
        event_kind = event_kind.strip()
        if not isinstance(data, Mapping):
            raise TypeError("event data must be a mapping")
        event_id = self._validate_event_id(event_id)
        sanitized = sanitize_event_data(data)
        timestamp = round(float(ts if ts is not None else self._clock()), 3)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            if fetch_one(
                conn, "SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)
            ) is not None:
                raise TaskAlreadyExistsError(f"task {task_id!r} already exists")
            if event_id is not None and fetch_one(
                conn,
                "SELECT 1 FROM events WHERE task_id = ? AND event_id = ?",
                (task_id, event_id),
            ) is not None:
                raise TaskAlreadyExistsError(f"task {task_id!r} already exists")
            record, _created = self._insert_event_conn(
                conn, task_id, event_kind, sanitized, timestamp, event_id
            )
            snapshot["event_count"] = max(
                int(snapshot.get("event_count") or 0), int(record["seq"]) + 1
            )
            snapshot["last_event_seq"] = max(
                int(snapshot.get("last_event_seq", -1)), int(record["seq"])
            )
            snapshot["updated_at"] = timestamp
            insert_task(conn, snapshot)
            self._prune_task_events_conn(conn, task_id, self.max_events_per_task)
            self._prune_terminal_tasks_conn(conn, self.max_terminal_tasks)
            return record

        return self._run_write(operation)

    def load_tasks(self) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM tasks ORDER BY rowid")
        try:
            return [row_to_task(row) for row in rows]
        except (ValueError, TypeError, sqlite3.Error) as exc:
            raise PersistenceError(f"task snapshot malformed: {exc}") from None

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        if not isinstance(task_id, str) or not task_id:
            return None
        row = self._query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        return row_to_task(row) if row is not None else None

    def task_exists(self, task_id: str) -> bool:
        return self.get_task(task_id) is not None

    def transitions(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id is None:
            rows = self._query("SELECT * FROM transitions ORDER BY id")
        else:
            rows = self._query(
                "SELECT * FROM transitions WHERE task_id = ? ORDER BY id",
                (task_id,),
            )
        return [
            {
                "id": int(row["id"]),
                "task_id": str(row["task_id"]),
                "from_state": str(row["from_state"]),
                "to_state": str(row["to_state"]),
                "event": str(row["event"]),
                "reason_code": str(row["reason_code"]),
                "ts": float(row["ts"]),
            }
            for row in rows
        ]


__all__ = [
    "TaskRecords", "normalize_task", "task_row_values", "upsert_task",
    "insert_task", "row_to_task",
]
