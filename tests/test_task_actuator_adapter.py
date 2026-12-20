"""Actuator-backed task adapter: gate, approval, one dispatch, read-back, receipts.

Every test uses a fake device executor, fake identity/read-back probes and a
temporary receipt chain: no screen, no device, no network, no secrets.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import Actuator  # noqa: E402
from savvy.approval import ApprovalAuthority, action_hash  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.identity_gate import (  # noqa: E402
    ElementKey,
    FreshEvidence,
    IdentityGate,
    TargetContext,
    WindowIdentity,
)
from savvy.locate import Element  # noqa: E402
from savvy.readback import (  # noqa: E402
    ReadBackSnapshot,
    WriteReadBack,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.task_service import (  # noqa: E402
    ActuatorTarget,
    ActuatorTaskAdapter,
    TaskCancelled,
    TaskService,
)

WINDOW = WindowIdentity(app_id="editor", pid=7, window_id="win-7", origin="desktop")
SAVE = Action(kind="click", text="save file", target="element")


class FakeClock:
    """Task-service clock: strictly increasing wall-clock seconds."""

    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        self.now += 0.001
        return self.now


class FakeProbeClock:
    def now_ms(self):
        return 0


class FakeSleeper:
    def sleep_ms(self, ms):
        return None


class FakeExecutor:
    """Records commands; can raise to exercise the fail-closed path."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def run(self, command):
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        return "ok"


class StaticProvider:
    def __init__(self, evidence):
        self.evidence = evidence
        self.calls = 0

    def snapshot(self, *, timeout_ms=500):
        self.calls += 1
        return self.evidence


class FakeProbe:
    def __init__(self, before, after=None):
        self.before = before
        self.after = after if after is not None else before
        self.calls = 0

    def capture(self, action, element):
        self.calls += 1
        return self.before if self.calls == 1 else self.after


def grounded(bounds=(500, 1100, 200, 200)):
    return Element(ref=4, source="uia", role="Button", name="Save",
                   bounds=bounds, enabled=True, score=1.0, stable_id="save-btn")


def snapshot(frame="frame-a"):
    return ReadBackSnapshot(window_key="win-7", frame_sha256=frame,
                            target_present=True, target_enabled=True,
                            target_value="", captured_at_ms=10)


def planned_for(el):
    return TargetContext(
        window=WINDOW,
        element=ElementKey(role=el.role, name=el.name, stable_id=el.stable_id,
                           bounds=el.bounds, source=el.source),
        frame_sha256="frame-a", observation_seq=1, captured_at_ms=10,
    )


def live_actuator(receipts, executor, el=None, after=None):
    """DRIVE actuator with an identity gate and a working read-back probe."""
    el = el or grounded()
    provider = StaticProvider(FreshEvidence(
        window=WINDOW, elements=(el,), frame_sha256="frame-b",
        observation_seq=2, captured_at_ms=20,
    ))
    probe = FakeProbe(snapshot(), after or snapshot("frame-b"))
    readback = WriteReadBack(probe, clock=FakeProbeClock(), sleeper=FakeSleeper())
    actuator = Actuator(
        receipts, mode=ActuationMode.DRIVE, executor=executor,
        identity_gate=IdentityGate(provider), readback=readback,
    )
    return actuator, el


class AdapterTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"

    def records(self, path=None):
        target = path or (self.state / "receipts.jsonl")
        lines = Path(target).read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def service(self, adapter, **kwargs):
        svc = TaskService(self.state, adapter=adapter, clock=FakeClock(), **kwargs)
        # Deterministic handle release: a store left open past the test made the
        # temp-dir teardown fail on Windows with [WinError 32].
        self.addCleanup(svc.close)
        return svc

    def adapter(self, actuator, **kwargs):
        return ActuatorTaskAdapter(actuator, **kwargs)


