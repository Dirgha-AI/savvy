"""Task event stream tests: control semantics, redacted append-only store,
trace export/import round-trip and deterministic replay plans."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "noca"
sys.path.insert(0, str(SRC))

from savvy.noca_tasks import (  # noqa: E402
    InvalidTransition,
    RequestAlreadyAnswered,
    TaskControl,
    TaskError,
    TaskStore,
    TaskStoreError,
    UnknownRequest,
    export_trace,
    sanitize_event_data,
)
from savvy.noca_trace import compile_replay_plan, import_trace  # noqa: E402


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 1.0
        return self.now


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "events.jsonl"
        self.store = TaskStore(self.path, clock=FakeClock())

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_is_append_only_and_reloadable(self):
        self.store.append("t1", "task.started", {"query": "open browser"})
        self.store.append("t1", "task.paused", {})
        self.store.append("t2", "task.started", {"query": "other"})
        reloaded = TaskStore(self.path, clock=FakeClock())
        self.assertEqual(reloaded.task_ids(), ["t1", "t2"])
        self.assertEqual([e["seq"] for e in reloaded.events("t1")], [0, 1])
        self.assertEqual(reloaded.events("t1")[0]["ts"], 1001.0)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)

    def test_sanitize_redacts_secrets_truncates_and_drops_response_body(self):
        cleaned = sanitize_event_data({
            "token": "super-secret", "authorization": "Bearer abc.def",
            "request_body": {"password": "hunter2", "long": "x" * 5000},
            "response_body": {"secret": "never stored"},
        })
        self.assertEqual(cleaned["token"], "[REDACTED]")
        self.assertEqual(cleaned["request_body"]["password"], "[REDACTED]")
        self.assertIn("truncated", cleaned["request_body"]["long"])
        self.assertNotIn("response_body", cleaned)
        self.assertNotIn("never stored", json.dumps(cleaned))

    def test_sanitize_preserves_hex_digests_but_scrubs_free_text(self):
        digest = "a" * 30 + "123456789012" + "b" * 22
        cleaned = sanitize_event_data({
            "receipt_hash": digest,
            "artifact_sha256": digest,
            "note": digest,
        })
        self.assertEqual(cleaned["receipt_hash"], digest)
        self.assertEqual(cleaned["artifact_sha256"], digest)
        self.assertNotEqual(cleaned["note"], digest)

    def test_corrupt_store_fails_closed(self):
        self.path.write_text("{not json\n", encoding="utf-8")
        with self.assertRaises(TaskStoreError):
            TaskStore(self.path)

    def test_control_lifecycle_and_invalid_transitions(self):
        control = TaskControl(self.store, "task-1")
        self.assertEqual(control.state()["status"], "not_started")
        with self.assertRaises(InvalidTransition):
            control.pause()
        control.start("do the thing")
        self.assertEqual(control.state()["status"], "running")
        with self.assertRaises(InvalidTransition):
            control.start("again")
        control.pause()
        self.assertEqual(control.state()["status"], "paused")
        with self.assertRaises(InvalidTransition):
            control.pause()
        control.resume()
        self.assertEqual(control.state()["status"], "running")
        control.stop("succeeded")
        state = control.state()
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["event_count"], 4)
        with self.assertRaises(InvalidTransition):
            control.inject("too late")

    def test_inject_works_while_live_only(self):
        control = TaskControl(self.store, "t")
        control.start()
        control.inject("focus the address bar")
        control.pause()
        control.inject("keep going")
        events = self.store.events("t")
        self.assertEqual([e["kind"] for e in events].count("task.injected"), 2)

    def test_request_input_and_respond_handshake(self):
        control = TaskControl(self.store, "t")
        control.start()
        req = control.request_input("which file?")
        self.assertEqual(req, "req-1")
        with self.assertRaises(UnknownRequest):
            control.respond("req-999", "nope")
        control.respond(req, "report.csv")
        with self.assertRaises(RequestAlreadyAnswered):
            control.respond(req, "again")
        state = control.state()
        self.assertEqual(state["pending_requests"], [])
        self.assertEqual(state["answered_requests"], ["req-1"])
        req2 = control.request_input("next?")
        self.assertEqual(req2, "req-2")
        self.assertEqual(control.state()["pending_requests"], ["req-2"])

    def test_feedback_and_action_counters(self):
        control = TaskControl(self.store, "t")
        control.start()
        control.feedback("looks good", kind="review")
        control.feedback("one note")
        control.record_action("computer", "GET", "/v1/computer/state",
                              "computer.state", status_code=200)
        control.record_action("computer", "POST", "/v1/computer/click",
                              "computer.click", mutating=True,
                              request_body={"x": 1, "token": "secret"},
                              status_code=500, response_sha256="ab" * 32)
        state = control.state()
        self.assertEqual(state["feedback_count"], 2)
        self.assertEqual(state["request_count"], 4)
        self.assertEqual(state["error_count"], 1)
        self.assertNotIn("secret", self.path.read_text(encoding="utf-8"))

    def test_export_trace_round_trips_into_trace_import(self):
        control = TaskControl(self.store, "t")
        control.start("open the page")
        control.record_action("browser", "POST", "/v1/browser/navigate",
                              "browser.navigate", mutating=True,
                              request_body={"url": "https://example.com",
                                            "token": "do-not-export"},
                              status_code=200, response_sha256="cd" * 32)
        control.feedback("done")
        control.stop("succeeded")
        out = Path(self.tmp.name) / "export"
        exported = export_trace(self.store, "t", out)
        self.assertTrue(Path(exported["traj_path"]).exists())
        summary = json.loads(Path(exported["summary_path"]).read_text())
        self.assertEqual(summary["status"], "succeeded")
        self.assertEqual(summary["request_count"], 2)
        self.assertEqual(summary["feedback_count"], 1)
        receipts = Path(self.tmp.name) / "receipts.jsonl"
        imported = import_trace(exported["traj_path"], exported["summary_path"],
                                receipts_path=receipts)
        ok, detail = imported.verify()
        self.assertTrue(ok, detail)
        self.assertEqual(len(imported.events), 5)
        self.assertEqual(imported.summary["task_id"], "t")
        self.assertNotIn("do-not-export", Path(exported["traj_path"]).read_text())
        plan = compile_replay_plan(imported)
        self.assertEqual(plan["model_calls"], 0)
        self.assertEqual(len(plan["steps"]), 1)
        self.assertEqual(plan["steps"][0]["route"], "browser.navigate")

    def test_export_empty_task_refused(self):
        with self.assertRaises(TaskError):
            export_trace(self.store, "missing", Path(self.tmp.name) / "out")


class FixtureReplayPlanTests(unittest.TestCase):
    def test_fixture_trace_compiles_to_deterministic_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            imported = import_trace(
                FIXTURES / "traj.jsonl", FIXTURES / "summary.json",
                receipts_path=Path(tmp) / "r.jsonl",
                secrets=["super-secret-token-123"])
            ok, detail = imported.verify()
            self.assertTrue(ok, detail)
            plan = compile_replay_plan(imported)
            self.assertEqual(plan["version"], 1)
            self.assertEqual(plan["model_calls"], 0)
            self.assertEqual([s["route"] for s in plan["steps"]],
                             ["computer.state", "computer.click", "terminal.exec"])
            self.assertEqual([s["index"] for s in plan["steps"]], [0, 1, 2])
            self.assertEqual(plan["steps"][1]["args"],
                             {"state_id": "state-1", "x": 10, "y": 20})
            self.assertEqual(plan["skipped_events"], 2)
            self.assertEqual(len(plan["screenshots"]), 1)
            self.assertTrue(plan["screenshots"][0]["sha256"])
            self.assertNotIn("super-secret-token-123", json.dumps(plan))
            again = compile_replay_plan(imported)
            self.assertEqual(plan, again)


if __name__ == "__main__":
    unittest.main()
