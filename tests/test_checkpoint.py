"""Checkpoint store: versioned, atomic, resumable, never media or secrets."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.checkpoint import VERSION, Checkpoint, CheckpointStore  # noqa: E402


def make(round=0, **overrides):
    fields = dict(
        task_id="task-1",
        round=round,
        session_state="acting",
        plan_remaining=["open settings", "tap ok"],
        memory_note_ids=["note-a"],
        receipt_seq=7,
        created_at=1700000000.0,
        extra={"step": "two"},
    )
    fields.update(overrides)
    return Checkpoint(**fields)


class CheckpointStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = CheckpointStore(self.root)

    # --- round trip --------------------------------------------------
    def test_save_latest_list_load_roundtrip(self):
        checkpoint = make(0)
        path = self.store.save(checkpoint)
        self.assertEqual(path, self.root / "task-1" / "000000.json")
        self.assertEqual(self.store.latest("task-1"), checkpoint)
        self.assertEqual(self.store.list_rounds("task-1"), [0])
        self.assertEqual(self.store.load("task-1", 0), checkpoint)

    def test_empty_store_reads_as_none(self):
        self.assertIsNone(self.store.latest("task-1"))
        self.assertIsNone(self.store.resume("task-1"))
        self.assertEqual(self.store.list_rounds("task-1"), [])

    def test_missing_round_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.store.load("task-1", 9)

    def test_roundtrip_through_dict(self):
        checkpoint = make(3)
        self.assertEqual(Checkpoint.from_dict(checkpoint.to_dict()), checkpoint)

    def test_resume_returns_next_round(self):
        self.store.save(make(0))
        self.store.save(make(1))
        resumed = self.store.resume("task-1")
        self.assertEqual(resumed["checkpoint"].round, 1)
        self.assertEqual(resumed["next_round"], 2)

    # --- atomicity ---------------------------------------------------
    def test_atomic_write_leaves_no_tmp_files(self):
        path = self.store.save(make(0))
        siblings = [entry for entry in path.parent.iterdir() if entry.suffix == ".tmp"]
        self.assertEqual(siblings, [])
        self.assertEqual(sorted(entry.name for entry in path.parent.iterdir()), ["000000.json"])

    # --- pruning -----------------------------------------------------
    def test_prune_keeps_newest(self):
        store = CheckpointStore(self.root, keep=3)
        for round in range(5):
            store.save(make(round))
        self.assertEqual(store.list_rounds("task-1"), [2, 3, 4])
        self.assertEqual(store.latest("task-1").round, 4)

    def test_keep_one_never_deletes_newest(self):
        store = CheckpointStore(self.root, keep=1)
        for round in range(3):
            store.save(make(round))
        self.assertEqual(store.list_rounds("task-1"), [2])
        self.assertEqual(store.load("task-1", 2).round, 2)

    def test_keep_must_be_positive(self):
        with self.assertRaises(ValueError):
            CheckpointStore(self.root, keep=0)

    def test_resave_does_not_prune_newest(self):
        store = CheckpointStore(self.root, keep=2)
        for round in range(3):
            store.save(make(round))
        store.save(make(0))  # rewrite an old round; newest round 2 must survive
        self.assertIn(2, store.list_rounds("task-1"))
        self.assertEqual(store.load("task-1", 2).round, 2)

    # --- media/secrets boundary --------------------------------------
    def test_sensitive_extra_keys_rejected(self):
        cases = [
            {"screenshot": "frame.png"},
            {"meta": {"password": "x"}},
            {"blob": [{"audio": "a"}]},
            {"token_count": 3},
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError):
                    self.store.save(make(extra=extra))
        self.assertEqual(self.store.list_rounds("task-1"), [])

    def test_sensitive_values_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save(make(plan_remaining=["set password=hunter2"]))
        with self.assertRaises(ValueError):
            self.store.save(make(extra={"note": "call 9876543210"}))

    # --- corrupt / fail-closed files ----------------------------------
    def test_corrupt_file_skipped_while_others_load(self):
        self.store.save(make(0))
        self.store.save(make(1))
        (self.root / "task-1" / "000001.json").write_text("{not json", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            latest = self.store.latest("task-1")
            resumed = self.store.resume("task-1")
        self.assertEqual(latest.round, 0)
        self.assertEqual(resumed["next_round"], 1)
        self.assertIn("skipping corrupt checkpoint", stderr.getvalue())

    def test_version_mismatch_raises_on_load(self):
        path = self.store.save(make(0))
        data = json.loads(path.read_text(encoding="utf-8"))
        data["version"] = "savvy-checkpoint-v0"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.load("task-1", 0)

    def test_version_mismatch_rejected_on_save(self):
        with self.assertRaises(ValueError):
            self.store.save(make(0, version="savvy-checkpoint-v0"))

    def test_negative_receipt_seq_raises_on_load(self):
        path = self.store.save(make(0, receipt_seq=3))
        data = json.loads(path.read_text(encoding="utf-8"))
        data["receipt_seq"] = -1
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.load("task-1", 0)

    # --- input validation --------------------------------------------
    def test_negative_round_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save(make(-1))

    def test_empty_session_state_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save(make(0, session_state=""))

    def test_unsafe_task_id_rejected(self):
        for task_id in ("", "..", "../escape", "a/b", "a\\b"):
            with self.subTest(task_id=task_id):
                with self.assertRaises(ValueError):
                    self.store.save(make(0, task_id=task_id))

    # --- JSON determinism --------------------------------------------
    def test_sorted_json_is_deterministic(self):
        first = self.store.save(make(0, extra={"z": 1, "a": 2}))
        other = CheckpointStore(self.root / "other")
        second = other.save(make(0, extra={"a": 2, "z": 1}))
        text = first.read_text(encoding="utf-8")
        self.assertEqual(text, second.read_text(encoding="utf-8"))
        self.assertEqual(text, json.dumps(json.loads(text), sort_keys=True, indent=2) + "\n")
        self.assertEqual(json.loads(text)["version"], VERSION)


if __name__ == "__main__":
    unittest.main()
