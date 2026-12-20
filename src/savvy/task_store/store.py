"""Assembly point for the task store.

``TaskPersistence`` is the only public class: it composes the four cohesive
mixins (lifecycle, validation, task records, event log, approvals) into the
single object that :mod:`savvy.task_service` uses. Keeping the composition here
means each mixin module stays small enough to read in one screen while the
public surface is exactly what it was before the split.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from .approvals import ApprovalRecords
from .constants import (
    DEFAULT_MAX_EVENTS_PER_TASK,
    DEFAULT_MAX_TERMINAL_TASKS,
    LOCK_SUFFIX,
)
from .db import StoreLifecycle, init_lock
from .errors import PersistenceError
from .events import EventLog
from .tasks import TaskRecords
from .validation import StoreValidation


class TaskPersistence(
    StoreLifecycle, StoreValidation, TaskRecords, EventLog, ApprovalRecords,
):
    """SQLite-backed task snapshot, transition, event and approval store."""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] | None = None,
        max_events_per_task: int = DEFAULT_MAX_EVENTS_PER_TASK,
        max_terminal_tasks: int = DEFAULT_MAX_TERMINAL_TASKS,
    ) -> None:
        if not isinstance(max_events_per_task, int) \
                or isinstance(max_events_per_task, bool) \
                or max_events_per_task <= 0:
            raise ValueError("max_events_per_task must be a positive integer")
        if not isinstance(max_terminal_tasks, int) \
                or isinstance(max_terminal_tasks, bool) \
                or max_terminal_tasks <= 0:
            raise ValueError("max_terminal_tasks must be a positive integer")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or time.time
        self.max_events_per_task = max_events_per_task
        self.max_terminal_tasks = max_terminal_tasks
        self._lock = threading.RLock()
        self._conn = None
        self._closed = False
        lock_path = self.path.with_name(self.path.name + LOCK_SUFFIX)
        with init_lock(lock_path):
            self._open_or_create()

    def get_secret(self) -> bytes:
        """The store's approval-signing secret (never logs, never persisted elsewhere)."""
        from .migrations import APPROVAL_SECRET_KEY, read_approval_secret

        row = self._query_one(
            "SELECT value FROM meta WHERE key = ?", (APPROVAL_SECRET_KEY,)
        )
        if row is None:
            raise PersistenceError("task store missing approval secret")
        return read_approval_secret({"approval_secret": str(row[0])})


__all__ = ["TaskPersistence"]
