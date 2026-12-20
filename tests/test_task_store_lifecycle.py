"""Handle-release contract for the durable task store.

Windows refuses to delete ``tasks.sqlite3`` while any handle to it is open, so
``test_task_service`` / ``test_task_actuator_adapter`` failed in CI with
``PermissionError: [WinError 32]`` at temp-directory teardown. These tests assert
the release on every platform instead of skipping:

* ``open_connection_count()`` returns to its baseline - meaningful on POSIX too,
  where unlinking an open file silently succeeds and would hide the leak;
* no ``-wal``/``-shm`` sidecar survives ``close()``;
* the database file can be replaced and removed, which is exactly the operation
  Windows refuses while a handle is stale;
* where ``/proc/self/fd`` exists, no descriptor points at the store at all.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.task_persistence import (  # noqa: E402
    PersistenceError,
    StoreCorruptError,
    TaskPersistence,
    open_connection_count,
)
from savvy.task_service import TaskService  # noqa: E402


def open_descriptors_for(path: Path) -> list[str]:
    """Resolved targets of descriptors pointing at ``path`` (POSIX only)."""
    proc = Path("/proc/self/fd")
    if not proc.is_dir():
        # No kernel descriptor table to inspect (non-Linux). The remaining
        # assertions still run, so this is not a weakened test.
        return []
    target = str(path)
    hits: list[str] = []
    for entry in proc.iterdir():
        try:
            link = os.readlink(entry)
        except OSError:
            continue
        if link == target or link.startswith(target + "-"):
            hits.append(link)
    return hits


class ImmediateAdapter:
    """Adapter that reports success without touching a screen."""

    def execute(self, action, context, *, approved=False):
        return {"status": "executed"}


def new_snapshot(task_id: str) -> dict:
    return {
        "task_id": task_id,
        "goal": "g",
        "state": "pending",
        "created_at": 1.0,
        "updated_at": 1.0,
    }


class HandleReleaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "state" / "tasks.sqlite3"

    def test_repeated_open_close_leaves_no_handle_or_sidecar(self):
        baseline = open_connection_count()
        for index in range(5):
            store = TaskPersistence(self.db)
            task_id = f"t{index}"
            store.create_task(new_snapshot(task_id), "task.created", {"goal": "g"})
            store.append_event(task_id, "task.started", {}, task_snapshot=None)
            store.close()
            self.assertEqual(open_connection_count(), baseline)
            self.assertEqual(store.sidecar_leftovers(), [])
            self.assertEqual(open_descriptors_for(self.db), [])
            # close() is idempotent and leaves the store unusable, not half-open.
            store.close()
            with self.assertRaises(PersistenceError):
                store.get_task(task_id)
        # Replace + remove is what Windows blocks with WinError 32.
        moved = self.root / "moved.sqlite3"
        os.replace(self.db, moved)
        moved.unlink()
        self.assertFalse(self.db.exists())

    def test_context_manager_closes_store(self):
        baseline = open_connection_count()
        with TaskPersistence(self.db) as store:
            store.create_task(new_snapshot("t1"), "task.created", {})
            self.assertTrue(store.connection is not None)
        self.assertEqual(open_connection_count(), baseline)
        self.assertEqual(store.sidecar_leftovers(), [])
        self.assertEqual(open_descriptors_for(self.db), [])

    def test_unclosed_store_is_detectable(self):
        """Proves the leak probe has teeth: an open store must be visible."""
        baseline = open_connection_count()
        store = TaskPersistence(self.db)
        try:
            self.assertEqual(open_connection_count(), baseline + 1)
        finally:
            store.close()
        self.assertEqual(open_connection_count(), baseline)

    def test_corrupt_store_leaves_no_handle(self):
        baseline = open_connection_count()
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.db.write_bytes(b"not a sqlite database at all")
        with self.assertRaises(StoreCorruptError):
            TaskPersistence(self.db)
        self.assertEqual(open_connection_count(), baseline)
        self.assertEqual(open_descriptors_for(self.db), [])
        quarantined = list(self.root.rglob("*.corrupt-*"))
        self.assertEqual(len(quarantined), 1)
        # The quarantined file is free of handles as well.
        quarantined[0].unlink()

    def test_service_close_releases_handles_after_worker(self):
        baseline = open_connection_count()
        svc = TaskService(self.root / "state", adapter=ImmediateAdapter())
        try:
            svc.start_task(
                "observe", task_id="w1",
                steps=[{"kind": "observe"}, {"kind": "observe"}],
                wait=False,
            )
        finally:
            svc.close()
        self.assertEqual(open_connection_count(), baseline)
        self.assertEqual(svc.persistence.sidecar_leftovers(), [])
        self.assertEqual(open_descriptors_for(self.db), [])
        os.replace(self.db, self.root / "moved.sqlite3")

    def test_service_context_manager_and_idempotent_close(self):
        baseline = open_connection_count()
        with TaskService(self.root / "state") as svc:
            svc.start_task("observe", task_id="c1")
        svc.close()
        self.assertEqual(open_connection_count(), baseline)
        self.assertEqual(open_descriptors_for(self.db), [])


if __name__ == "__main__":
    unittest.main()
