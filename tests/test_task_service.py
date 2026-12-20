"""Task service tests: state machine, cancellation, events, approvals, artifacts."""
import json
import os
import stat
import subprocess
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
    EventConflict,
    InvalidAction,
    InvalidTransition,
    RequestAlreadyAnswered,
    ScreenshotUnsupported,
    TaskError,
    TaskExists,
    TaskNotFound,
    TaskService,
    TaskState,
    TaskStoreCorrupt,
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
        svc = TaskService(self.state, clock=FakeClock(), **kwargs)
        # Close deterministically so no SQLite handle outlives the temp dir:
        # Windows CI raised PermissionError [WinError 32] at teardown when the
        # connection was left to the interpreter's shutdown.
        self.addCleanup(svc.close)
        return svc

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


_CONCURRENCY_WORKER = r"""
import json
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from savvy.task_service import TaskService

state = Path(sys.argv[2])
label = sys.argv[3]
svc = TaskService(state, recover_on_start=False)
try:
    results = []
    for i in range(3):
        event_id = f"{label}-{i}"
        first = svc.append_event(
            "c1", "custom.event", {"label": label, "i": i}, event_id=event_id
        )
        replay = svc.append_event(
            "c1", "custom.event", {"label": label, "i": i}, event_id=event_id
        )
        results.append([first["seq"], replay["seq"]])
    shared = svc.append_event(
        "c1", "custom.shared", {"v": 1}, event_id="shared"
    )
    stored, created = svc.persistence.record_decision(
        "ap-concurrent",
        task_id="c1",
        action_hash="a" * 64,
        decision="approved",
        actor="human",
        ts=1234.5,
        risk="write",
        expires_at=2000.0,
        nonce="n",
        signature="s",
        source="human",
        result={"approval_id": "ap-concurrent", "decision": "approved"},
    )
    print(json.dumps({
        "ok": True,
        "label": label,
        "results": results,
        "shared": shared["seq"],
        "approved": stored,
        "created": created,
    }, sort_keys=True))
finally:
    svc.close()
"""


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"

    def test_restart_reloads_non_terminal_task_as_paused(self):
        svc = TaskService(self.state, adapter=FakeAdapter())
        try:
            svc.start_task("long running", task_id="r1")
            svc.close()
            adapter2 = FakeAdapter()
            svc2 = TaskService(self.state, adapter=adapter2)
            try:
                status = svc2.status("r1")
                self.assertEqual(status["state"], "paused")
                self.assertEqual(status["status"], "paused")
                events = svc2.events("r1")["events"]
                self.assertEqual(
                    [event["kind"] for event in events],
                    ["task.created", "task.started", "task.paused"],
                )
                self.assertEqual(events[-1]["data"]["reason_code"], "server_restart")
                self.assertTrue(events[-1]["data"]["recovered"])
                self.assertEqual(events[-1]["data"]["previous_state"], "running")
                self.assertEqual(adapter2.calls, [])  # never silently resumed
                transitions = svc2.transitions("r1")
                self.assertEqual(transitions[-1]["event"], "recover")
                self.assertEqual(transitions[-1]["from_state"], "running")
                self.assertEqual(transitions[-1]["to_state"], "paused")
                resumed = svc2.resume("r1")
                self.assertEqual(resumed["state"], "running")
            finally:
                svc2.close()
        finally:
            svc.close()

    def test_approval_survives_restart_and_is_action_hash_bound(self):
        action = {"kind": "click", "text": "save", "target": "save-button"}
        svc = TaskService(self.state, adapter=FakeAdapter())
        try:
            svc.start_task("g", task_id="t1")
            issued = svc.issue_approval(action, task_id="t1")
            approval_id = issued["approval_id"]
            record = svc.approval_record(approval_id)
            self.assertEqual(record["task_id"], "t1")
            self.assertEqual(record["decision"], "approved")
            self.assertEqual(record["actor"], "human")
            self.assertEqual(len(record["action_hash"]), 64)
            self.assertIsInstance(record["created_at"], float)
            self.assertIsInstance(record["timestamp"], float)
            svc.close()

            adapter2 = FakeAdapter()
            svc2 = TaskService(self.state, adapter=adapter2)
            try:
                self.assertEqual(svc2.status("t1")["state"], "paused")
                svc2.resume("t1")
                changed = {
                    "kind": "click", "text": "delete", "target": "save-button",
                }
                denied = svc2.submit_action(
                    "t1", changed, approval_id=approval_id
                )
                self.assertEqual(denied["status"], "approval_denied")
                self.assertIn("action mismatch", denied["reason"])
                self.assertEqual(adapter2.calls, [])
                ran = svc2.submit_action(
                    "t1", action, approval_id=approval_id
                )
                self.assertEqual(ran["status"], "executed")
                self.assertEqual(adapter2.calls, [("click", "save", True)])
                self.assertIsNotNone(
                    svc2.approval_record(approval_id)["consumed_at"]
                )
                reused = svc2.submit_action(
                    "t1", action, approval_id=approval_id
                )
                self.assertEqual(reused["status"], "approval_denied")
                self.assertEqual(len(adapter2.calls), 1)
            finally:
                svc2.close()
        finally:
            svc.close()

    def test_approval_decision_is_idempotent_and_rejects_mismatch(self):
        action = {"kind": "click", "text": "save", "target": "save-button"}
        changed = {"kind": "click", "text": "delete", "target": "save-button"}
        svc = TaskService(self.state, adapter=FakeAdapter())
        try:
            svc.start_task("g", task_id="t2")
            first = svc.decide_approval(
                "ap-fixed-approved",
                "approved",
                action_payload=action,
                task_id="t2",
                actor="operator-1",
            )
            replay = svc.decide_approval(
                "ap-fixed-approved",
                "approved",
                action_payload=action,
                task_id="t2",
                actor="operator-1",
            )
            self.assertEqual(replay, first)
            self.assertEqual(first["task_id"], "t2")
            self.assertEqual(first["decision"], "approved")
            self.assertEqual(first["actor"], "operator-1")
            self.assertIsInstance(first["timestamp"], float)
            self.assertEqual(len(svc.approval_decisions("ap-fixed-approved")), 1)
            with self.assertRaises(ApprovalDenied):
                svc.decide_approval(
                    "ap-fixed-approved",
                    "approved",
                    action_payload=changed,
                    task_id="t2",
                    actor="operator-1",
                )
            with self.assertRaises(ApprovalDenied):
                svc.decide_approval(
                    "ap-fixed-approved",
                    "denied",
                    action_payload=action,
                    task_id="t2",
                    actor="operator-1",
                )
            denied_first = svc.decide_approval(
                "ap-fixed-denied",
                "denied",
                action_payload=action,
                task_id="t2",
                actor="operator-2",
            )
            denied_replay = svc.decide_approval(
                "ap-fixed-denied",
                "denied",
                action_payload=action,
                task_id="t2",
                actor="operator-2",
            )
            self.assertEqual(denied_replay, denied_first)
            self.assertEqual(denied_first["decision"], "denied")
            self.assertEqual(denied_first["actor"], "operator-2")
            with self.assertRaises(ApprovalDenied):
                svc.decide_approval(
                    "ap-fixed-denied",
                    "denied",
                    action_payload=changed,
                    task_id="t2",
                    actor="operator-2",
                )
            svc.close()

            svc2 = TaskService(self.state, adapter=FakeAdapter())
            try:
                replay_after_restart = svc2.decide_approval(
                    "ap-fixed-approved", "approved"
                )
                self.assertEqual(replay_after_restart, first)
                self.assertEqual(
                    svc2.approval_record("ap-fixed-approved")["actor"],
                    "operator-1",
                )
            finally:
                svc2.close()
        finally:
            svc.close()

    def test_event_append_dedupe_ordering_and_conflict(self):
        svc = TaskService(self.state, adapter=FakeAdapter())
        try:
            svc.start_task("g", task_id="e1")
            svc.stop("e1")
            first = svc.append_event(
                "e1", "custom.event", {"n": 1}, event_id="ev-1"
            )
            self.assertEqual(first["seq"], 3)
            replay = svc.append_event(
                "e1", "custom.event", {"n": 1}, event_id="ev-1"
            )
            self.assertEqual(replay, first)
            self.assertEqual(len(svc.events("e1")["events"]), 4)
            with self.assertRaises(EventConflict):
                svc.append_event(
                    "e1", "custom.event", {"n": 2}, event_id="ev-1"
                )
            with self.assertRaises(EventConflict):
                svc.append_event(
                    "e1", "other.kind", {"n": 1}, event_id="ev-1"
                )
            second = svc.append_event(
                "e1", "custom.event", {"n": 2}, event_id="ev-2"
            )
            self.assertEqual(second["seq"], 4)
            svc.close()

            svc2 = TaskService(self.state, adapter=FakeAdapter())
            try:
                persisted_replay = svc2.append_event(
                    "e1", "custom.event", {"n": 1}, event_id="ev-1"
                )
                self.assertEqual(persisted_replay, first)
                events = svc2.events("e1")["events"]
                self.assertEqual([event["seq"] for event in events], [0, 1, 2, 3, 4])
                self.assertEqual(
                    [event["event_id"] for event in events][-2:],
                    ["ev-1", "ev-2"],
                )
                self.assertEqual(
                    [event["kind"] for event in events[:3]],
                    ["task.created", "task.started", "task.stopped"],
                )
            finally:
                svc2.close()
        finally:
            svc.close()

    def test_event_and_terminal_task_retention_prune(self):
        svc = TaskService(
            self.state,
            adapter=FakeAdapter(),
            max_events_per_task=4,
            max_terminal_tasks=100,
        )
        try:
            svc.start_task("g", task_id="p1")
            for i in range(6):
                svc.append_event(
                    "p1", "custom.event", {"i": i}, event_id=f"ev-{i}"
                )
            events = svc.events("p1")["events"]
            self.assertEqual([event["seq"] for event in events], [4, 5, 6, 7])
            status = svc.status("p1")
            self.assertEqual(status["event_count"], 8)
            self.assertEqual(status["event_seq"], 7)
            removed = svc.prune(max_events_per_task=2)
            self.assertEqual(removed, {"events": 2, "tasks": 0})
            self.assertEqual(
                [event["seq"] for event in svc.events("p1")["events"]],
                [6, 7],
            )
            for name in ("p2", "p3", "p4"):
                svc.start_task("g", task_id=name)
                svc.stop(name)
            removed_tasks = svc.prune(max_terminal_tasks=2)
            self.assertEqual(removed_tasks["tasks"], 1)
            with self.assertRaises(TaskNotFound):
                svc.status("p2")
            remaining = {
                row["task_id"] for row in svc.persistence.load_tasks()
            }
            self.assertEqual(remaining, {"p1", "p3", "p4"})
        finally:
            svc.close()

    def test_corrupt_and_partial_databases_are_quarantined(self):
        svc = TaskService(self.state, adapter=FakeAdapter())
        svc.start_task("g", task_id="c1")
        svc.stop("c1")
        svc.close()
        db_path = self.state / "tasks.sqlite3"
        self.assertTrue(db_path.exists())
        if os.name == "posix":  # Windows does not report POSIX mode bits
            self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

        db_path.write_bytes(b"not a sqlite database at all")
        with self.assertRaises(TaskStoreCorrupt) as ctx:
            TaskService(self.state)
        self.assertEqual(ctx.exception.code, "task_store_corrupt")
        quarantine = Path(ctx.exception.quarantine_path)
        self.assertTrue(quarantine.exists())
        self.assertIn(".corrupt-", quarantine.name)
        self.assertEqual(
            quarantine.read_bytes(), b"not a sqlite database at all"
        )
        self.assertFalse(db_path.exists())

        # A file with a valid header but a truncated body also fails closed.
        partial_state = Path(self.tmp.name) / "partial-state"
        svc2 = TaskService(partial_state, adapter=FakeAdapter())
        svc2.start_task("g", task_id="c2")
        svc2.close()
        partial_db = partial_state / "tasks.sqlite3"
        partial_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)
        with self.assertRaises(TaskStoreCorrupt) as ctx2:
            TaskService(partial_state)
        self.assertEqual(ctx2.exception.code, "task_store_corrupt")
        self.assertTrue(Path(ctx2.exception.quarantine_path).exists())
        self.assertFalse(partial_db.exists())

    def test_two_processes_concurrent_events_and_decisions(self):
        svc = TaskService(self.state, adapter=FakeAdapter())
        svc.start_task("g", task_id="c1")
        svc.stop("c1")
        svc.close()
        src = str(Path(__file__).resolve().parents[1] / "src")
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", _CONCURRENCY_WORKER, src,
                 str(self.state), label],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for label in ("a", "b")
        ]
        outputs = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, stderr)
            payload = json.loads(stdout.strip().splitlines()[-1])
            self.assertTrue(payload["ok"], payload)
            outputs.append(payload)
        for payload in outputs:
            self.assertEqual(
                [pair[0] for pair in payload["results"]],
                [pair[1] for pair in payload["results"]],
            )
        self.assertEqual(outputs[0]["shared"], outputs[1]["shared"])
        self.assertEqual(outputs[0]["approved"], outputs[1]["approved"])
        self.assertEqual(
            sorted(payload["created"] for payload in outputs), [False, True]
        )
        svc2 = TaskService(self.state, adapter=FakeAdapter())
        try:
            events = svc2.events("c1")["events"]
            self.assertEqual([event["seq"] for event in events], list(range(10)))
            ids = [event["event_id"] for event in events]
            self.assertEqual(len(ids), len(set(ids)))
            kinds = [event["kind"] for event in events]
            self.assertEqual(kinds.count("custom.event"), 6)
            self.assertEqual(kinds.count("custom.shared"), 1)
            self.assertEqual(
                svc2.approval_record("ap-concurrent")["decision"], "approved"
            )
            self.assertEqual(len(svc2.approval_decisions("ap-concurrent")), 1)
        finally:
            svc2.close()


if __name__ == "__main__":
    unittest.main()
