"""Durable SQLite storage for tasks, transitions, events and approvals.

Public surface re-exported here; :mod:`savvy.task_persistence` is a thin
compatibility shim over this package so existing imports keep working.

Module map:

* ``constants``  - filenames, limits, state vocabularies (leaf module)
* ``errors``     - typed fail-closed failures with stable ``code`` values
* ``schema``     - the DDL and required-table set
* ``migrations`` - schema version + approval secret handling
* ``db``         - connection lifecycle: open, checkpoint, close, transactions
* ``validation`` - integrity and JSON-column checks on an existing file
* ``tasks``      - task snapshots and transition history
* ``events``     - append-only event log + retention policy
* ``approvals``  - approval decisions and the decision audit log
* ``store``      - the composed ``TaskPersistence`` class
"""
from __future__ import annotations

from .approvals import ApprovalRecords
from .constants import (
    ALL_STATE_VALUES,
    DB_FILENAME,
    DEFAULT_MAX_EVENTS_PER_TASK,
    DEFAULT_MAX_TERMINAL_TASKS,
    MAX_APPROVAL_ID_CHARS,
    MAX_EVENT_ID_CHARS,
    SQLITE_HEADER,
    TERMINAL_STATE_VALUES,
)
from .db import TrackedConnection, live_connections, open_connection_count
from .errors import (
    ApprovalActionMismatchError,
    ApprovalConflictError,
    EventConflictError,
    PersistenceError,
    StoreCorruptError,
    TaskAlreadyExistsError,
)
from .migrations import SCHEMA_VERSION
from .tasks import TaskRecords
from .events import EventLog
from .validation import StoreValidation
from .store import TaskPersistence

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

from .db import StoreLifecycle  # noqa: E402  (kept last: avoids a cycle warning)
