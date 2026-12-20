"""Durable SQLite store for task state, transitions, events and approvals.

Stdlib-only persistence for :mod:`savvy.task_service`. A single SQLite database
(`tasks.sqlite3`) lives in the task state directory, is created with mode
``0600``, and runs in WAL mode so multiple local processes can append without
losing ordering.

Fail-closed rules:

* An existing database is validated before use (SQLite header, ``PRAGMA
  integrity_check``, required tables, schema version, JSON columns). A corrupt
  or partially written database is moved aside with a ``.corrupt-<stamp>``
  suffix (including any ``-wal``/``-shm``/``-journal`` sidecars) and
  :class:`StoreCorruptError` is raised. The service never silently starts with
  an empty store over a corrupt file.
* Event ids are unique per task and ``seq`` is allocated inside a
  ``BEGIN IMMEDIATE`` transaction (``MAX(seq) + 1``), so concurrent writers get
  monotonic per-task event ids. Replaying the same ``event_id`` with the same
  payload returns the existing record; the same id with a different payload
  fails closed with :class:`EventConflictError`.
* Approvals persist the task id, action hash, decision, actor and timestamps.
  A decision keyed by ``approval_id`` is idempotent: replaying the same decision
  returns the stored result, while a changed action hash or conflicting
  decision is refused.

Retention policy (documented in ``docs/task-api.md``):

* At most ``max_events_per_task`` events are retained per task (default 10,000).
  Oldest events are deleted on append; sequence numbers are never renumbered, so
  gaps only appear at the start. Task snapshots live in the ``tasks`` table and
  are unaffected by event pruning.
* At most ``max_terminal_tasks`` terminal tasks are retained (default 1,000).
  When the cap is exceeded, the oldest terminal tasks and their events,
  transitions and approvals are removed. Non-terminal tasks are never pruned.
* ``prune()`` runs the same policy explicitly and returns removed row counts.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from .noca_tasks import MAX_EVENT_BYTES, sanitize_event_data

DB_FILENAME = "tasks.sqlite3"
SCHEMA_VERSION = "1"
DEFAULT_MAX_EVENTS_PER_TASK = 10_000
DEFAULT_MAX_TERMINAL_TASKS = 1_000
MAX_EVENT_ID_CHARS = 256
MAX_APPROVAL_ID_CHARS = 128
TERMINAL_STATE_VALUES = ("stopped", "failed", "completed")
ALL_STATE_VALUES = frozenset({
    "pending", "running", "paused", "stopped", "failed", "completed",
})
SQLITE_HEADER = b"SQLite format 3\x00"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY,
        goal TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        event_count INTEGER NOT NULL DEFAULT 0,
        last_event_seq INTEGER NOT NULL DEFAULT -1,
        pending_requests TEXT NOT NULL DEFAULT '[]',
        answered_requests TEXT NOT NULL DEFAULT '[]',
        pending_inputs TEXT NOT NULL DEFAULT '{}',
        action_count INTEGER NOT NULL DEFAULT 0,
        screenshot_count INTEGER NOT NULL DEFAULT 0,
        recovered_at REAL
    )
    """,
    """
    CREATE TABLE transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        from_state TEXT NOT NULL,
        to_state TEXT NOT NULL,
        event TEXT NOT NULL,
        reason_code TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL
    )
    """,
    "CREATE INDEX idx_transitions_task ON transitions(task_id, id)",
    """
    CREATE TABLE events (
        task_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        ts REAL NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (task_id, seq)
    )
    """,
    "CREATE UNIQUE INDEX idx_events_event_id ON events(task_id, event_id)",
    """
    CREATE TABLE approvals (
        approval_id TEXT PRIMARY KEY,
        task_id TEXT,
        action_hash TEXT NOT NULL,
        risk TEXT NOT NULL DEFAULT '',
        decision TEXT NOT NULL,
        actor TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        consumed_at REAL,
        nonce TEXT NOT NULL DEFAULT '',
        signature TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'human',
        result_json TEXT
    )
    """,
    "CREATE INDEX idx_approvals_task ON approvals(task_id)",
    """
    CREATE TABLE approval_decisions (
        decision_id TEXT PRIMARY KEY,
        approval_id TEXT NOT NULL,
        task_id TEXT,
        action_hash TEXT NOT NULL,
        decision TEXT NOT NULL,
        actor TEXT NOT NULL,
        ts REAL NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        result_json TEXT
    )
    """,
    "CREATE INDEX idx_approval_decisions_approval ON approval_decisions(approval_id)",
)

