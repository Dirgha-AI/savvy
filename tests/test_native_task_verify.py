"""Tests for task-completion verification on finished() claims (CU-63)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    NativeLoop,
    RunStatus,
    ScriptedTransport,
    StaticObserver,
)
from savvy.receipts import ReceiptLog  # noqa: E402
from savvy.task_verify import (  # noqa: E402
    AllOfVerifier,
    FileExistsVerifier,
    TextContainsVerifier,
)


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class VerifierUnitTests(unittest.TestCase):
    def test_file_exists_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.txt"
            verifier = FileExistsVerifier(path)
            ok, reason = verifier.verify(None, "")
            self.assertFalse(ok)
            self.assertIn("file missing", reason)
            self.assertNotIn(tmp, reason)
            path.write_text("done")
            ok, reason = verifier.verify(None, "")
            self.assertTrue(ok)
            self.assertIn("file exists: report.txt", reason)

    def test_text_contains_verifier(self):
        verifier = TextContainsVerifier("Quarterly Report")
        self.assertTrue(verifier.verify(None, "Saved the quarterly report to disk")[0])
        self.assertFalse(verifier.verify(None, "Saved something else")[0])
        self.assertFalse(verifier.verify(None, "")[0])
        with self.assertRaises(ValueError):
            TextContainsVerifier("   ")

    def test_all_of_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.txt"
            path.write_text("x")
            both = AllOfVerifier(FileExistsVerifier(path), TextContainsVerifier("saved"))
            ok, reason = both.verify(None, "saved it")
            self.assertTrue(ok)
            self.assertEqual(reason, "all verifiers passed")
            ok, reason = both.verify(None, "nope")
            self.assertFalse(ok)
            self.assertIn("does not contain", reason)
            with self.assertRaises(ValueError):
                AllOfVerifier()


class TaskVerifierLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts = ReceiptLog(self.tmp / "receipts.jsonl")

    def make_loop(self, replies, **kwargs):
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        return NativeLoop(receipts=self.receipts,
                          transport=ScriptedTransport(replies),
                          model="ui-tars-1.5-7b", **kwargs)

    def test_no_verifier_leaves_task_verified_none(self):
        loop = self.make_loop(["Action: finished(content='ok')"])
        result = loop.run("Finish")
        self.assertEqual(result.status, "done")
        self.assertIsNone(result.task_verified)
        self.assertIsNone(result.to_dict()["task_verified"])

    def test_verified_done(self):
        loop = self.make_loop(["Action: finished(content='saved the report')"],
                              task_verifier=TextContainsVerifier("report"))
        result = loop.run("Save the report")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.task_verified)
        self.assertIn("final text contains", result.steps[0].reason)
        kinds = [json.loads(line)["kind"] for line in self.receipts.path.read_text().splitlines()]
        self.assertEqual(kinds, ["native.done"])
        done = json.loads(self.receipts.path.read_text().splitlines()[0])
        self.assertTrue(done["payload"]["task_verified"])

    def test_unverified_done_reflects_and_continues(self):
        loop = self.make_loop([
            "Thought: done early.\nAction: finished(content='saved')",
            "Thought: actually verify.\nAction: finished(content='saved the report')",
        ], task_verifier=TextContainsVerifier("report"))
        result = loop.run("Save the report")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.task_verified)
        self.assertEqual(result.reflections, 1)
        self.assertEqual([s.status for s in result.steps], ["task_unverified", "done"])
        self.assertIn("not verified yet", result.steps[0].reflection)
        kinds = [json.loads(line)["kind"] for line in self.receipts.path.read_text().splitlines()]
        self.assertEqual(kinds, ["native.done_unverified", "native.done"])

    def test_unverified_exhausted_is_terminal(self):
        loop = self.make_loop(["Action: finished(content='nope')"],
                              task_verifier=TextContainsVerifier("report"),
                              max_reflections=0)
        result = loop.run("Save the report")
        self.assertEqual(result.status, "task_unverified")
        self.assertFalse(result.task_verified)
        self.assertIs(result.sdk_status, RunStatus.ERROR)
        self.assertEqual(result.steps[0].status, "task_unverified")
        self.assertIn("does not contain", result.reason)

    def test_file_verifier_checks_real_filesystem(self):
        target = self.tmp / "report.txt"
        loop = self.make_loop(["Action: finished(content='saved')"],
                              task_verifier=FileExistsVerifier(target),
                              max_reflections=0)
        result = loop.run("Save the report")
        self.assertEqual(result.status, "task_unverified")
        self.assertFalse(result.task_verified)
        target.write_text("report")
        self.receipts = ReceiptLog(self.tmp / "receipts2.jsonl")
        loop = self.make_loop(["Action: finished(content='saved')"],
                              task_verifier=FileExistsVerifier(target))
        result = loop.run("Save the report")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.task_verified)

    def test_callable_verifier_is_accepted(self):
        seen = {}

        def verifier(obs, final_text):
            seen["text"] = final_text
            return True, "callable ok"

        loop = self.make_loop(["Action: finished(content='ok')"], task_verifier=verifier)
        result = loop.run("Finish")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.task_verified)
        self.assertEqual(seen["text"], "ok")
        self.assertIn("callable ok", result.steps[0].reason)

    def test_verifier_exception_fails_closed(self):
        class BrokenVerifier:
            def verify(self, obs, final_text):
                raise RuntimeError("boom")

        loop = self.make_loop(["Action: finished(content='ok')"],
                              task_verifier=BrokenVerifier(), max_reflections=0)
        result = loop.run("Finish")
        self.assertEqual(result.status, "task_unverified")
        self.assertFalse(result.task_verified)
        self.assertIn("verifier error: RuntimeError", result.reason)

    def test_events_and_trace_include_task_verified(self):
        events = []
        trace = self.tmp / "trace.jsonl"
        loop = self.make_loop(["Action: finished(content='nope')"],
                              task_verifier=TextContainsVerifier("report"),
                              max_reflections=0, on_event=events.append)
        loop.run("Save the report", trace_path=trace)
        finished = events[-1]
        self.assertEqual(finished["type"], "run_finished")
        self.assertFalse(finished["task_verified"])
        self.assertEqual(finished["status"], "task_unverified")
        summary = json.loads(trace.read_text().splitlines()[-1])
        self.assertFalse(summary["task_verified"])
        self.assertEqual(summary["status"], "task_unverified")


class TaskVerifyCliTests(unittest.TestCase):
    def test_cli_verify_file_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "script.jsonl"
            script.write_text(json.dumps("Action: finished(content='saved')") + "\n")
            target = tmp_path / "report.txt"
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Save the report", "--script", str(script),
                "--verify-file", str(target), "--max-reflections", "0", "--json"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "task_unverified")
            self.assertFalse(payload["task_verified"])
            target.write_text("report")
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Save the report", "--script", str(script),
                "--verify-file", str(target), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "done")
            self.assertTrue(payload["task_verified"])

    def test_cli_verify_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "script.jsonl"
            script.write_text(json.dumps("Action: finished(content='all done')") + "\n")
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Finish", "--script", str(script),
                "--verify-text", "all done", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["task_verified"])

    def test_cli_rejects_both_verifiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "script.jsonl"
            script.write_text(json.dumps("Action: finished()") + "\n")
            code, _out, err = run_cli(native_cli.cmd_run, [
                "--instruction", "Finish", "--script", str(script),
                "--verify-file", "/tmp/x", "--verify-text", "x"])
            self.assertEqual(code, 2)
            self.assertIn("at most one", err)


if __name__ == "__main__":
    unittest.main()
