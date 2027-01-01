"""Persistent memory tests: lifecycle, tombstones, hash chain, tamper, CLI."""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import memory_cli  # noqa: E402
from savvy.persistent_memory import (  # noqa: E402
    GENESIS, PersistentMemory, MemoryIntegrityError, MemoryStoreError,
    record_hash, verify_store,
)


class Ticker:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 1.0
        return self.now


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.jsonl"
        self.tick = Ticker()

    def store(self, **kwargs):
        return PersistentMemory(self.path, clock=self.tick, **kwargs)

    def test_remember_recall_update_forget_and_persist(self):
        store = self.store()
        first = store.remember("Prefers dark mode in the editor", ("ui",))
        second = store.remember("Deploys happen on Fridays", ("ops",))
        self.assertEqual((first.id, second.id), ("n0001", "n0002"))
        self.assertEqual(store.recall("dark")[0].id, "n0001")
        self.assertEqual(store.recall("fridays")[0].id, "n0002")
        self.assertEqual(store.recall("nothing-matches"), [])
        self.assertEqual([n.id for n in store.notes(tag="ops")], ["n0002"])
        self.assertEqual([n.id for n in store.recall(None, limit=5)], ["n0002", "n0001"])

        updated = store.update("n0001", text="Prefers light mode", tags=("ui", "theme"))
        self.assertEqual(updated.text, "Prefers light mode")
        self.assertEqual(store.recall("light")[0].id, "n0001")

        tomb = store.forget("n0002", reason="user_request")
        self.assertEqual(tomb["reason"], "user_request")
        self.assertEqual(len(tomb["text_sha256"]), 64)
        self.assertIsNone(store.get("n0002"))
        self.assertEqual([n.id for n in store.recall(None)], ["n0001"])
        self.assertEqual(store.tombstones()[0]["note_id"], "n0002")
        self.assertNotIn("Fridays", json.dumps(store.tombstones()))
        with self.assertRaises(MemoryStoreError):
            store.forget("n0002")

        reloaded = self.store()
        self.assertEqual(reloaded.get("n0001").tags, ("ui", "theme"))
        self.assertIsNone(reloaded.get("n0002"))
        new_note = reloaded.remember("Resume the migration")
        self.assertEqual(new_note.id, "n0003")
        ok, message = reloaded.verify()
        self.assertTrue(ok, message)
        self.assertIn("5 records", message)
        stale = PersistentMemory(self.path, clock=self.tick)
        stale.remember("Second handle appends after reload")
        self.assertTrue(verify_store(self.path)[0])

    def test_sensitive_and_empty_text_are_refused(self):
        store = self.store()
        for bad in ("", "   ", "password=hunter2"):
            with self.assertRaises(ValueError):
                store.remember(bad)
        self.assertEqual(store.notes(), [])
        with self.assertRaises(TypeError):
            store.remember(123)  # type: ignore[arg-type]
        with self.assertRaises(MemoryStoreError):
            store.update("n9999", text="x")
        with self.assertRaises(MemoryStoreError):
            store.forget("n9999")

    def test_explicit_id_duplicates_and_prune(self):
        store = self.store(max_notes=0)
        store.remember("one", note_id="custom")
        with self.assertRaises(MemoryStoreError):
            store.remember("again", note_id="custom")
        store.remember("two")
        store.remember("three")
        self.assertEqual(store.prune(1), 2)
        self.assertEqual([n.text for n in store.notes()], ["three"])
        reasons = sorted(t["reason"] for t in store.tombstones())
        self.assertEqual(reasons, ["capacity", "capacity"])
        self.assertTrue(store.verify()[0])

    def test_capacity_prunes_on_remember(self):
        store = self.store(max_notes=2)
        for text in ("alpha", "beta", "gamma"):
            store.remember(text)
        self.assertEqual([n.text for n in store.notes()], ["gamma", "beta"])
        self.assertEqual(store.tombstones()[0]["note_id"], "n0001")

    def test_store_file_is_private_and_chained(self):
        store = self.store()
        store.remember("first")
        store.remember("second")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        lines = [json.loads(line) for line in self.path.read_text().splitlines()]
        self.assertEqual(lines[0]["prev"], GENESIS)
        self.assertEqual(lines[0]["hash"], record_hash(lines[0]))
        self.assertEqual(lines[1]["prev"], lines[0]["hash"])

    def test_tampering_is_detected(self):
        store = self.store()
        store.remember("first")
        store.remember("second")
        original = self.path.read_text()
        lines = original.splitlines()

        tampered_text = lines[0].replace("first", "firsT")
        self.path.write_text("\n".join([tampered_text, lines[1]]) + "\n")
        self.assertFalse(verify_store(self.path)[0])
        with self.assertRaises(MemoryIntegrityError):
            self.store()

        self.path.write_text("\n".join([lines[0]]) + "\n")        # dropped second line
        tamper = json.loads(lines[0])
        tamper["text"] = "replaced"
        self.path.write_text(json.dumps(tamper) + "\n")
        with self.assertRaises(MemoryIntegrityError):
            self.store()

        self.path.write_text("{not json\n")
        self.assertFalse(verify_store(self.path)[0])
        self.path.write_text(original)
        self.assertTrue(verify_store(self.path)[0])

    def test_tombstone_rules_and_digest_proof(self):
        store = self.store()
        note = store.remember("secret-ish plan".replace("secret-ish", "roadmap"))
        store.forget(note.id, reason="expired")
        lines = [json.loads(line) for line in self.path.read_text().splitlines()]
        self.assertEqual(lines[1]["kind"], "tombstone")
        self.assertEqual(lines[1]["text"], "")
        self.assertEqual(lines[1]["text_sha256"], lines[0]["text_sha256"])
        forged = dict(lines[1], reason="other")
        forged["hash"] = record_hash(forged)
        self.path.write_text(json.dumps(lines[0]) + "\n" + json.dumps(forged) + "\n")
        self.assertTrue(verify_store(self.path)[0])
        stale = dict(forged)
        stale["note_id"] = "n0042"
        stale["hash"] = record_hash(stale)
        self.path.write_text(json.dumps(lines[0]) + "\n" + json.dumps(stale) + "\n")
        self.assertFalse(verify_store(self.path)[0])

    def test_verify_missing_file_is_ok_and_summary(self):
        self.assertEqual(verify_store(self.path), (True, "empty store"))
        self.assertFalse(verify_store(self.path.parent / "missing" / "x.jsonl") is None)
        store = self.store()
        store.remember("hello")
        self.assertEqual(store.summary()["live"], 1)
        self.assertEqual(store.summary()["records"], 1)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "memory.jsonl")

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = memory_cli.main(argv + ["--file", self.path])
        return code, out.getvalue(), err.getvalue()

    def test_remember_recall_forget_verify(self):
        code, out, _ = self.run_cli(["remember", "Use pytest", "--tag", "dev", "--json"])
        self.assertEqual(code, 0)
        note = json.loads(out)
        self.assertEqual(note["id"], "n0001")
        self.assertEqual(note["tags"], ["dev"])

        code, out, _ = self.run_cli(["recall", "pytest", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["count"], 1)

        code, out, _ = self.run_cli(["list"])
        self.assertEqual(code, 0)
        self.assertIn("Use pytest", out)

        code, out, _ = self.run_cli(["verify"])
        self.assertEqual(code, 0)
        self.assertIn("chain ok", out)

        code, out, _ = self.run_cli(["forget", "n0001", "--reason", "done"])
        self.assertEqual(code, 0)
        self.assertIn("done", out)
        code, out, _ = self.run_cli(["recall"])
        self.assertIn("0 notes", out)

        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("{broken\n")
        code, out, _ = self.run_cli(["verify", "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        code, _, err = self.run_cli(["list"])
        self.assertEqual(code, 1)
        self.assertIn("memory failed", err)

    def test_cli_dispatch(self):
        from savvy import cli

        env_path = str(Path(self.tmp.name) / "env.jsonl")
        out = io.StringIO()
        old = os.environ.get("SAVVY_MEMORY_FILE")
        os.environ["SAVVY_MEMORY_FILE"] = env_path
        try:
            with redirect_stdout(out):
                code = cli.main(["memory", "remember", "via dispatch"])
        finally:
            if old is None:
                os.environ.pop("SAVVY_MEMORY_FILE", None)
            else:
                os.environ["SAVVY_MEMORY_FILE"] = old
        self.assertEqual(code, 0)
        self.assertIn("remembered", out.getvalue())
        self.assertTrue(Path(env_path).is_file())


if __name__ == "__main__":
    unittest.main()
