"""Typed task-store failures.

Every error carries a stable ``code`` so the CLI/HTTP layers can map a refusal
without string matching. Callers are expected to fail closed on all of them.
"""
from __future__ import annotations

from pathlib import Path


class PersistenceError(RuntimeError):
    """Base durable-store failure (fail closed)."""

    code = "task_store_error"


class StoreCorruptError(PersistenceError):
    """The database is corrupt or partially written (already quarantined)."""

    code = "task_store_corrupt"

    def __init__(self, message: str, *, quarantine_path: Path | str | None = None):
        super().__init__(message)
        self.quarantine_path = quarantine_path


class EventConflictError(PersistenceError):
    """An event id was replayed with a different kind or payload."""

    code = "event_conflict"


class TaskAlreadyExistsError(PersistenceError):
    """A task id already exists in the durable store."""

    code = "task_exists"


class ApprovalConflictError(PersistenceError):
    """An approval id already holds a different decision."""

    code = "approval_conflict"


class ApprovalActionMismatchError(PersistenceError):
    """An approval id is bound to a different action hash."""

    code = "approval_action_mismatch"
