# savvy.task_store

Durable SQLite storage for durable task state. Split out of the former
1329-line `savvy/task_persistence.py` (2026-12-20) because it was over the
800-line ceiling in ENGINEERING-STANDARDS rule 1.

## Entry points

- `TaskPersistence` (`store.py`) - the only class callers construct.
- `from savvy.task_persistence import TaskPersistence` still works: that module
  is a shim that re-exports this package.
- `open_connection_count()` / `live_connections()` (`db.py`) - leak probes used
  by `tests/test_task_store_lifecycle.py`.

## Invariants

1. **Every connection is closed deterministically.** `close()` is idempotent and
   does: rollback a stray transaction -> `PRAGMA wal_checkpoint(TRUNCATE)` ->
   `Connection.close()`. SQLite removes `-wal`/`-shm` itself once the last
   connection closes; we never unlink a sidecar a peer process may still use.
   Every failure path (`_open_existing`, `_create_fresh`) closes the half-built
   connection before quarantining or deleting the file. Windows refuses to
   delete `tasks.sqlite3` while any handle is open (`[WinError 32]`).
2. **No lingering cursors.** All SQL goes through the `fetch_all` / `fetch_one`
   / `execute` / `execute_rowcount` helpers in `db.py`, which close the cursor
   in a `finally`. A live cursor pins a prepared statement that keeps reading
   the database file.
3. **Fail closed.** An unreadable, truncated, unversioned or JSON-corrupt file
   is quarantined (`*.corrupt-<stamp>`) and raises `StoreCorruptError`; it is
   never opened read-write and never silently replaced with an empty store.
4. **Sequence numbers never rewind** after pruning, so `seq` stays usable as an
   idempotency key and `event_count` only moves forward.
5. **Writes are serialised per store** by an `RLock` plus `BEGIN IMMEDIATE`;
   readers retry on `busy`/`locked` only until a bounded deadline.

## Test command

```sh
PYTHONPATH=src python -m pytest \
  tests/test_task_store_lifecycle.py tests/test_task_persistence_api.py \
  tests/test_task_service.py tests/test_task_http.py tests/test_task_cli.py -q
```