class SafetyLadderTests(AdapterTestBase):
    def test_allowed_read_reaches_the_actuator_exactly_once(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        actuator = Actuator(receipts, mode=ActuationMode.DRY_RUN)
        svc = self.service(self.adapter(actuator))
        svc.start_task("read the page", task_id="r1")

        result = svc.submit_action("r1", {"kind": "read", "target": "title"})

        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(len(actuator.history), 1)
        kinds = [event["kind"] for event in svc.events("r1")["events"]]
        self.assertEqual(kinds, ["task.created", "task.started",
                                 "action.started", "action.result"])
        self.assertEqual(svc.status("r1")["adapter"], "dry-run")

    def test_write_without_approval_never_reaches_the_actuator(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, _el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(actuator))
        svc.start_task("save", task_id="w1")

        result = svc.submit_action("w1", {
            "kind": "click", "text": "save file", "target": "element",
        })

        self.assertEqual(result["status"], "needs_approval")
        self.assertEqual(result["code"], "approval_required")
        self.assertEqual(executor.calls, [])
        self.assertEqual(actuator.history, [])
        self.assertEqual(svc.status("w1")["state"], "running")
        kinds = [event["kind"] for event in svc.events("w1")["events"]]
        self.assertEqual(kinds, ["task.created", "task.started",
                                 "approval.required"])
        self.assertEqual(self.records()[-1]["kind"], "task.approval")

    def test_approved_write_executes_once_and_writes_receipts(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(
            actuator, targets=lambda action, context: ActuatorTarget(
                element=el, point=(540, 1200), planned_context=planned_for(el),
            ),
        ))
        svc.start_task("save", task_id="w2")
        payload = {"kind": "click", "text": "save file", "target": "element"}
        issued = svc.issue_approval(payload, task_id="w2")

        result = svc.submit_action("w2", payload, approval_id=issued["approval_id"])

        self.assertEqual(result["status"], "executed", result.get("reason"))
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(executor.calls, ["input tap 540 1200"])
        self.assertEqual(len(actuator.history), 1)
        self.assertTrue(result["readback_ok"])
        self.assertEqual(result["readback_reason"], "ok")

        # One receipt per action from the adapter, plus the task receipt.
        kinds = [record["kind"] for record in self.records()]
        self.assertEqual(kinds.count("task.actuator"), 1)
        self.assertEqual(kinds.count("task.action"), 1)
        adapter_receipt = next(record for record in self.records()
                               if record["kind"] == "task.actuator")
        self.assertEqual(adapter_receipt["payload"]["status"], "executed")
        self.assertEqual(adapter_receipt["payload"]["action_hash"],
                         action_hash(SAVE))
        self.assertTrue(adapter_receipt["payload"]["readback_ok"])
        ok, detail = verify(self.state / "receipts.jsonl")
        self.assertTrue(ok, detail)
        ok, detail = verify(self.root / "actuator.jsonl")
        self.assertTrue(ok, detail)

    def test_gate_blocked_action_never_reaches_the_actuator(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, _el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(actuator))
        svc.start_task("block", task_id="b1")

        result = svc.submit_action("b1", {
            "kind": "script", "text": "sudo rm -rf /",
        })

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["code"], "gate_block")
        self.assertEqual(executor.calls, [])
        self.assertEqual(actuator.history, [])
        self.assertEqual(svc.status("b1")["state"], "failed")
        kinds = [event["kind"] for event in svc.events("b1")["events"]]
        self.assertIn("action.blocked", kinds)
        self.assertNotIn("action.started", kinds)
        self.assertNotIn("action.result", kinds)

    def test_unknown_action_kind_fails_closed(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        actuator = Actuator(receipts, mode=ActuationMode.DRY_RUN)
        svc = self.service(self.adapter(actuator))
        svc.start_task("unknown", task_id="u1")

        result = svc.submit_action("u1", {"kind": "teleport"})

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["code"], "gate_block")
        self.assertEqual(actuator.history, [])
        self.assertEqual(svc.status("u1")["state"], "failed")


