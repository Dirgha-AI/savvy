"""Validation of an existing database before the store will use it.

The whole point is to fail closed *before* the first read or write: a database
that SQLite would happily open can still be logically broken (missing table,
unknown schema version, a JSON column holding a string, a state value this
build cannot transition). Detecting that here turns a mid-operation crash into
one explicit ``StoreCorruptError`` with a quarantine path.
"""
from __future__ import annotations

import json
import sqlite3

from .constants import ALL_STATE_VALUES, APPROVAL_DECISION_VALUES
from .db import fetch_all
from .errors import StoreCorruptError
from .migrations import (
    assert_supported_schema_version,
    read_approval_secret,
    read_meta_rows,
)
from .schema import REQUIRED_TABLES


class StoreValidation:
    """Mixin: integrity, table, version and JSON-column checks."""

    def _validate_existing(self, conn: sqlite3.Connection) -> None:
        rows = fetch_all(conn, "PRAGMA integrity_check")
        if [tuple(row) for row in rows] != [("ok",)]:
            raise StoreCorruptError("integrity_check failed")
        tables = {
            str(row[0])
            for row in fetch_all(
                conn, "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = REQUIRED_TABLES - tables
        if missing:
            raise StoreCorruptError(f"missing tables: {sorted(missing)}")
        meta = read_meta_rows(conn)
        assert_supported_schema_version(meta)
        # Presence and shape of the secret is checked here, but the value is
        # only handed out by ``get_secret`` so a caller cannot hold it by
        # accident.
        read_approval_secret(meta)
        self._validate_task_rows(conn)
        self._validate_event_rows(conn)
        self._validate_approval_rows(conn)

    @staticmethod
    def _validate_task_rows(conn: sqlite3.Connection) -> None:
        rows = fetch_all(
            conn,
            "SELECT task_id, state, pending_requests, answered_requests, "
            "pending_inputs FROM tasks",
        )
        for row in rows:
            if str(row["state"]) not in ALL_STATE_VALUES:
                raise StoreCorruptError(
                    f"task {row['task_id']!r} has invalid state {row['state']!r}"
                )
            for column in ("pending_requests", "answered_requests"):
                if not isinstance(json.loads(row[column]), list):
                    raise StoreCorruptError(f"malformed tasks.{column}")
            if not isinstance(json.loads(row["pending_inputs"]), dict):
                raise StoreCorruptError("malformed tasks.pending_inputs")

    @staticmethod
    def _validate_event_rows(conn: sqlite3.Connection) -> None:
        for row in fetch_all(conn, "SELECT data FROM events"):
            if not isinstance(json.loads(row["data"]), dict):
                raise StoreCorruptError("malformed events.data")

    @staticmethod
    def _validate_approval_rows(conn: sqlite3.Connection) -> None:
        rows = fetch_all(
            conn,
            "SELECT decision, result_json FROM approvals UNION ALL "
            "SELECT decision, result_json FROM approval_decisions",
        )
        for row in rows:
            if str(row["decision"]) not in APPROVAL_DECISION_VALUES:
                raise StoreCorruptError(
                    f"invalid approval decision {row['decision']!r}"
                )
            if row["result_json"] is not None:
                if not isinstance(json.loads(row["result_json"]), dict):
                    raise StoreCorruptError("malformed approval result JSON")


__all__ = ["StoreValidation"]