_REQUIRED_TABLES = frozenset({
    "meta", "tasks", "transitions", "events", "approvals", "approval_decisions",
})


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


def _chmod_0600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


@contextlib.contextmanager
def _init_lock(path: Path) -> Iterator[None]:
    """Best-effort cross-process exclusive lock around store initialisation."""
    fd: int | None = None
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _chmod_0600(path)
        except OSError:
            pass
        try:
            import fcntl  # POSIX only; best-effort elsewhere

            fcntl.flock(fd, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
    except OSError:
        fd = None
    try:
        yield
    finally:
        if fd is not None:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            try:
                os.close(fd)
            except OSError:
                pass


class TaskPersistence:
    """SQLite-backed task snapshot, transition, event and approval store."""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] | None = None,
        max_events_per_task: int = DEFAULT_MAX_EVENTS_PER_TASK,
        max_terminal_tasks: int = DEFAULT_MAX_TERMINAL_TASKS,
    ) -> None:
        if not isinstance(max_events_per_task, int) or isinstance(max_events_per_task, bool) \
                or max_events_per_task <= 0:
            raise ValueError("max_events_per_task must be a positive integer")
        if not isinstance(max_terminal_tasks, int) or isinstance(max_terminal_tasks, bool) \
                or max_terminal_tasks <= 0:
            raise ValueError("max_terminal_tasks must be a positive integer")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or time.time
        self.max_events_per_task = max_events_per_task
        self.max_terminal_tasks = max_terminal_tasks
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        lock_path = self.path.with_name(self.path.name + ".lock")
        with _init_lock(lock_path):
            self._open_or_create()

    # -- open / validate / quarantine --------------------------------------

    def _open_or_create(self) -> None:
        target = self.path
        if target.exists():
            reason = self._check_file(target)
            if reason is not None:
                self._quarantine(reason)
            conn: sqlite3.Connection | None = None
            try:
                if not target.is_file():
                    raise OSError("not a regular file")
                conn = sqlite3.connect(
                    str(target), timeout=10.0, isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                self._validate_existing(conn)
                self._configure_connection(conn)
                self._conn = conn
                self._secure_files()
            except StoreCorruptError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                self._quarantine(str(exc))
            except (sqlite3.Error, OSError, ValueError) as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                self._quarantine(f"{type(exc).__name__}: {exc}")
            return

        # Fresh database: create the file ourselves with mode 0600 so the
        # permissions never depend on the process umask.
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(target), flags, 0o600)
            os.close(fd)
            _chmod_0600(target)
        except OSError as exc:
            raise PersistenceError(
                f"cannot create task store file: {type(exc).__name__}"
            ) from None
        conn = None
        try:
            conn = sqlite3.connect(
                str(target), timeout=10.0, isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            self._configure_connection(conn)
            if self._journal_mode(conn).lower() != "wal":
                raise PersistenceError("task store could not enable WAL mode")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA:
                    conn.execute(statement)
                secret = secrets.token_hex(32)
                conn.executemany(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    [("schema_version", SCHEMA_VERSION), ("approval_secret", secret)],
                )
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            self._conn = conn
            self._secure_files()
        except PersistenceError:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._remove_fresh_file()
            raise
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._remove_fresh_file()
            raise PersistenceError(f"task store initialisation failed: {exc}") from None

    def _remove_fresh_file(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(self.path) + suffix)
            try:
                if candidate.exists():
                    candidate.unlink()
            except OSError:
                pass

    @staticmethod
    def _check_file(path: Path) -> str | None:
        try:
            if not path.is_file():
                return "task store path is not a regular file"
            size = path.stat().st_size
            if size < len(SQLITE_HEADER):
                return "task store file is truncated or empty"
            with path.open("rb") as handle:
                header = handle.read(len(SQLITE_HEADER))
            if header != SQLITE_HEADER:
                return "task store file has an invalid SQLite header"
        except OSError as exc:
            return f"task store file unreadable: {type(exc).__name__}"
        return None

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        mode = self._journal_mode(conn)
        if mode.lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        if self._journal_mode(conn).lower() != "wal":
            raise PersistenceError("task store WAL mode unavailable")

    @staticmethod
    def _journal_mode(conn: sqlite3.Connection) -> str:
        row = conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]) if row is not None else ""

    def _validate_existing(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        result = [tuple(row) for row in rows]
        if result != [("ok",)]:
            raise StoreCorruptError("integrity_check failed")
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = _REQUIRED_TABLES - tables
        if missing:
            raise StoreCorruptError(f"missing tables: {sorted(missing)}")
        meta = {
            str(row["key"]): str(row["value"])
            for row in conn.execute("SELECT key, value FROM meta").fetchall()
        }
        version = meta.get("schema_version")
        if version != SCHEMA_VERSION:
            raise StoreCorruptError(f"unsupported schema version {version!r}")
        secret_hex = meta.get("approval_secret", "")
        try:
            secret = bytes.fromhex(secret_hex)
        except ValueError:
            raise StoreCorruptError("invalid approval secret") from None
        if len(secret) < 16:
            raise StoreCorruptError("missing approval secret")
        # Validate JSON columns up front so a half-written row fails closed
        # instead of blowing up later mid-operation.
        for row in conn.execute(
            "SELECT task_id, state, pending_requests, answered_requests, "
            "pending_inputs FROM tasks"
        ).fetchall():
            if str(row["state"]) not in ALL_STATE_VALUES:
                raise StoreCorruptError(
                    f"task {row['task_id']!r} has invalid state {row['state']!r}"
                )
            for column in ("pending_requests", "answered_requests"):
                value = json.loads(row[column])
                if not isinstance(value, list):
                    raise StoreCorruptError(f"malformed tasks.{column}")
            inputs = json.loads(row["pending_inputs"])
            if not isinstance(inputs, dict):
                raise StoreCorruptError("malformed tasks.pending_inputs")
        for row in conn.execute("SELECT data FROM events").fetchall():
            if not isinstance(json.loads(row["data"]), dict):
                raise StoreCorruptError("malformed events.data")
        for row in conn.execute(
            "SELECT decision, result_json FROM approvals UNION ALL "
            "SELECT decision, result_json FROM approval_decisions"
        ).fetchall():
            if str(row["decision"]) not in ("approved", "denied", "consumed"):
                raise StoreCorruptError(
                    f"invalid approval decision {row['decision']!r}"
                )
            if row["result_json"] is not None:
                if not isinstance(json.loads(row["result_json"]), dict):
                    raise StoreCorruptError("malformed approval result JSON")

    def _quarantine(self, reason: str) -> None:
        stamp = f"{int(time.time() * 1000)}-{os.getpid()}"
        quarantine_path: Path | None = None
        for suffix in ("", "-wal", "-shm", "-journal"):
            source = Path(str(self.path) + suffix)
            if not source.exists():
                continue
            destination = Path(f"{source}.corrupt-{stamp}")
            try:
                os.replace(source, destination)
            except OSError:
                continue
            if suffix == "":
                quarantine_path = destination
        raise StoreCorruptError(
            "task store corrupt or partially written "
            f"({reason}); quarantined to "
            f"{quarantine_path if quarantine_path else '<failed to move file>'}",
            quarantine_path=quarantine_path,
        )

    def _secure_files(self) -> None:
        _chmod_0600(self.path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists():
                _chmod_0600(sidecar)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise PersistenceError("task store is closed")
        return self._conn

    # -- transaction helpers ------------------------------------------------

    def _run_write(self, operation: Callable[[sqlite3.Connection], Any]) -> Any:
        deadline = time.monotonic() + 15.0
        with self._lock:
            conn = self.connection
            while True:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        result = operation(conn)
                        conn.execute("COMMIT")
                    except BaseException:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                    self._secure_files()
                    return result
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    if ("locked" in message or "busy" in message) \
                            and time.monotonic() < deadline:
                        time.sleep(0.02)
                        continue
                    raise PersistenceError(
                        f"task store write failed: {exc}"
                    ) from None
                except sqlite3.DatabaseError as exc:
                    raise PersistenceError(
                        f"task store write failed: {type(exc).__name__}"
                    ) from None

    # -- meta ---------------------------------------------------------------

    def get_secret(self) -> bytes:
        with self._lock:
            row = self.connection.execute(
                "SELECT value FROM meta WHERE key='approval_secret'"
            ).fetchone()
        if row is None:
            raise PersistenceError("task store missing approval secret")
        try:
            return bytes.fromhex(str(row[0]))
        except ValueError:
            raise PersistenceError("task store approval secret malformed") from None

    # -- tasks --------------------------------------------------------------

    @staticmethod
    def _normalize_task(task: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(task, Mapping):
            raise ValueError("task snapshot must be a mapping")
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id is required")
        state = task.get("state")
        state_value = state.value if hasattr(state, "value") else str(state or "")
        if not state_value:
            raise ValueError("state is required")
        pending_requests = sorted(str(item) for item in (task.get("pending_requests") or ()))
        answered_requests = sorted(str(item) for item in (task.get("answered_requests") or ()))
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
            "pending_requests": pending_requests,
            "answered_requests": answered_requests,
            "pending_inputs": {
                str(key): dict(value) if isinstance(value, Mapping) else value
                for key, value in pending_inputs.items()
            },
            "action_count": int(task.get("action_count") or 0),
            "screenshot_count": int(task.get("screenshot_count") or 0),
            "recovered_at": task.get("recovered_at"),
        }

    @staticmethod
    def _upsert_task(conn: sqlite3.Connection, task: Mapping[str, Any]) -> None:
        normalized = TaskPersistence._normalize_task(task)
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, goal, state, created_at, updated_at, event_count,
                last_event_seq, pending_requests, answered_requests,
                pending_inputs, action_count, screenshot_count, recovered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                goal = excluded.goal,
                state = excluded.state,
                updated_at = excluded.updated_at,
                event_count = MAX(tasks.event_count, excluded.event_count),
                last_event_seq = MAX(tasks.last_event_seq, excluded.last_event_seq),
                pending_requests = excluded.pending_requests,
                answered_requests = excluded.answered_requests,
                pending_inputs = excluded.pending_inputs,
                action_count = MAX(tasks.action_count, excluded.action_count),
                screenshot_count = MAX(tasks.screenshot_count, excluded.screenshot_count),
                recovered_at = COALESCE(excluded.recovered_at, tasks.recovered_at)
            """,
            (
                normalized["task_id"], normalized["goal"], normalized["state"],
                normalized["created_at"], normalized["updated_at"],
                normalized["event_count"], normalized["last_event_seq"],
                json.dumps(normalized["pending_requests"], ensure_ascii=True),
                json.dumps(normalized["answered_requests"], ensure_ascii=True),
                json.dumps(normalized["pending_inputs"], sort_keys=True, ensure_ascii=True),
                normalized["action_count"], normalized["screenshot_count"],
                normalized["recovered_at"],
            ),
        )

    def save_task(self, task: Mapping[str, Any]) -> dict[str, Any]:
        normalized = self._normalize_task(task)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            self._upsert_task(conn, normalized)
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
        snapshot = self._normalize_task(task)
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
            exists = conn.execute(
                "SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if exists is not None:
                raise TaskAlreadyExistsError(f"task {task_id!r} already exists")
            if event_id is not None:
                existing_event = conn.execute(
                    "SELECT 1 FROM events WHERE task_id = ? AND event_id = ?",
                    (task_id, event_id),
                ).fetchone()
                if existing_event is not None:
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
            # Insert directly (no upsert) so the uniqueness check above is
            # enforced again by SQLite itself inside BEGIN IMMEDIATE.
            try:
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, goal, state, created_at, updated_at, event_count,
                        last_event_seq, pending_requests, answered_requests,
                        pending_inputs, action_count, screenshot_count, recovered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snapshot["task_id"], snapshot["goal"], snapshot["state"],
                        snapshot["created_at"], snapshot["updated_at"],
                        snapshot["event_count"], snapshot["last_event_seq"],
                        json.dumps(snapshot["pending_requests"], ensure_ascii=True),
                        json.dumps(snapshot["answered_requests"], ensure_ascii=True),
                        json.dumps(snapshot["pending_inputs"], sort_keys=True, ensure_ascii=True),
                        snapshot["action_count"], snapshot["screenshot_count"],
                        snapshot["recovered_at"],
                    ),
                )
            except sqlite3.IntegrityError:
                raise TaskAlreadyExistsError(
                    f"task {task_id!r} already exists"
                ) from None
            self._prune_task_events_conn(conn, task_id, self.max_events_per_task)
            self._prune_terminal_tasks_conn(conn, self.max_terminal_tasks)
            return record

        return self._run_write(operation)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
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

    def load_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT * FROM tasks ORDER BY rowid"
            ).fetchall()
        try:
            return [self._row_to_task(row) for row in rows]
        except (ValueError, TypeError, sqlite3.Error) as exc:
            raise PersistenceError(f"task snapshot malformed: {exc}") from None

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        if not isinstance(task_id, str) or not task_id:
            return None
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._row_to_task(row) if row is not None else None

    def task_exists(self, task_id: str) -> bool:
        return self.get_task(task_id) is not None

    def transitions(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if task_id is None:
                rows = self.connection.execute(
                    "SELECT * FROM transitions ORDER BY id"
                ).fetchall()
            else:
                rows = self.connection.execute(
                    "SELECT * FROM transitions WHERE task_id = ? ORDER BY id",
                    (task_id,),
                ).fetchall()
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

    # -- events -------------------------------------------------------------

    @staticmethod
    def _event_record(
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

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq": int(row["seq"]),
            "task_id": str(row["task_id"]),
            "kind": str(row["kind"]),
            "ts": float(row["ts"]),
            "event_id": str(row["event_id"]),
            "data": dict(json.loads(row["data"])),
        }

    @staticmethod
    def _validate_event_id(event_id: Any) -> str | None:
        if event_id is None:
            return None
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        event_id = event_id.strip()
        if len(event_id) > MAX_EVENT_ID_CHARS:
            raise ValueError(f"event_id exceeds {MAX_EVENT_ID_CHARS} characters")
        return event_id

    @staticmethod
    def _insert_event_conn(
        conn: sqlite3.Connection,
        task_id: str,
        kind: str,
        parsed_data: Mapping[str, Any],
        timestamp: float,
        event_id: str | None,
    ) -> tuple[dict[str, Any], bool]:
        if event_id is not None:
            row = conn.execute(
                "SELECT * FROM events WHERE task_id = ? AND event_id = ?",
                (task_id, event_id),
            ).fetchone()
            if row is not None:
                if str(row["kind"]) != kind or json.loads(row["data"]) != dict(parsed_data):
                    raise EventConflictError(
                        "event_id reused with a different payload"
                    )
                return TaskPersistence._row_to_event(row), False
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), -1) AS max_seq FROM events WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        seq = int(row["max_seq"]) + 1
        final_event_id = event_id if event_id is not None else f"{task_id}:{seq}"
        encoded_data = json.dumps(parsed_data, sort_keys=True, ensure_ascii=True)
        record = TaskPersistence._event_record(
            task_id, seq, final_event_id, kind, timestamp, parsed_data
        )
        encoded_record = json.dumps(record, sort_keys=True, ensure_ascii=True)
        if len(encoded_record.encode("utf-8")) > MAX_EVENT_BYTES:
            raise PersistenceError("event exceeds the size limit")
        conn.execute(
            "INSERT INTO events (task_id, seq, event_id, kind, ts, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, seq, final_event_id, kind, timestamp, encoded_data),
        )
        return record, True

    def _prune_task_events_conn(
        self, conn: sqlite3.Connection, task_id: str, max_events: int,
    ) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM events WHERE task_id = ?", (task_id,)
        ).fetchone()
        count = int(row["count"])
        if count <= max_events:
            return 0
        cutoff_row = conn.execute(
            "SELECT seq FROM events WHERE task_id = ? ORDER BY seq DESC "
            "LIMIT 1 OFFSET ?",
            (task_id, max_events),
        ).fetchone()
        if cutoff_row is None:
            return 0
        cutoff = int(cutoff_row["seq"])
        cursor = conn.execute(
            "DELETE FROM events WHERE task_id = ? AND seq <= ?",
            (task_id, cutoff),
        )
        return int(cursor.rowcount or 0)

    def _prune_terminal_tasks_conn(
        self, conn: sqlite3.Connection, max_terminal: int,
    ) -> int:
        placeholders = ",".join("?" for _ in TERMINAL_STATE_VALUES)
        rows = conn.execute(
            f"SELECT task_id FROM tasks WHERE state IN ({placeholders}) "
            "ORDER BY updated_at DESC, rowid DESC LIMIT -1 OFFSET ?",
            (*TERMINAL_STATE_VALUES, max_terminal),
        ).fetchall()
        removed = 0
        for row in rows:
            task_id = str(row["task_id"])
            conn.execute("DELETE FROM events WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM transitions WHERE task_id = ?", (task_id,))
            conn.execute(
                "DELETE FROM approval_decisions WHERE task_id = ? "
                "OR approval_id IN (SELECT approval_id FROM approvals "
                "WHERE task_id = ?)",
                (task_id, task_id),
            )
            conn.execute("DELETE FROM approvals WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
            removed += 1
        return removed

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
        task_id = task_id
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind must be a non-empty string")
        kind = kind.strip()
        if not isinstance(data, Mapping):
            raise TypeError("event data must be a mapping")
        event_id = self._validate_event_id(event_id)
        sanitized = sanitize_event_data(data)
        timestamp = round(float(ts if ts is not None else self._clock()), 3)

        def operation(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            record, created = self._insert_event_conn(
                conn, task_id, kind, sanitized, timestamp, event_id
            )
            if created:
                if task_snapshot is not None:
                    snapshot = dict(task_snapshot)
                    snapshot["task_id"] = task_id
                    previous_count = int(snapshot.get("event_count") or 0)
                    previous_seq = int(snapshot.get("last_event_seq", -1))
                    snapshot["event_count"] = max(previous_count + 1, int(record["seq"]) + 1)
                    snapshot["last_event_seq"] = max(previous_seq, int(record["seq"]))
                    snapshot["updated_at"] = timestamp
                    self._upsert_task(conn, snapshot)
                self._prune_task_events_conn(
                    conn, task_id, self.max_events_per_task
                )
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
        event_id = self._validate_event_id(event_id)
        sanitized = sanitize_event_data(data)
        timestamp = round(float(ts if ts is not None else self._clock()), 3)
        reason = str(reason_code or "")[:64]

        def operation(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            if event_id is not None:
                existing = conn.execute(
                    "SELECT * FROM events WHERE task_id = ? AND event_id = ?",
                    (task_id, event_id),
                ).fetchone()
                if existing is not None:
                    if str(existing["kind"]) != event_kind.strip() \
                            or json.loads(existing["data"]) != dict(sanitized):
                        raise EventConflictError(
                            "event_id reused with a different payload"
                        )
                    return self._row_to_event(existing), False
            conn.execute(
                "INSERT INTO transitions (task_id, from_state, to_state, event, "
                "reason_code, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, from_state, to_state, event, reason, timestamp),
            )
            record, created = self._insert_event_conn(
                conn, task_id, event_kind.strip(), sanitized, timestamp, event_id
            )
            if created and task_snapshot is not None:
                snapshot = dict(task_snapshot)
                snapshot["task_id"] = task_id
                snapshot["state"] = to_state
                previous_count = int(snapshot.get("event_count") or 0)
                previous_seq = int(snapshot.get("last_event_seq", -1))
                snapshot["event_count"] = max(previous_count + 1, int(record["seq"]) + 1)
                snapshot["last_event_seq"] = max(previous_seq, int(record["seq"]))
                snapshot["updated_at"] = timestamp
                self._upsert_task(conn, snapshot)
            self._prune_task_events_conn(conn, task_id, self.max_events_per_task)
            return record, created

        record, _created = self._run_write(operation)
        return record

    def events(
        self, task_id: str | None = None, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if limit is not None and (not isinstance(limit, int)
                                  or isinstance(limit, bool) or limit < 0):
            raise ValueError("limit must be an integer >= 0")
        with self._lock:
            if task_id is None:
                rows = self.connection.execute(
                    "SELECT * FROM events ORDER BY rowid"
                ).fetchall()
            else:
                rows = self.connection.execute(
                    "SELECT * FROM events WHERE task_id = ? ORDER BY seq",
                    (task_id,),
                ).fetchall()
        events = [self._row_to_event(row) for row in rows]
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
            for row in conn.execute(
                "SELECT task_id FROM tasks ORDER BY rowid"
            ).fetchall():
                removed_events += self._prune_task_events_conn(
                    conn, str(row["task_id"]), event_cap
                )
            removed_tasks = self._prune_terminal_tasks_conn(conn, task_cap)
            return {"events": removed_events, "tasks": removed_tasks}

        return self._run_write(operation)

    # -- approvals ----------------------------------------------------------

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
        result_payload: dict[str, Any] | None = None
        if row["result_json"] is not None:
            result_payload = json.loads(row["result_json"])
        return {
            "approval_id": str(row["approval_id"]),
            "task_id": row["task_id"],
            "action_hash": str(row["action_hash"]),
            "risk": str(row["risk"]),
            "decision": str(row["decision"]),
            "actor": str(row["actor"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "timestamp": float(row["updated_at"]),
            "expires_at": float(row["expires_at"]),
            "consumed_at": row["consumed_at"],
            "nonce": str(row["nonce"]),
            "signature": str(row["signature"]),
            "source": str(row["source"]),
            "result": result_payload,
        }

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        if not isinstance(approval_id, str) or not approval_id:
            return None
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        return self._row_to_approval(row) if row is not None else None

    def approvals(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if task_id is None:
                rows = self.connection.execute(
                    "SELECT * FROM approvals ORDER BY rowid"
                ).fetchall()
            else:
                rows = self.connection.execute(
                    "SELECT * FROM approvals WHERE task_id = ? ORDER BY rowid",
                    (task_id,),
                ).fetchall()
        return [self._row_to_approval(row) for row in rows]

    def pending_approvals(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT * FROM approvals WHERE decision = 'approved' "
                "AND consumed_at IS NULL ORDER BY rowid"
            ).fetchall()
        return [self._row_to_approval(row) for row in rows]

    def record_decision(
        self,
        approval_id: str,
        *,
        task_id: str | None,
        action_hash: str,
        decision: str,
        actor: str,
        ts: float | None = None,
        risk: str = "",
        expires_at: float = 0.0,
        nonce: str = "",
        signature: str = "",
        source: str = "human",
        result: Mapping[str, Any] | None = None,
        decision_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Persist an approval decision idempotently keyed by ``approval_id``.

        Replaying the same decision and action hash returns the stored result
        unchanged and writes no duplicate row. A different action hash raises
        :class:`ApprovalActionMismatchError`; a different decision or actor for
        the same approval id raises :class:`ApprovalConflictError`.
        """
        if not isinstance(approval_id, str) or not approval_id.strip() \
                or len(approval_id) > MAX_APPROVAL_ID_CHARS:
            raise ValueError(f"approval_id must be 1..{MAX_APPROVAL_ID_CHARS} chars")
        approval_id = approval_id.strip()
        if not isinstance(action_hash, str) or not action_hash.strip():
            raise ValueError("action_hash is required")
        if not isinstance(decision, str) or not decision.strip():
            raise ValueError("decision is required")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("actor is required")
        if result is None:
            result = {}
        if not isinstance(result, Mapping):
            raise ValueError("result must be a mapping")
        timestamp = round(float(ts if ts is not None else self._clock()), 3)
        result_payload = dict(result)
        result_json = json.dumps(result_payload, sort_keys=True, ensure_ascii=True)
        log_id = decision_id or f"{approval_id}:{decision}"

        def operation(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            existing = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if existing is not None:
                if str(existing["action_hash"]) != action_hash:
                    raise ApprovalActionMismatchError("action mismatch")
                if str(existing["decision"]) != decision \
                        or str(existing["actor"]) != actor:
                    raise ApprovalConflictError("approval already decided")
                stored = existing["result_json"]
                if stored is not None:
                    return json.loads(stored), False
                return self._row_to_approval(existing)["result"] or {}, False
            conn.execute(
                "INSERT INTO approvals (approval_id, task_id, action_hash, risk, "
                "decision, actor, created_at, updated_at, expires_at, consumed_at, "
                "nonce, signature, source, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (
                    approval_id, task_id, action_hash, str(risk or ""), decision,
                    actor, timestamp, timestamp, float(expires_at or 0.0),
                    str(nonce or ""), str(signature or ""), str(source or "human"),
                    result_json,
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO approval_decisions (decision_id, approval_id, "
                "task_id, action_hash, decision, actor, ts, reason, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)",
                (log_id, approval_id, task_id, action_hash, decision, actor,
                 timestamp, result_json),
            )
            return result_payload, True

        stored, created = self._run_write(operation)
        return stored, created

    def record_decision_log(
        self,
        decision_id: str,
        approval_id: str,
        *,
        task_id: str | None,
        action_hash: str,
        decision: str,
        actor: str,
        ts: float | None = None,
        reason: str = "",
        result: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append a decision audit row idempotently keyed by ``decision_id``."""
        if not isinstance(decision_id, str) or not decision_id.strip():
            raise ValueError("decision_id is required")
        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("approval_id is required")
        timestamp = round(float(ts if ts is not None else self._clock()), 3)
        result_json = (json.dumps(dict(result), sort_keys=True, ensure_ascii=True)
                       if result is not None else None)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = conn.execute(
                "SELECT * FROM approval_decisions WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["action_hash"]) != action_hash \
                        or str(existing["decision"]) != decision:
                    raise ApprovalConflictError("decision_id conflict")
                return {
                    "decision_id": str(existing["decision_id"]),
                    "approval_id": str(existing["approval_id"]),
                    "task_id": existing["task_id"],
                    "action_hash": str(existing["action_hash"]),
                    "decision": str(existing["decision"]),
                    "actor": str(existing["actor"]),
                    "ts": float(existing["ts"]),
                    "reason": str(existing["reason"]),
                }
            conn.execute(
                "INSERT INTO approval_decisions (decision_id, approval_id, task_id, "
                "action_hash, decision, actor, ts, reason, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (decision_id, approval_id, task_id, action_hash, decision, actor,
                 timestamp, str(reason or ""), result_json),
            )
            return {
                "decision_id": decision_id,
                "approval_id": approval_id,
                "task_id": task_id,
                "action_hash": action_hash,
                "decision": decision,
                "actor": actor,
                "ts": timestamp,
                "reason": str(reason or ""),
            }

        return self._run_write(operation)

    def decision_log(
        self, approval_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if approval_id is None:
                rows = self.connection.execute(
                    "SELECT * FROM approval_decisions ORDER BY rowid"
                ).fetchall()
            else:
                rows = self.connection.execute(
                    "SELECT * FROM approval_decisions WHERE approval_id = ? "
                    "ORDER BY rowid",
                    (approval_id,),
                ).fetchall()
        return [
            {
                "decision_id": str(row["decision_id"]),
                "approval_id": str(row["approval_id"]),
                "task_id": row["task_id"],
                "action_hash": str(row["action_hash"]),
                "decision": str(row["decision"]),
                "actor": str(row["actor"]),
                "ts": float(row["ts"]),
                "reason": str(row["reason"]),
            }
            for row in rows
        ]

    def consume_approval(
        self,
        approval_id: str,
        action_hash: str,
        *,
        actor: str = "system",
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Burn an approved token once, bound to the exact action hash."""
        timestamp = round(float(ts if ts is not None else self._clock()), 3)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                return {"status": "unknown", "reason": "unknown approval id"}
            if row["consumed_at"] is not None:
                return {"status": "already_used", "reason": "already used"}
            if str(row["decision"]) != "approved":
                return {"status": "denied", "reason": "approval was denied"}
            if str(row["action_hash"]) != action_hash:
                return {"status": "action_mismatch", "reason": "action mismatch"}
            if timestamp > float(row["expires_at"]):
                return {"status": "expired", "reason": "expired"}
            cursor = conn.execute(
                "UPDATE approvals SET consumed_at = ?, updated_at = ? "
                "WHERE approval_id = ? AND consumed_at IS NULL",
                (timestamp, timestamp, approval_id),
            )
            if int(cursor.rowcount or 0) != 1:
                return {"status": "already_used", "reason": "already used"}
            conn.execute(
                "INSERT OR IGNORE INTO approval_decisions (decision_id, approval_id, "
                "task_id, action_hash, decision, actor, ts, reason, result_json) "
                "VALUES (?, ?, ?, ?, 'consumed', ?, ?, '', NULL)",
                (
                    f"{approval_id}:consumed", approval_id, row["task_id"],
                    action_hash, str(actor or "system"), timestamp,
                ),
            )
            return {
                "status": "ok",
                "approval_id": approval_id,
                "action_hash": action_hash,
                "consumed_at": timestamp,
            }

        return self._run_write(operation)
