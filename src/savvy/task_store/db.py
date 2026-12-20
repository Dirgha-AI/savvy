"""Connection lifecycle: open, validate, checkpoint, close, and write transactions.

Handle discipline is the whole reason this module exists. Windows refuses to
delete ``tasks.sqlite3`` (``[WinError 32]``) while any handle to it is open, so
every path that opens a SQLite connection must close it before the owner tears
down its directory:

* the success path (``close``) checkpoints the WAL, closes the connection and
  lets SQLite remove the ``-wal``/``-shm`` sidecars;
* every failure path (corrupt file, bad schema, failed create) closes the
  half-built connection before quarantining or deleting the file;
* ``TrackedConnection`` counts connections that were created and not yet
  closed, so a leak is assertable on POSIX too - where unlinking an open file
  succeeds silently and would otherwise hide the bug;
* ``__del__`` is a last-resort release for a caller that forgot ``close``.

Cursors are always closed explicitly. A live ``sqlite3.Cursor`` pins its
prepared statement inside the connection, and a statement that is never reset
keeps reading the database file, which is exactly the kind of handle leak that
only shows up as a Windows teardown error.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import weakref
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .constants import (
    BUSY_TIMEOUT_MS,
    FILE_SUFFIXES,
    SQLITE_HEADER,
    WRITE_DEADLINE_S,
    WRITE_RETRY_SLEEP_S,
)
from .errors import PersistenceError, StoreCorruptError
from .migrations import write_initial_meta
from .schema import SCHEMA_STATEMENTS


class _OpenConnectionCounter:
    """Process-wide count of store connections that have not been closed."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._value = 0

    def opened(self) -> None:
        with self._guard:
            self._value += 1

    def closed(self) -> None:
        with self._guard:
            self._value -= 1

    @property
    def value(self) -> int:
        with self._guard:
            return self._value


_COUNTER = _OpenConnectionCounter()
# Weak references let a test inspect live connections without pinning them.
_LIVE: "weakref.WeakSet[sqlite3.Connection]" = weakref.WeakSet()


def open_connection_count() -> int:
    """Connections created by the task store that are not closed yet."""
    return _COUNTER.value


def live_connections() -> list[sqlite3.Connection]:
    """The store connections still reachable in this process (debug/testing)."""
    return list(_LIVE)


class TrackedConnection(sqlite3.Connection):
    """``sqlite3.Connection`` that records whether it was closed explicitly."""

    _savvy_open = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._savvy_open = True
        _COUNTER.opened()
        try:
            _LIVE.add(self)
        except TypeError:  # pragma: no cover - connections are weakref-able
            pass

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._mark_closed()

    def _mark_closed(self) -> None:
        if getattr(self, "_savvy_open", False):
            self._savvy_open = False
            _COUNTER.closed()

    def __del__(self) -> None:
        # Finalisation already releases the handle; count it as closed so the
        # counter only reflects connections still pinned by a live reference.
        try:
            self._mark_closed()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass


def chmod_0600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


@contextlib.contextmanager
def init_lock(path: Path) -> Iterator[None]:
    """Best-effort cross-process exclusive lock around store initialisation."""
    fd: int | None = None
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        chmod_0600(path)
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


# -- cursor helpers ---------------------------------------------------------
# Every helper closes its cursor; callers never hold a statement open.


def fetch_all(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = (),
) -> list[sqlite3.Row]:
    cursor = conn.execute(sql, params)
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def fetch_one(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = (),
) -> sqlite3.Row | None:
    cursor = conn.execute(sql, params)
    try:
        return cursor.fetchone()
    finally:
        cursor.close()


