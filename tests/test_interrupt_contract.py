"""Interrupt, stop and timed-approval contract tests.

Four contracts, each with a clock-injected (deterministic) path:

- a user-input interrupt (mouse move) stops the loop before the next actuation;
- double-Esc, stop button and hotkey each stop the session with a
  ``user_interrupt`` receipt;
- an approval that is not confirmed inside its TTL expires, never executes and
  a late confirmation cannot execute it (action-hash bound);
- an interrupt during an approval wait exits without consuming the approval.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import ActOutcome  # noqa: E402
from savvy.approval import ApprovalAuthority, action_hash  # noqa: E402
from savvy.clock import FakeClock  # noqa: E402
from savvy.gate import Action  # noqa: E402
from savvy.interrupt import (  # noqa: E402
    DOUBLE_ESCAPE_WINDOW_S, INTERRUPT_RECEIPT_KIND, INTERRUPT_SOURCES,
    REASON_USER_INTERRUPT, DoubleEscapeDetector, InterruptHandler,
    InterruptSignal,
)
from savvy.native_loop import (  # noqa: E402
    NativeLoop, RunStatus, ScriptedTransport, StaticObserver, sdk_status,
)
from savvy.overlay import OverlayHud  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.session import SessionMachine, SessionState  # noqa: E402

SECRET = b"interrupt-contract-secret"
CONFIRM_REPLY = "Action: type(content='delete file')"


class RecordingActuator:
    """Records every dispatch; optional hook fires while the act is in flight."""

    def __init__(self, on_act=None):
        self.calls = []
        self.on_act = on_act

    def act(self, action, element, point, width=1080, height=2400, approved=False, **kwargs):
        self.calls.append({"kind": action.kind, "text": action.text, "element": element})
        if self.on_act is not None:
            self.on_act()
        return ActOutcome(status="executed", action=action, command=f"{action.kind}",
                          receipt_hash="e" * 64, reason="dispatched")


class SignalTests(unittest.TestCase):
    def test_first_source_wins_and_repeats_are_ignored(self):
        signal = InterruptSignal()
        self.assertFalse(signal.triggered)
        self.assertTrue(signal.trigger("mouse_move"))
        self.assertTrue(signal.event.is_set())
        self.assertFalse(signal.trigger("stop_button"))
        self.assertEqual(signal.source, "mouse_move")
        signal.clear()
        self.assertFalse(signal.triggered)
        self.assertTrue(signal.trigger("hotkey"))
        self.assertEqual(signal.source, "hotkey")

    def test_unknown_source_is_refused(self):
        with self.assertRaises(ValueError):
            InterruptSignal().trigger("telepathy")

    def test_double_escape_needs_two_presses_inside_the_window(self):
        clock = FakeClock(0, step=0)
        detector = DoubleEscapeDetector(now=lambda: clock.now_ms() / 1000.0)
        self.assertFalse(detector.press_escape())
        clock.advance(200)
        self.assertTrue(detector.press_escape())
        # A third press right after asks for another pair.
        self.assertTrue(detector.press_escape())
        clock.advance(int(DOUBLE_ESCAPE_WINDOW_S * 1000) + 1)
        self.assertFalse(detector.press_escape())
        clock.advance(int(DOUBLE_ESCAPE_WINDOW_S * 1000) + 1)
        self.assertFalse(detector.press_escape())


class StopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)
        self.clock = FakeClock(0, step=0)

    def records(self):
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def listening(self):
        machine = SessionMachine()
        for event in ("session.start", "notice.ack", "consent.granted", "speech.heard"):
            machine.transition(event)
        return machine

    def test_every_source_stops_the_session_and_receipts_user_interrupt(self):
        for source in INTERRUPT_SOURCES:
            with self.subTest(source=source):
                self.receipts = ReceiptLog(self.path)
                machine = self.listening()
                machine.transition("plan.ready")
                handler = InterruptHandler(machine, receipts=self.receipts,
                                           now=lambda: self.clock.now_ms() / 1000.0)
                outcome = handler.trigger(source)
                self.assertTrue(outcome.stopped)
                self.assertEqual(machine.state, SessionState.STOPPED)
                self.assertEqual(outcome.reason, REASON_USER_INTERRUPT)
                record = self.records()[-1]
                self.assertEqual(record["kind"], INTERRUPT_RECEIPT_KIND)
                self.assertEqual(record["payload"]["reason"], "user_interrupt")
                self.assertEqual(record["payload"]["source"], source)
                self.assertEqual(record["payload"]["state"], "stopped")
                self.assertEqual(outcome.receipt_hash, record["hash"])
                self.assertTrue(verify(self.path)[0])

    def test_repeat_interrupt_is_ignored_and_receipted_once(self):
        machine = self.listening()
        handler = InterruptHandler(machine, receipts=self.receipts,
                                   now=lambda: 0.0)
        handler.trigger("stop_button")
        before = len(self.records())
        second = handler.trigger("hotkey")
        self.assertFalse(second.stopped)
        self.assertEqual(second.reason, "already interrupted")
        self.assertEqual(len(self.records()), before)
        self.assertEqual(handler.signal.source, "stop_button")

    def test_interrupt_stops_from_every_working_state(self):
        reachable = {
            SessionState.NOTICE_PENDING: ("session.start",),
            SessionState.CONSENT_PENDING: ("session.start", "notice.ack"),
            SessionState.LISTENING: ("session.start", "notice.ack", "consent.granted"),
            SessionState.PLANNING: ("session.start", "notice.ack", "consent.granted",
                                    "speech.heard"),
            SessionState.ACTING: ("session.start", "notice.ack", "consent.granted",
                                  "speech.heard", "plan.ready"),
            SessionState.APPROVAL_PENDING: ("session.start", "notice.ack",
                                            "consent.granted", "speech.heard",
                                            "approval.required"),
            SessionState.VERIFYING: ("session.start", "notice.ack", "consent.granted",
                                     "speech.heard", "plan.ready", "action.done"),
        }
        for state, events in reachable.items():
            with self.subTest(state=state.value):
                machine = SessionMachine()
                for event in events:
                    machine.transition(event)
                self.assertEqual(machine.state, state)
                handler = InterruptHandler(machine, receipts=self.receipts, now=lambda: 1.0)
                self.assertTrue(handler.trigger("double_esc").stopped)
                self.assertEqual(machine.state, SessionState.STOPPED)

    def test_terminal_session_stays_stopped_without_a_second_receipt(self):
        machine = self.listening()
        self.assertTrue(machine.stop())
        self.assertFalse(machine.stop())
        self.assertEqual(machine.state, SessionState.STOPPED)
        for event in ("verify.passed", "verify.failed", "plan.ready"):
            with self.assertRaises(Exception):
                machine.transition(event)


class TimedApprovalTests(unittest.TestCase):
    """A confirmation window that runs out is a deny; late input cannot act."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)
        self.clock = FakeClock(0, step=0)
        self.now = lambda: self.clock.now_ms() / 1000.0

    def records(self):
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_expired_token_never_executes_and_late_confirmation_is_refused(self):
        authority = ApprovalAuthority(SECRET, ttl_s=5, now=self.now)
        action = Action(kind="type", text="delete file")
        token = authority.issue(action)
        executed = []

        def execute(token):
            if authority.consume(action, token):
                executed.append(action.text)

        self.clock.advance(5001)  # past the 5 s TTL
        self.assertFalse(authority.verify(action, token))
        self.assertEqual(authority.last_error, "expired")
        execute(token)
        self.assertEqual(authority.last_error, "expired")
        self.assertEqual(executed, [])

    def test_token_is_bound_to_the_confirmed_action_hash(self):
        authority = ApprovalAuthority(SECRET, ttl_s=5, now=self.now)
        confirmed = Action(kind="type", text="send report")
        token = authority.issue(confirmed)
        other = Action(kind="type", text="send report! all recipients")
        self.assertEqual(token.action_hash, action_hash(confirmed))
        self.assertFalse(authority.consume(other, token))
        self.assertEqual(authority.last_error, "action mismatch")
        self.assertTrue(authority.consume(confirmed, token))

    def test_overlay_window_expires_with_no_dispatch_and_late_answer_is_dropped(self):
        hud = OverlayHud(receipts=self.receipts, now=self.now, sleep=lambda s: None)
        pending = hud.request_approval(1, "Delete the file?", approval_id="ap-ttl",
                                       action_hash=action_hash(
                                           Action(kind="type", text="delete file")),
                                       timeout_s=5)
        self.clock.advance(6000)
        resolved = hud.wait_for_decision(pending.approval_id, timeout_s=5, poll_s=0.001)
        self.assertIsNotNone(resolved)
        self.assertFalse(resolved.granted)
        self.assertEqual((resolved.source, resolved.reason), ("timeout", "approval window expired"))
        # The window is closed: a late approve cannot resolve it again.
        self.assertIsNone(hud.decide(pending.approval_id, "approve"))
        self.assertEqual(hud.pending_approvals(), ())
        approvals = [r for r in self.records() if r["kind"] == "overlay.approval"]
        self.assertEqual(len(approvals), 1)
        self.assertFalse(approvals[0]["payload"]["granted"])

    def test_loop_does_not_dispatch_after_the_confirm_window_expires(self):
        def sleep(seconds):
            self.clock.advance(1000)

        hud = OverlayHud(receipts=self.receipts, now=self.now, sleep=sleep)
        actuator = RecordingActuator()
        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport([CONFIRM_REPLY, "Action: finished()"]),
            model="ui-tars-1.5-7b", observer=StaticObserver(), overlay=hud,
            mode="live", actuator=actuator, confirm_timeout_s=5.0,
            confirm_poll_s=0.001)
        result = loop.run("delete the file")
        self.assertEqual(result.status, "needs_approval")
        self.assertIn("expired", result.steps[0].reason)
        self.assertEqual(actuator.calls, [])
        self.assertTrue(result.receipts_verified)


class InterruptDuringWaitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)
        self.clock = FakeClock(0, step=0)

    def records(self):
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_interrupt_during_an_approval_wait_exits_without_consuming_it(self):
        signal = InterruptSignal()
        machine = SessionMachine()
        for event in ("session.start", "notice.ack", "consent.granted", "speech.heard"):
            machine.transition(event)
        handler = InterruptHandler(machine, signal, receipts=self.receipts, now=lambda: 0.0)

        def sleep(seconds):
            # The user moves the mouse / hits stop while the prompt is showing.
            handler.trigger("mouse_move")

        hud = OverlayHud(receipts=self.receipts, now=lambda: self.clock.now_ms() / 1000.0,
                         sleep=sleep)
        actuator = RecordingActuator()
        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport([CONFIRM_REPLY, "Action: finished()"]),
            model="ui-tars-1.5-7b", observer=StaticObserver(), overlay=hud,
            mode="live", actuator=actuator, cancel_event=signal.event,
            confirm_timeout_s=5.0, confirm_poll_s=0.001)
        result = loop.run("delete the file")

        self.assertEqual(result.status, "cancelled")
        self.assertEqual(sdk_status(result.status), RunStatus.CANCELLED)
        self.assertEqual(result.reason, "interrupted during approval wait")
        self.assertEqual(actuator.calls, [])
        # The approval was never answered: still pending, no overlay.approval decision.
        pending = hud.pending_approvals()
        self.assertEqual(len(pending), 1)
        self.assertEqual(hud.store.decisions(), ())
        self.assertEqual([r["kind"] for r in self.records()
                          if r["kind"] == "overlay.approval"], [])
        interrupt = [r for r in self.records() if r["kind"] == INTERRUPT_RECEIPT_KIND]
        self.assertEqual(len(interrupt), 1)
        self.assertEqual(interrupt[0]["payload"]["source"], "mouse_move")
        self.assertEqual(machine.state, SessionState.STOPPED)
        self.assertTrue(result.receipts_verified)

    def test_interrupt_during_an_in_flight_worker_stops_before_the_next_actuation(self):
        signal = InterruptSignal()
        machine = SessionMachine()
        for event in ("session.start", "notice.ack", "consent.granted", "speech.heard",
                      "plan.ready"):
            machine.transition(event)
        handler = InterruptHandler(machine, signal, receipts=self.receipts, now=lambda: 0.0)
        actuator = RecordingActuator(on_act=lambda: handler.trigger("mouse_move"))
        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport([
                "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')",
                "Action: click(start_box='<|box_start|>(600,500)<|box_end|>')",
                "Action: finished()",
            ]),
            model="ui-tars-1.5-7b", observer=StaticObserver(), mode="live",
            actuator=actuator, cancel_event=signal.event)
        result = loop.run("click twice")

        self.assertEqual(len(actuator.calls), 1)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.reason, "aborted")
        self.assertEqual([step.status for step in result.steps], ["executed"])
        self.assertEqual(machine.state, SessionState.STOPPED)
        kinds = [r["kind"] for r in self.records()]
        self.assertIn(INTERRUPT_RECEIPT_KIND, kinds)
        self.assertNotIn("finished", [c["kind"] for c in actuator.calls])
        self.assertTrue(result.receipts_verified)


if __name__ == "__main__":
    unittest.main()
