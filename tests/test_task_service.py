"""Task service tests: state machine, cancellation, events, approvals, artifacts."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.receipts import verify  # noqa: E402
from savvy.task_service import (  # noqa: E402
    ApprovalDenied,
    InvalidAction,
    InvalidTransition,
    RequestAlreadyAnswered,
    ScreenshotUnsupported,
    TaskError,
    TaskExists,
    TaskNotFound,
    TaskService,
    TaskState,
    UnknownRequest,
    transition_state,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        self.now += 0.001
        return self.now


class FakeAdapter:
    """No screen control: records calls and returns scripted outcomes."""

    def __init__(self, *, capture_bytes: bytes | None = None,
                 block_event: threading.Event | None = None) -> None:
        self.calls = []
        self.captures = 0
        self.capture_bytes = capture_bytes
        self.block_event = block_event
        self.started = threading.Event()

    def execute(self, action, context, *, approved=False):
        self.calls.append((action.kind, action.text, approved))
        if action.target == "ask":
            answer = context.request_input("which value?")
            self.calls.append(("answer", answer, approved))
            return {"status": "executed", "reason": "answered"}
        if self.block_event is not None and action.target == "block":
            self.started.set()
            context.wait_cancel(2.0)
            return {"status": "failed", "reason": "cancelled by adapter"}
        return {"status": "executed", "reason": "fake dispatched"}

    def capture(self, context):
        if self.capture_bytes is None:
            raise ScreenshotUnsupported("screenshot_unsupported: fake has no image")
        self.captures += 1
        return self.capture_bytes


class TransitionTests(unittest.TestCase):
    def test_named_transitions_and_terminal_states(self):
        self.assertEqual(transition_state(TaskState.PENDING, "start"), TaskState.RUNNING)
        self.assertEqual(transition_state(TaskState.RUNNING, "pause"), TaskState.PAUSED)
        self.assertEqual(transition_state(TaskState.PAUSED, "resume"), TaskState.RUNNING)
        self.assertEqual(transition_state(TaskState.RUNNING, "complete"), TaskState.COMPLETED)
        self.assertEqual(transition_state(TaskState.RUNNING, "fail"), TaskState.FAILED)
        self.assertEqual(transition_state(TaskState.PAUSED, "stop"), TaskState.STOPPED)
        for state in (TaskState.STOPPED, TaskState.FAILED, TaskState.COMPLETED):
            for event in ("start", "pause", "resume", "stop", "complete", "fail"):
                with self.assertRaises(InvalidTransition):
                    transition_state(state, event)
        with self.assertRaises(InvalidTransition):
            transition_state(TaskState.PAUSED, "complete")
        with self.assertRaises(InvalidTransition):
            transition_state(TaskState.PENDING, "pause")


class ServiceLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"

    def _service(self, **kwargs):
        return TaskService(self.state, clock=FakeClock(), **kwargs)

    def test_start_status_pause_resume_stop_and_reload(self):
        svc = self._service(adapter=FakeAdapter())
        started = svc.start_task("open the browser", task_id="t1")
        self.assertEqual(started["task_id"], "t1")
        self.assertEqual((started["state"], started["status"]), ("running", "running"))
        self.assertEqual(started["goal"], "open the browser")
        events = svc.events("t1")["events"]
        self.assertEqual([e["kind"] for e in events], ["task.created", "task.started"])
        self.assertEqual([e["seq"] for e in events], [0, 1])

        paused = svc.pause("t1")
        self.assertEqual(paused["state"], "paused")
        with self.assertRaises(InvalidTransition):
            svc.pause("t1")
        with self.assertRaises(InvalidTransition):
            svc.submit_action("t1", {"kind": "observe"})
        resumed = svc.resume("t1")
        self.assertEqual(resumed["state"], "running")
        with self.assertRaises(InvalidTransition):
            svc.resume("t1")
        stopped = svc.stop("t1")
        self.assertEqual(stopped["state"], "stopped")
        with self.assertRaises(InvalidTransition):
            svc.stop("t1")

        # New process/service over the same state directory sees the same state.
        reloaded = self._service(adapter=FakeAdapter())
        status = reloaded.status("t1")
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(status["event_count"], 5)
        self.assertEqual([e["kind"] for e in reloaded.events("t1")["events"]],
                         ["task.created", "task.started", "task.paused",
                          "task.resumed", "task.stopped"])
        ok, detail = verify(svc.receipts_path)
        self.assertTrue(ok, detail)

    def test_duplicate_id_and_unknown_task_fail_closed(self):
        svc = self._service(adapter=FakeAdapter())
        svc.start_task("one", task_id="dup")
        with self.assertRaises(TaskExists):
            svc.start_task("two", task_id="dup")
        with self.assertRaises(TaskNotFound):
            svc.status("missing")
        with self.assertRaises(TaskNotFound):
            svc.stop("missing")
        svc.stop("dup")
        with self.assertRaises(InvalidTransition):
            svc.inject("dup", "stopped task")

    def test_empty_steps_complete_immediately(self):
        svc = self._service(adapter=FakeAdapter())
        started = svc.start_task("nothing to do", task_id="empty", steps=[])
        self.assertEqual(started["state"], "completed")
        self.assertEqual([e["kind"] for e in svc.events("empty")["events"]][-1],
                         "task.completed")

    def test_steps_run_through_fake_adapter_and_complete(self):
        adapter = FakeAdapter()
        svc = self._service(adapter=adapter)
        started = svc.start_task("dry steps", task_id="s1", steps=[
            {"kind": "observe"},
            {"kind": "read", "target": "title"},
        ])
        self.assertIn(started["state"], ("running", "completed"))
        done = svc.wait_task("s1", timeout=5.0)
        self.assertEqual(done["state"], "completed")
        self.assertEqual([c[:2] for c in adapter.calls],
                         [("observe", ""), ("read", "")])
        kinds = [e["kind"] for e in svc.events("s1")["events"]]
        self.assertEqual(kinds, ["task.created", "task.started",
                                 "action.started", "action.result",
                                 "action.started", "action.result",
                                 "task.completed"])

    def test_stop_cancels_in_flight_worker(self):
        adapter = FakeAdapter()
        adapter.block_event = threading.Event()
        svc = self._service(adapter=adapter)
        svc.start_task("block", task_id="c1", steps=[
            {"kind": "read", "target": "block"},
            {"kind": "observe"},
        ])
        self.assertTrue(adapter.started.wait(timeout=2.0))
        stopped = svc.stop("c1")
        self.assertEqual(stopped["state"], "stopped")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            kinds = [e["kind"] for e in svc.events("c1")["events"]]
            if kinds.count("action.result") == 1:
                break
            time.sleep(0.01)
        kinds = [e["kind"] for e in svc.events("c1")["events"]]
        self.assertIn("task.stopped", kinds)
        self.assertNotIn("task.completed", kinds)
        # The second step never ran.
        self.assertEqual([c[0] for c in adapter.calls], ["read"])
        self.assertEqual(svc.status("c1")["state"], "stopped")

    def test_pause_holds_next_step_until_resume(self):
        entered = threading.Event()
        release = threading.Event()
        seen = []

        class PausingAdapter:
            def execute(self, action, context, *, approved=False):
                seen.append(action.kind)
                if action.kind == "observe":
                    entered.set()
                    release.wait(2.0)
                return {"status": "executed"}

        svc = self._service(adapter=PausingAdapter())
        svc.start_task("p", task_id="p1", steps=[
            {"kind": "observe"}, {"kind": "read"},
        ])
        self.assertTrue(entered.wait(timeout=2.0))
        self.assertEqual(svc.pause("p1")["state"], "paused")
        release.set()
        # Give the worker a moment to finish step one and observe the pause.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(svc.events("p1")["events"]) < 3:
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(seen, ["observe"])
        self.assertEqual(svc.status("p1")["state"], "paused")
        resumed = svc.resume("p1")
        self.assertEqual(resumed["state"], "running")
        done = svc.wait_task("p1", timeout=2.0)
        self.assertEqual(done["state"], "completed")
        self.assertEqual(seen, ["observe", "read"])


class OperatorControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"

    def test_inject_while_live_and_event_order(self):
        svc = TaskService(self.state, adapter=FakeAdapter(), clock=FakeClock())
        svc.start_task("g", task_id="i1")
        injected = svc.inject("i1", "focus the address bar")
        self.assertEqual(injected["event"]["kind"], "task.injected")
        self.assertEqual(injected["event"]["data"]["message"], "focus the address bar")
        svc.pause("i1")
        injected2 = svc.inject("i1", "keep going while paused")
        self.assertEqual(injected2["event"]["kind"], "task.injected")
        with self.assertRaises(InvalidAction):
            svc.inject("i1", "")
        seqs = [e["seq"] for e in svc.events("i1")["events"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs, list(range(len(seqs))))

    def test_request_input_and_respond_handshake(self):
        adapter = FakeAdapter()
        svc = TaskService(self.state, adapter=adapter, clock=FakeClock())
        svc.start_task("ask", task_id="r1", steps=[
            {"kind": "read", "target": "ask"},
        ])
        deadline = time.monotonic() + 2.0
        request_id = None
        while time.monotonic() < deadline:
            pending = svc.status("r1")["pending_requests"]
            if pending:
                request_id = pending[0]
                break
            time.sleep(0.01)
        self.assertEqual(request_id, "req-1")
        with self.assertRaises(UnknownRequest):
            svc.respond("r1", "req-999", "nope")
        result = svc.respond("r1", request_id, "report.csv")
        self.assertEqual(result["request_id"], request_id)
        with self.assertRaises(RequestAlreadyAnswered):
            svc.respond("r1", request_id, "again")
        done = svc.wait_task("r1", timeout=2.0)
        self.assertEqual(done["state"], "completed")
        self.assertIn(("answer", "report.csv", False), adapter.calls)
        self.assertEqual([c[:2] for c in adapter.calls[:2]],
                         [("read", ""), ("answer", "report.csv")])
        kinds = [e["kind"] for e in svc.events("r1")["events"]]
        self.assertEqual(kinds, ["task.created", "task.started",
                                 "action.started", "task.input_requested",
                                 "task.responded", "action.result",
                                 "task.completed"])

    def test_respond_with_single_pending_request_without_id(self):
        svc = TaskService(self.state, adapter=FakeAdapter(), clock=FakeClock())
        svc.start_task("g", task_id="r2")
        req = svc.request_input("r2", "value?")
        result = svc.respond("r2", None, "42")
        self.assertEqual(result["request_id"], req)
        self.assertEqual(svc.status("r2")["answered_requests"], [req])


class ApprovalAndArtifactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"

    def test_mutating_action_requires_approval_and_approval_is_single_use(self):
        adapter = FakeAdapter()
        svc = TaskService(self.state, adapter=adapter, clock=FakeClock())
        svc.start_task("g", task_id="a1")
        action = {"kind": "click", "text": "save", "target": "save-button"}
        needed = svc.submit_action("a1", action)
        self.assertEqual(needed["status"], "needs_approval")
        self.assertEqual(needed["code"], "approval_required")
        self.assertEqual(adapter.calls, [])  # nothing dispatched
        events = [e["kind"] for e in svc.events("a1")["events"]]
        self.assertIn("approval.required", events)

        issued = svc.issue_approval(action, task_id="a1")
        self.assertTrue(issued["approval_id"].startswith("ap-"))
        self.assertNotIn("signature", issued)
        ran = svc.submit_action("a1", action, approval_id=issued["approval_id"])
        self.assertEqual(ran["status"], "executed")
        self.assertEqual(adapter.calls, [("click", "save", True)])
        reused = svc.submit_action("a1", action, approval_id=issued["approval_id"])
        self.assertEqual(reused["status"], "approval_denied")
        self.assertEqual(len(adapter.calls), 1)

    def test_wrong_action_and_unknown_approval_are_denied(self):
        adapter = FakeAdapter()
        svc = TaskService(self.state, adapter=adapter, clock=FakeClock())
        svc.start_task("g", task_id="a2")
        original = {"kind": "click", "text": "save", "target": "save-button"}
        issued = svc.issue_approval(original, task_id="a2")
        changed = {"kind": "click", "text": "delete", "target": "save-button"}
        denied = svc.submit_action("a2", changed, approval_id=issued["approval_id"])
        self.assertEqual(denied["status"], "approval_denied")
        self.assertIn("action mismatch", denied["reason"])
        unknown = svc.submit_action("a2", original, approval_id="ap-nope")
        self.assertEqual(unknown["status"], "approval_denied")
        self.assertEqual(adapter.calls, [])
        # The mismatched attempt did not burn the token for the right action.
        ok = svc.submit_action("a2", original, approval_id=issued["approval_id"])
        self.assertEqual(ok["status"], "executed")

    def test_destructive_action_requires_approval_id_and_gate_blocks_hard_rules(self):
        adapter = FakeAdapter()
        svc = TaskService(self.state, adapter=adapter, clock=FakeClock())
        svc.start_task("g", task_id="a3")
        destructive = {"kind": "click", "text": "delete all files", "target": "button"}
        needed = svc.submit_action("a3", destructive)
        self.assertEqual(needed["status"], "needs_approval")
        issued = svc.issue_approval(destructive, task_id="a3")
        ran = svc.submit_action("a3", destructive, approval_id=issued["approval_id"])
        self.assertEqual(ran["status"], "executed")
        self.assertTrue(adapter.calls[-1][2])  # approved flag reached adapter

        # Hard-rule block never reaches the adapter and fails the task closed.
        blocked = svc.submit_action("a3", {"kind": "script", "text": "sudo rm -rf /"})
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["code"], "gate_block")
        self.assertEqual(svc.status("a3")["state"], "failed")
        self.assertEqual(len([c for c in adapter.calls if c[0] == "script"]), 0)

    def test_injected_approval_source_denied(self):
        svc = TaskService(self.state, adapter=FakeAdapter(), clock=FakeClock())
        svc.start_task("g", task_id="a4")
        with self.assertRaises(ApprovalDenied):
            svc.issue_approval({"kind": "click", "text": "save"},
                               task_id="a4", source="injected")

    def test_screenshots_are_receipt_referenced_artifacts(self):
        png = b"\x89PNG\r\n\x1a\nfake-screenshot-payload"
        adapter = FakeAdapter(capture_bytes=png)
        svc = TaskService(self.state, adapter=adapter, clock=FakeClock())
        svc.start_task("g", task_id="s1")
        record = svc.capture_screenshot("s1", name="step-1")
        self.assertEqual(record["artifact_kind"], "screenshot")
        self.assertEqual(len(record["artifact_sha256"]), 64)
        self.assertTrue(Path(record["artifact_path"]).exists())
        self.assertEqual(Path(record["artifact_path"]).read_bytes(), png)
        self.assertTrue(record["artifact_path"].startswith(str(self.state / "artifacts")))
        self.assertTrue(record["receipt_hash"])
        listing = svc.screenshots("s1")
        self.assertEqual(len(listing["screenshots"]), 1)
        item = listing["screenshots"][0]
        self.assertEqual(item["sha256"], record["artifact_sha256"])
        self.assertEqual(item["receipt_hash"], record["receipt_hash"])
        self.assertEqual(svc.status("s1")["screenshot_count"], 1)
        ok, detail = verify(svc.receipts_path)
        self.assertTrue(ok, detail)
        receipts_text = svc.receipts_path.read_text(encoding="utf-8")
        self.assertNotIn("fake-screenshot-payload", receipts_text)
        self.assertIn(record["artifact_sha256"], receipts_text)
        # The artifact event is in the ordered log as well.
        kinds = [e["kind"] for e in svc.events("s1")["events"]]
        self.assertEqual(kinds[-1], "artifact.stored")

    def test_missing_capture_backend_fails_closed(self):
        svc = TaskService(self.state, clock=FakeClock())
        svc.start_task("g", task_id="s2")
        with self.assertRaises(ScreenshotUnsupported) as ctx:
            svc.capture_screenshot("s2")
        self.assertEqual(ctx.exception.code, "screenshot_unsupported")
        self.assertEqual(svc.screenshots("s2")["screenshots"], [])

    def test_default_adapter_is_dry_run_actuator(self):
        svc = TaskService(self.state, clock=FakeClock())
        svc.start_task("g", task_id="d1")
        read = svc.submit_action("d1", {"kind": "observe"})
        self.assertEqual(read["status"], "dry_run")
        # A mutating action needs an approval id in the task surface; once
        # approved the dry-run actuator plans without dispatching.
        click = {"kind": "click", "text": "save"}
        issued = svc.issue_approval(click, task_id="d1")
        result = svc.submit_action("d1", click, approval_id=issued["approval_id"])
        self.assertEqual(result["status"], "dry_run")


if __name__ == "__main__":
    unittest.main()
