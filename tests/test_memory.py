"""Session memory tests: add/list/filter, search, summarize, transfer, persistence."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.memory import (  # noqa: E402
    MAX_TEXT,
    MEMORY_VERSION,
    Note,
    SessionMemory,
)


def make(*texts, **kwargs):
    memory = SessionMemory()
    for text in texts:
        memory.add(text, **kwargs)
    return memory


class AddListFilterTests(unittest.TestCase):
    def test_add_returns_note_and_lists_newest_first(self):
        memory = SessionMemory()
        first = memory.add("first")
        second = memory.add("second")
        self.assertIsInstance(first, Note)
        self.assertEqual(first.tags, ())
        self.assertEqual(first.task_id, "default")
        self.assertIsInstance(first.created_at, float)
        self.assertEqual([n.text for n in memory.notes()], ["second", "first"])
        self.assertEqual([n.id for n in memory.notes()], [second.id, first.id])

    def test_ids_are_monotonic(self):
        memory = make("a", "b", "c")
        ids = [n.id for n in reversed(memory.notes())]
        self.assertEqual(ids, ["n0001", "n0002", "n0003"])

    def test_filter_by_task_and_tag(self):
        memory = SessionMemory()
        memory.add("alpha", tags=("x",), task_id="t1")
        memory.add("beta", task_id="t2")
        memory.add("gamma", tags=("y",), task_id="t1")
        self.assertEqual([n.text for n in memory.notes(task_id="t1")], ["gamma", "alpha"])
        self.assertEqual([n.text for n in memory.notes(tag="x")], ["alpha"])
        self.assertEqual(
            [n.text for n in memory.notes(task_id="t1", tag="y")], ["gamma"]
        )
        self.assertEqual(len(memory.notes(task_id="missing")), 0)

    def test_limit_and_length(self):
        memory = make("a", "b", "c")
        self.assertEqual(len(memory), 3)
        self.assertEqual(len(memory.notes(limit=2)), 2)
        self.assertEqual(memory.notes(limit=2)[0].text, "c")
        self.assertEqual(len(memory.notes(limit=None)), 3)


class ValidationTests(unittest.TestCase):
    def test_empty_text_rejected(self):
        memory = SessionMemory()
        for text in ("", "   ", "\n\t"):
            with self.assertRaises(ValueError):
                memory.add(text)
        self.assertEqual(len(memory), 0)

    def test_sensitive_text_rejected(self):
        memory = SessionMemory()
        with self.assertRaisesRegex(ValueError, "sensitive text"):
            memory.add("mail me at salik@example.com")
        with self.assertRaisesRegex(ValueError, "sensitive text"):
            memory.add("password=hunter2")
        self.assertEqual(len(memory), 0)

    def test_ordinary_text_accepted(self):
        memory = SessionMemory()
        note = memory.add("The deploy window is Friday afternoon.")
        self.assertIn("Friday", note.text)

    def test_text_is_stripped_and_capped(self):
        memory = SessionMemory()
        self.assertEqual(memory.add("  hello  ").text, "hello")
        long_note = memory.add("x" * (MAX_TEXT + 500))
        self.assertEqual(len(long_note.text), MAX_TEXT)

    def test_non_string_text_rejected(self):
        with self.assertRaises(TypeError):
            SessionMemory().add(123)  # type: ignore[arg-type]

    def test_empty_task_id_rejected(self):
        with self.assertRaises(ValueError):
            SessionMemory().add("note", task_id="  ")


class SearchTests(unittest.TestCase):
    def test_ranking_longer_doc_scores_lower(self):
        memory = SessionMemory()
        dense = memory.add("alpha beta beta gamma")
        sparse = memory.add("alpha beta delta epsilon zeta")
        memory.add("gamma delta only")
        hits = memory.search("beta")
        self.assertEqual([n.id for n in hits], [dense.id, sparse.id])
        self.assertEqual(memory.search("beta", limit=1), [hits[0]])

    def test_ties_break_by_id(self):
        memory = make("alpha", "alpha")
        hits = memory.search("alpha")
        self.assertEqual([n.id for n in hits], ["n0001", "n0002"])

    def test_no_match_and_empty_query(self):
        memory = make("alpha beta")
        self.assertEqual(memory.search("zulu"), [])
        self.assertEqual(memory.search(""), [])
        self.assertEqual(memory.search("alpha", limit=0), [])

    def test_search_is_case_insensitive(self):
        memory = make("Deploy the Build")
        self.assertEqual(len(memory.search("deploy BUILD")), 1)


class SummarizeTests(unittest.TestCase):
    def test_bullets_most_recent_first(self):
        memory = make("first note", "second note")
        summary = memory.summarize()
        lines = summary.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("- second note"))
        self.assertTrue(lines[1].startswith("- first note"))

    def test_task_filter_and_tags(self):
        memory = SessionMemory()
        memory.add("tagged one", tags=("ops",), task_id="t1")
        memory.add("other tenant", task_id="t2")
        summary = memory.summarize(task_id="t1")
        self.assertIn("tagged one", summary)
        self.assertIn("[ops]", summary)
        self.assertNotIn("other tenant", summary)

    def test_truncation(self):
        memory = make("a" * 100, "b" * 100)
        summary = memory.summarize(max_chars=30)
        self.assertLessEqual(len(summary), 30)
        self.assertTrue(summary.startswith("- "))

    def test_empty_memory(self):
        self.assertEqual(SessionMemory().summarize(), "")


class ExportImportTests(unittest.TestCase):
    def test_round_trip(self):
        memory = SessionMemory()
        memory.add("one", tags=("a",), task_id="t1")
        memory.add("two", task_id="t1")
        memory.add("elsewhere", task_id="t2")
        exported = memory.export_task("t1")
        self.assertEqual(exported["version"], MEMORY_VERSION)
        self.assertEqual(len(exported["notes"]), 2)
        for entry in exported["notes"]:
            self.assertEqual(
                set(entry), {"id", "text", "tags", "task_id", "created_at"}
            )
        fresh = SessionMemory()
        self.assertEqual(fresh.import_task(exported), 2)
        original = sorted(memory.notes(task_id="t1"), key=lambda n: n.id)
        loaded = sorted(fresh.notes(task_id="t1"), key=lambda n: n.id)
        self.assertEqual([n.text for n in loaded], [n.text for n in original])
        self.assertEqual([n.id for n in loaded], [n.id for n in original])
        self.assertEqual([n.tags for n in loaded], [n.tags for n in original])
        self.assertEqual(
            [n.created_at for n in loaded], [n.created_at for n in original]
        )

    def test_bad_version_rejected(self):
        memory = make("note")
        exported = memory.export_task("default")
        exported["version"] = "savvy-memory-v99"
        with self.assertRaises(ValueError):
            SessionMemory().import_task(exported)

    def test_import_into_same_memory_keeps_ids_unique(self):
        memory = make("note")
        exported = memory.export_task("default")
        self.assertEqual(memory.import_task(exported), 1)
        ids = [n.id for n in memory.notes()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 2)

    def test_import_rejects_sensitive_note(self):
        exported = {
            "version": MEMORY_VERSION,
            "notes": [
                {
                    "id": "n0001",
                    "text": "key sk-live@example.com",
                    "tags": [],
                    "task_id": "t1",
                    "created_at": 1.0,
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "sensitive text"):
            SessionMemory().import_task(exported)


class SaveLoadTests(unittest.TestCase):
    def test_save_load_round_trip_and_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            memory = SessionMemory()
            memory.add("one", tags=("a",), task_id="t1")
            memory.add("two")
            memory.save(path)
            self.assertTrue(path.exists())
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["memory.json"])
            loaded = SessionMemory.load(path)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(
                [n.text for n in loaded.notes()], [n.text for n in memory.notes()]
            )
            # ids keep counting from the file's next_id
            self.assertEqual(loaded.add("three").id, "n0003")

    def test_save_creates_parent_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "deeper" / "memory.json"
            make("one").save(path)
            self.assertEqual(len(SessionMemory.load(path)), 1)

    def test_load_bad_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            path.write_text(
                json.dumps({"version": "savvy-memory-v0", "notes": []}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                SessionMemory.load(path)


class CompactTests(unittest.TestCase):
    def test_compact_drops_oldest(self):
        memory = make("one", "two", "three", "four", "five")
        self.assertEqual(memory.compact(max_notes=3), 2)
        self.assertEqual(len(memory), 3)
        self.assertEqual(
            [n.text for n in memory.notes()], ["five", "four", "three"]
        )
        # ids keep increasing after compaction
        self.assertEqual(memory.add("six").id, "n0006")

    def test_compact_noop(self):
        memory = make("one", "two")
        self.assertEqual(memory.compact(max_notes=10), 0)
        self.assertEqual(len(memory), 2)
        self.assertEqual(memory.compact(max_notes=0), 2)
        self.assertEqual(len(memory), 0)


if __name__ == "__main__":
    unittest.main()
