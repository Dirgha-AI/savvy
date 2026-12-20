"""Compatibility shim for the durable task store.

The implementation moved to :mod:`savvy.task_store` (see that package's
``AGENTS.md``) when this module passed the 800-line ceiling. This module stays
so ``from savvy.task_persistence import X`` keeps working; it holds no logic of
its own and must not grow any - add new code to the package instead.
"""
from __future__ import annotations

from .task_store import (
    ALL_STATE_VALUES,
    DEFAULT_MAX_EVENTS_PER_TASK,
    DEFAULT_MAX_TERMINAL_TASKS,
    MAX_APPROVAL_ID_CHARS,
    MAX_EVENT_ID_CHARS,
    SCHEMA_VERSION,
    TERMINAL_STATE_VALUES,
    ApprovalActionMismatchError,
    ApprovalConflictError,
    ApprovalRecords,
    EventConflictError,
    EventLog,
    PersistenceError,
    StoreCorruptError,
    StoreLifecycle,
    StoreValidation,
    TaskAlreadyExistsError,
    TaskPersistence,
    TaskRecords,
    TrackedConnection,
    live_connections,
    open_connection_count,
)
from .task_store.constants import DB_FILENAME, SQLITE_HEADER
from .task_store.schema import REQUIRED_TABLES, SCHEMA_STATEMENTS
from .task_store.db import chmod_0600, init_lock

# Private names some in-tree callers reach for; kept as aliases so the split did
# not change the module's namespace.
_SCHEMA = SCHEMA_STATEMENTS
_REQUIRED_TABLES = REQUIRED_TABLES
_chmod_0600 = chmod_0600
_init_lock = init_lock

__all__ = [
    "ALL_STATE_VALUES",
    "ApprovalActionMismatchError",
    "ApprovalConflictError",
    "ApprovalRecords",
    "DB_FILENAME",
    "DEFAULT_MAX_EVENTS_PER_TASK",
    "DEFAULT_MAX_TERMINAL_TASKS",
    "EventConflictError",
    "EventLog",
    "MAX_APPROVAL_ID_CHARS",
    "MAX_EVENT_ID_CHARS",
    "PersistenceError",
    "SCHEMA_VERSION",
    "SQLITE_HEADER",
    "StoreCorruptError",
    "StoreLifecycle",
    "StoreValidation",
    "TERMINAL_STATE_VALUES",
    "TaskAlreadyExistsError",
    "TaskPersistence",
    "TaskRecords",
    "TrackedConnection",
    "live_connections",
    "open_connection_count",
]
