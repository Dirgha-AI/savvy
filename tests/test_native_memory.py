"""Tests for memory recall and write-back in the native loop (CU-65)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.memory import SessionMemory  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    NativeLoop,
    ScriptedTransport,
    StaticObserver,
)
from savvy.receipts import ReceiptLog  # noqa: E402


class FakeNote:
    def __init__(self, text):
        self.text = text


class FakeMemory:
    def __init__(self, notes=None, fail_search=False):
        self.notes = list(notes or [])
        self.added = []
        self.queries = []
        self.fail_search = fail_search

    def search(self, query, limit=10):
        self.queries.append((query, limit))
        if self.fail_search:
            raise RuntimeError("memory down")
        return [FakeNote(text) for text in self.notes[:limit]]

    def add(self, text, tags=(), task_id="default"):
        self.added.append({"text": text, "tags": tuple(tags), "task_id": task_id})
        return FakeNote(text)


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class MemoryRecallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts = ReceiptLog(self.tmp / "receipts.jsonl")

    def make_loop(self, replies, **kwargs):
        transport = ScriptedTransport(replies)
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        loop = NativeLoop(receipts=self.receipts, transport=transport,
                          model="ui-tars-1.5-7b", **kwargs)
        return loop, transport

    def test_memory_limit_must_be_non_negative(self):
        with self.assertRaises(ValueError):
            self.make_loop(["Action: finished()"], memory=FakeMemory(), memory_limit=-1)

    def test_recalled_notes_are_added_to_the_system_prompt(self):
        memory = FakeMemory(["The search box is at the top of the page.",
                             "Press Enter to submit the query."])
        events = []
        loop, transport = self.make_loop(
            ["Action: finished(content='ok')"], memory=memory,
            memory_limit=2, on_event=events.append)
        result = loop.run("Search for the quarterly report")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.memory_recalled, 2)
        self.assertEqual(memory.queries, [("Search for the quarterly report", 2)])
        system = transport.calls[0][0]["content"]
        self.assertIn("## Relevant prior experience", system)
        self.assertIn("- The search box is at the top of the page.", system)
        self.assertIn("- Press Enter to submit the query.", system)
        self.assertEqual(events[0]["memory_recalled"], 2)
        self.assertEqual(events[-1]["memory_recalled"], 2)
        self.assertEqual(result.to_dict()["memory_recalled"], 2)

    def test_memory_limit_zero_disables_recall(self):
        memory = FakeMemory(["something"])
        loop, transport = self.make_loop(["Action: finished()"], memory=memory,
                                         memory_limit=0)
        result = loop.run("Search")
        self.assertEqual(result.memory_recalled, 0)
        self.assertEqual(memory.queries, [])
        self.assertNotIn("Relevant prior experience", transport.calls[0][0]["content"])

    def test_search_failure_is_ignored(self):
        memory = FakeMemory(["x"], fail_search=True)
        loop, transport = self.make_loop(["Action: finished()"], memory=memory)
        result = loop.run("Search")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.memory_recalled, 0)
        self.assertNotIn("Relevant prior experience", transport.calls[0][0]["content"])

    def test_recalled_text_is_redacted(self):
        memory = FakeMemory(["password: hunter2", "normal note"])
        loop, transport = self.make_loop(["Action: finished()"], memory=memory)
        loop.run("Log in")
        system = transport.calls[0][0]["content"]
        self.assertNotIn("hunter2", system)
        self.assertIn("[redacted credential]", system)
        self.assertIn("- normal note", system)

    def test_memory_write_stores_outcome_on_done(self):
        memory = FakeMemory()
        loop, _transport = self.make_loop(
            ["Action: finished(content='Searched for the quarterly report')"],
            memory=memory, memory_write=True)
        result = loop.run("Search for the quarterly report")
        self.assertEqual(result.status, "done")
        self.assertEqual(len(memory.added), 1)
        added = memory.added[0]
        self.assertIn("Search for the quarterly report", added["text"])
        self.assertIn("Searched for the quarterly report", added["text"])
        self.assertEqual(added["tags"], ("native", "done"))
        self.assertEqual(added["task_id"], "native")

    def test_memory_write_is_off_by_default(self):
        memory = FakeMemory()
        loop, _transport = self.make_loop(["Action: finished()"], memory=memory)
        loop.run("Search")
        self.assertEqual(memory.added, [])

    def test_memory_write_not_called_when_run_not_done(self):
        memory = FakeMemory()
        loop, _transport = self.make_loop(
            ["Action: call_user(content='need login')"], memory=memory,
            memory_write=True)
        result = loop.run("Search")
        self.assertEqual(result.status, "user_input_required")
        self.assertEqual(memory.added, [])

    def test_memory_add_failure_is_ignored(self):
        class BrokenAdd(FakeMemory):
            def add(self, text, tags=(), task_id="default"):
                raise ValueError("sensitive text")

        loop, _transport = self.make_loop(
            ["Action: finished(content='ok')"], memory=BrokenAdd(), memory_write=True)
        result = loop.run("Search")
        self.assertEqual(result.status, "done")

    def test_memory_write_redacts_credential_text(self):
        memory = FakeMemory()
        loop, _transport = self.make_loop(
            ["Action: finished(content='done')"], memory=memory, memory_write=True)
        loop.run("type password: hunter2 into the form")
        self.assertEqual(len(memory.added), 1)
        stored = memory.added[0]["text"]
        self.assertNotIn("hunter2", stored)
        self.assertIn("[redacted credential]", stored)

    def test_memory_write_redacts_vault_secrets(self):
        from savvy.vault import InMemoryVault

        secret = "V4ult-S3cret-9182"
        vault = InMemoryVault()
        vault.put("bank_password", secret, domains=("bank.example",),
                  apps=("browser",), targets=("login-password",), actions=("type",))
        memory = FakeMemory()
        loop, _transport = self.make_loop(
            ["Action: finished(content='ok')"], memory=memory, memory_write=True,
            vault=vault)
        loop.run(f"log in with {secret}")
        self.assertEqual(len(memory.added), 1)
        stored = memory.added[0]["text"]
        self.assertNotIn(secret, stored)
        self.assertIn("[SECRET]", stored)

    def test_memory_recalled_counts_only_kept_notes(self):
        long_notes = [f"note {i} " + "x" * 390 for i in range(10)]
        memory = FakeMemory(long_notes)
        loop, transport = self.make_loop(
            ["Action: finished()"], memory=memory, memory_limit=10)
        result = loop.run("Search")
        system = transport.calls[0][0]["content"]
        block = system.split("## Relevant prior experience", 1)[1]
        kept = [line for line in block.splitlines() if line.startswith("- ")]
        self.assertEqual(result.memory_recalled, len(kept))
        self.assertLess(result.memory_recalled, 10)
        self.assertGreater(result.memory_recalled, 0)


class MemoryCliTests(unittest.TestCase):
    def test_cli_memory_recall_and_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            memory_path = tmp_path / "memory.json"
            memory = SessionMemory()
            memory.add("The search box is at the top of the page.", tags=("ui",))
            memory.save(memory_path)
            script = tmp_path / "script.jsonl"
            script.write_text(json.dumps(
                "Action: finished(content='Searched for the quarterly report')") + "\n")
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Search for the quarterly report",
                "--script", str(script), "--memory", str(memory_path),
                "--memory-write", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["memory_recalled"], 1)
            self.assertEqual(payload["memory_path"], str(memory_path))
            reloaded = SessionMemory.load(memory_path)
            texts = [note.text for note in reloaded.notes(limit=None)]
            self.assertTrue(any("Search for the quarterly report" in t for t in texts))

    def test_cli_memory_file_is_created_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            memory_path = tmp_path / "new-memory.json"
            script = tmp_path / "script.jsonl"
            script.write_text(json.dumps("Action: finished(content='ok')") + "\n")
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Finish", "--script", str(script),
                "--memory", str(memory_path), "--memory-write", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["memory_recalled"], 0)
            self.assertTrue(memory_path.exists())
            self.assertEqual(len(SessionMemory.load(memory_path)), 1)

    def test_cli_memory_write_requires_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "script.jsonl"
            script.write_text(json.dumps("Action: finished()") + "\n")
            code, _out, err = run_cli(native_cli.cmd_run, [
                "--instruction", "Finish", "--script", str(script),
                "--memory-write"])
            self.assertEqual(code, 2)
            self.assertIn("--memory-write requires --memory", err)

    def test_cli_rejects_bad_memory_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            memory_path = tmp_path / "bad.json"
            memory_path.write_text("{not json")
            script = tmp_path / "script.jsonl"
            script.write_text(json.dumps("Action: finished()") + "\n")
            code, _out, err = run_cli(native_cli.cmd_run, [
                "--instruction", "Finish", "--script", str(script),
                "--memory", str(memory_path)])
            self.assertEqual(code, 2)
            self.assertIn("error:", err)


if __name__ == "__main__":
    unittest.main()