class FailClosedTests(AdapterTestBase):
    def test_actuator_error_marks_failed_without_retry(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor(error=RuntimeError("device vanished"))
        actuator, el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(
            actuator, targets=lambda action, context: ActuatorTarget(
                element=el, point=(540, 1200), planned_context=planned_for(el),
            ),
        ))
        svc.start_task("fail", task_id="f1")
        payload = {"kind": "click", "text": "save file", "target": "element"}
        issued = svc.issue_approval(payload, task_id="f1")

        result = svc.submit_action("f1", payload, approval_id=issued["approval_id"])

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "actuator_error")
        self.assertEqual(len(executor.calls), 1)   # exactly one attempt
        self.assertEqual(len(actuator.history), 1)
        self.assertEqual(svc.status("f1")["state"], "failed")
        events = svc.events("f1")["events"]
        terminal = [event for event in events if event["kind"] == "action.result"]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["data"]["outcome"], "failed")
        # The driver's raw exception message never enters events or receipts.
        self.assertNotIn("device vanished", json.dumps(events))
        self.assertNotIn("device vanished",
                         (self.state / "receipts.jsonl").read_text(encoding="utf-8"))

    def test_readback_failure_fails_closed_and_does_not_claim_success(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        # After snapshot identical to before: no observed state change.
        actuator, el = live_actuator(receipts, executor, after=snapshot("frame-a"))
        svc = self.service(self.adapter(
            actuator, targets=lambda action, context: ActuatorTarget(
                element=el, point=(540, 1200), planned_context=planned_for(el),
            ),
        ))
        svc.start_task("readback", task_id="f2")
        payload = {"kind": "click", "text": "save file", "target": "element"}
        issued = svc.issue_approval(payload, task_id="f2")

        result = svc.submit_action("f2", payload, approval_id=issued["approval_id"])

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "readback_failed")
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(svc.status("f2")["state"], "failed")
        terminal = [e for e in svc.events("f2")["events"]
                    if e["kind"] == "action.result"][-1]
        self.assertFalse(terminal["data"]["readback_ok"])
        self.assertEqual(terminal["data"]["readback_reason"], "readback_mismatch")

    def test_live_actuator_without_executor_fails_before_any_probe(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        actuator = Actuator(receipts, mode=ActuationMode.DRIVE)
        svc = self.service(self.adapter(actuator))
        svc.start_task("no executor", task_id="f3")
        payload = {"kind": "click", "text": "save file", "target": "element"}
        issued = svc.issue_approval(payload, task_id="f3")

        result = svc.submit_action("f3", payload, approval_id=issued["approval_id"])

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "executor_unavailable")
        self.assertEqual(actuator.history, [])
        self.assertEqual(svc.status("f3")["state"], "failed")

    def test_target_resolver_error_fails_closed(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, _el = live_actuator(receipts, executor)

        def broken(action, context):
            raise KeyError("no target")

        svc = self.service(self.adapter(actuator, targets=broken))
        svc.start_task("target", task_id="f4")
        payload = {"kind": "click", "text": "save file", "target": "element"}
        issued = svc.issue_approval(payload, task_id="f4")

        result = svc.submit_action("f4", payload, approval_id=issued["approval_id"])

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "target_error")
        self.assertEqual(executor.calls, [])
        self.assertEqual(actuator.history, [])


