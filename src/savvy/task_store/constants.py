"""Filenames, numeric limits and state vocabularies for the task store.

A leaf module on purpose: every storage module imports these, so keeping them
here (with no imports of its own) keeps the package import graph acyclic.
"""
from __future__ import annotations

DB_FILENAME = "tasks.sqlite3"
LOCK_SUFFIX = ".lock"
DEFAULT_MAX_EVENTS_PER_TASK = 10_000
DEFAULT_MAX_TERMINAL_TASKS = 1_000
MAX_EVENT_ID_CHARS = 256
MAX_APPROVAL_ID_CHARS = 128
TERMINAL_STATE_VALUES: tuple[str, ...] = ("stopped", "failed", "completed")
ALL_STATE_VALUES = frozenset({
    "pending", "running", "paused", "stopped", "failed", "completed",
})
APPROVAL_DECISION_VALUES = frozenset({"approved", "denied", "consumed"})
SQLITE_HEADER = b"SQLite format 3\x00"

# The main file first, then every sidecar SQLite may leave next to it. Used by
# quarantine (move all of them aside together) and by failure cleanup.
FILE_SUFFIXES: tuple[str, ...] = ("", "-wal", "-shm", "-journal")

BUSY_TIMEOUT_MS = 10_000
# Bounded wait for a competing writer, so a stuck peer surfaces as an explicit
# PersistenceError instead of an unbounded hang on the request thread.
WRITE_DEADLINE_S = 15.0
WRITE_RETRY_SLEEP_S = 0.02