def execute(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> None:
    cursor = conn.execute(sql, params)
    cursor.close()


def execute_rowcount(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = (),
) -> int:
    cursor = conn.execute(sql, params)
    try:
        return int(cursor.rowcount or 0)
    finally:
        cursor.close()


class StoreLifecycle:
    """Mixin: open/create/quarantine/close plus transaction plumbing."""

    path: Path
    _lock: threading.RLock
    _conn: sqlite3.Connection | None
    _closed: bool

    # -- open / create ------------------------------------------------------

    def _open_or_create(self) -> None:
        if self.path.exists():
            self._open_existing()
            return
        self._create_fresh()

    def _open_existing(self) -> None:
        reason = self._check_file(self.path)
        if reason is not None:
            self._quarantine(reason)
        conn = self._connect()
        try:
            if not self.path.is_file():
                raise OSError("not a regular file")
            self._validate_existing(conn)
            self._configure_connection(conn)
        except StoreCorruptError as exc:
            self._dispose(conn)
            self._quarantine(str(exc))
            raise
        except (sqlite3.Error, OSError, ValueError) as exc:
            self._dispose(conn)
            self._quarantine(f"{type(exc).__name__}: {exc}")
            raise
        except BaseException:
            self._dispose(conn)
            raise
        self._conn = conn
        self._secure_files()

    def _create_fresh(self) -> None:
        # Create the file ourselves with mode 0600 so the permissions never
        # depend on the process umask.
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(self.path), flags, 0o600)
            os.close(fd)
            chmod_0600(self.path)
        except OSError as exc:
            raise PersistenceError(
                f"cannot create task store file: {type(exc).__name__}"
            ) from None
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            self._configure_connection(conn)
            self._create_schema(conn)
        except PersistenceError:
            self._dispose(conn)
            self._remove_fresh_file()
            raise
        except sqlite3.Error as exc:
            self._dispose(conn)
            self._remove_fresh_file()
            raise PersistenceError(
                f"task store initialisation failed: {exc}"
            ) from None
        except BaseException:
            self._dispose(conn)
            self._remove_fresh_file()
            raise
        self._conn = conn
        self._secure_files()

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        if self._journal_mode(conn).lower() != "wal":
            raise PersistenceError("task store could not enable WAL mode")
        execute(conn, "BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_STATEMENTS:
                execute(conn, statement)
            write_initial_meta(conn, _new_secret_hex())
            execute(conn, "COMMIT")
        except BaseException:
            try:
                execute(conn, "ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path), timeout=10.0, isolation_level=None,
            check_same_thread=False, factory=TrackedConnection,
        )
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _dispose(conn: sqlite3.Connection | None) -> None:
        """Close a partially-initialised connection; failures are not fatal."""
        if conn is None:
            return
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def _remove_fresh_file(self) -> None:
        for candidate in self._sidecar_paths():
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
            if path.stat().st_size < len(SQLITE_HEADER):
                return "task store file is truncated or empty"
            with path.open("rb") as handle:
                if handle.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
                    return "task store file has an invalid SQLite header"
        except OSError as exc:
            return f"task store file unreadable: {type(exc).__name__}"
        return None

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        execute(conn, f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        execute(conn, "PRAGMA foreign_keys=ON")
        execute(conn, "PRAGMA synchronous=FULL")
        if self._journal_mode(conn).lower() != "wal":
            execute(conn, "PRAGMA journal_mode=WAL")
        if self._journal_mode(conn).lower() != "wal":
            raise PersistenceError("task store WAL mode unavailable")

    @staticmethod
    def _journal_mode(conn: sqlite3.Connection) -> str:
        row = fetch_one(conn, "PRAGMA journal_mode")
        return str(row[0]) if row is not None else ""

    # -- quarantine / permissions ------------------------------------------

    def _quarantine(self, reason: str) -> None:
        """Move the database and every sidecar aside, then fail closed.

        The main file is moved last so a partially moved set never looks like a
        usable database: the header check on the next start refuses whatever is
        left behind instead of opening half a store.
        """
        stamp = f"{int(_now() * 1000)}-{os.getpid()}"
        quarantine_path: Path | None = None
        for suffix in reversed(FILE_SUFFIXES):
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

    def _sidecar_paths(self) -> list[Path]:
        return [Path(str(self.path) + suffix) for suffix in FILE_SUFFIXES]

    def _secure_files(self) -> None:
        chmod_0600(self.path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists():
                chmod_0600(sidecar)

    def sidecar_leftovers(self) -> list[str]:
        """Sidecar names still present after ``close`` (should be empty)."""
        return [
            path.name
            for path in self._sidecar_paths()[1:]
            if path.exists()
        ]

    # -- close --------------------------------------------------------------

    def checkpoint(self) -> None:
        """Fold the WAL back into the main file.

        Safe on a live store and required on shutdown: a supervisor that kills
        the process right after this call loses nothing, and a truncated WAL
        means the sidecars can be removed cleanly.
        """
        with self._lock:
            conn = self.connection
            try:
                fetch_all(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                raise PersistenceError(
                    f"task store checkpoint failed: {exc}"
                ) from None

    def close(self) -> None:
        """Release every handle this store owns. Idempotent.

        Order matters on Windows: roll back a stray transaction, checkpoint the
        WAL, close the connection (which is what frees the OS file handle and
        lets SQLite delete ``-wal``/``-shm``), and only then report.
        """
        with self._lock:
            conn, self._conn = self._conn, None
            self._closed = True
            if conn is None:
                return
            try:
                if conn.in_transaction:
                    execute(conn, "ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                fetch_all(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._dispose(conn)

    def __enter__(self) -> "StoreLifecycle":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            if getattr(self, "_conn", None) is not None:
                self.close()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise PersistenceError("task store is closed")
        return self._conn

    @property
    def closed(self) -> bool:
        return self._conn is None

    # -- read helpers -------------------------------------------------------

    def _query(
        self, sql: str, params: Sequence[Any] = (),
    ) -> list[sqlite3.Row]:
        with self._lock:
            return fetch_all(self.connection, sql, params)

    def _query_one(
        self, sql: str, params: Sequence[Any] = (),
    ) -> sqlite3.Row | None:
        with self._lock:
            return fetch_one(self.connection, sql, params)

    # -- write transactions -------------------------------------------------

    def _run_write(self, operation: Callable[[sqlite3.Connection], Any]) -> Any:
        deadline = _monotonic() + WRITE_DEADLINE_S
        with self._lock:
            conn = self.connection
            while True:
                try:
                    execute(conn, "BEGIN IMMEDIATE")
                    try:
                        result = operation(conn)
                        execute(conn, "COMMIT")
                    except BaseException:
                        try:
                            execute(conn, "ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                    self._secure_files()
                    return result
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    if ("locked" in message or "busy" in message) \
                            and _monotonic() < deadline:
                        _sleep(WRITE_RETRY_SLEEP_S)
                        continue
                    raise PersistenceError(
                        f"task store write failed: {exc}"
                    ) from None
                except sqlite3.DatabaseError as exc:
                    raise PersistenceError(
                        f"task store write failed: {type(exc).__name__}"
                    ) from None


def _new_secret_hex() -> str:
    import secrets

    return secrets.token_hex(32)


def _now() -> float:
    import time

    return time.time()


def _monotonic() -> float:
    import time

    return time.monotonic()


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)