class ApprovalBindingTests(AdapterTestBase):
    def test_mismatched_approval_is_refused_and_does_not_burn_the_token(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(
            actuator, targets=lambda action, context: ActuatorTarget(
                element=el, point=(540, 1200), planned_context=planned_for(el),
            ),
        ))
        svc.start_task("mismatch", task_id="m1")
        approved_action = {"kind": "click", "text": "save file", "target": "element"}
        other_action = {"kind": "click", "text": "delete file", "target": "element"}
        issued = svc.issue_approval(approved_action, task_id="m1")

        denied = svc.submit_action("m1", other_action,
                                   approval_id=issued["approval_id"])

        self.assertEqual(denied["status"], "approval_denied")
        self.assertIn("action mismatch", denied["reason"])
        self.assertEqual(executor.calls, [])
        # The mismatched attempt did not consume the token.
        ok = svc.submit_action("m1", approved_action,
                               approval_id=issued["approval_id"])
        self.assertEqual(ok["status"], "executed")
        self.assertEqual(len(executor.calls), 1)

    def test_adapter_consumes_its_own_action_bound_approval_id(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, el = live_actuator(receipts, executor)
        authority = ApprovalAuthority(b"host-secret-not-in-tests")
        token = authority.issue(SAVE)
        approvals = {"ap-test": (SAVE, token)}
        adapter = self.adapter(
            actuator,
            receipts=ReceiptLog(self.root / "adapter.jsonl"),
            targets=lambda action, context: ActuatorTarget(
                element=el, point=(540, 1200), planned_context=planned_for(el),
            ),
            approval_authority=authority,
            approvals=approvals.get,
        )
        context = SimpleNamespace(cancelled=False)

        missing = adapter.execute(SAVE, context)
        self.assertEqual(missing["status"], "needs_approval")
        self.assertEqual(executor.calls, [])

        done = adapter.execute(SAVE, context, approval_id="ap-test")
        self.assertEqual(done["status"], "executed")
        self.assertEqual(len(executor.calls), 1)

        replay = adapter.execute(SAVE, context, approval_id="ap-test")
        self.assertEqual(replay["status"], "approval_denied")
        self.assertEqual(len(executor.calls), 1)   # never dispatched twice
        self.assertEqual(len(actuator.history), 1)

    def test_adapter_refuses_unknown_approval_id(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, el = live_actuator(receipts, executor)
        authority = ApprovalAuthority(b"host-secret-not-in-tests")
        adapter = self.adapter(
            actuator,
            approval_authority=authority,
            approvals=lambda approval_id: None,
            targets=lambda action, context: ActuatorTarget(element=el),
        )
        result = adapter.execute(SAVE, SimpleNamespace(cancelled=False),
                                 approval_id="ap-missing")
        self.assertEqual(result["status"], "approval_denied")
        self.assertIn("unknown approval", result["reason"])
        self.assertEqual(executor.calls, [])

    def test_adapter_without_authority_refuses_a_claimed_approval(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, _el = live_actuator(receipts, executor)
        adapter = self.adapter(actuator)
        result = adapter.execute(SAVE, SimpleNamespace(cancelled=False),
                                 approval_id="ap-anything")
        self.assertEqual(result["status"], "approval_denied")
        self.assertEqual(executor.calls, [])


class EventAndReceiptTests(AdapterTestBase):
    def test_approved_write_event_order_and_no_raw_payload(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(
            actuator, targets=lambda action, context: ActuatorTarget(
                element=el, point=(540, 1200), planned_context=planned_for(el),
            ),
        ))
        svc.start_task("order", task_id="o1")
        payload = {"kind": "click", "text": "quarterly-secret-payload",
                   "target": "element"}
        issued = svc.issue_approval(payload, task_id="o1")

        svc.submit_action("o1", payload, approval_id=issued["approval_id"])

        events = svc.events("o1")["events"]
        kinds = [event["kind"] for event in events]
        self.assertEqual(kinds, ["task.created", "task.started",
                                 "approval.issued", "approval.granted",
                                 "action.started", "action.result"])
        seqs = [event["seq"] for event in events]
        self.assertEqual(seqs, list(range(len(seqs))))
        self.assertEqual([event["data"].get("outcome") for event in events
                          if event["kind"] == "action.result"], ["succeeded"])
        blob = json.dumps(events) + (self.state / "receipts.jsonl").read_text(
            encoding="utf-8")
        self.assertNotIn("quarterly-secret-payload", blob)
        self.assertIn(action_hash(Action(kind="click",
                                         text="quarterly-secret-payload",
                                         target="element")), blob)

    def test_approval_required_event_is_recorded_without_dispatch(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, _el = live_actuator(receipts, executor)
        svc = self.service(self.adapter(actuator))
        svc.start_task("ask", task_id="o2")

        svc.submit_action("o2", {"kind": "click", "text": "save file",
                                 "target": "element"})

        required = [event for event in svc.events("o2")["events"]
                    if event["kind"] == "approval.required"]
        self.assertEqual(len(required), 1)
        self.assertEqual(required[0]["data"]["reason_code"], "approval_required")
        self.assertEqual(executor.calls, [])
        self.assertEqual(svc.status("o2")["action_count"], 1)

    def test_cancelled_context_is_honoured_before_dispatch(self):
        receipts = ReceiptLog(self.root / "actuator.jsonl")
        executor = FakeExecutor()
        actuator, _el = live_actuator(receipts, executor)
        adapter = self.adapter(actuator)
        with self.assertRaises(TaskCancelled):
            adapter.execute(Action(kind="read"), SimpleNamespace(cancelled=True))
        self.assertEqual(executor.calls, [])
        self.assertEqual(actuator.history, [])


if __name__ == "__main__":
    unittest.main()
