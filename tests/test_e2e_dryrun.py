"""End-to-end dry-run loop: session, grammar stream, gate, worker, decider,
device routing, receipts and config composed in one pass.

No real device, no network, no model: every side effect is a mock callable.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.config import SavvyConfig, redacted_repr  # noqa: E402
from savvy.decider import ModelCalibration, RulesDecider, judged  # noqa: E402
from savvy.devices import MacroStep, PhoneAction, route_macro  # noqa: E402
from savvy.gate import (  # noqa: E402
    Action, ActuationMode, GateDecision, Risk, classify, mode_allows,
)
from savvy.grammar import LineParser, parse_line  # noqa: E402
from savvy.receipts import ReceiptLog, compile_workflow, verify  # noqa: E402
from savvy.session import Admission, SessionMachine, SessionState, Worker  # noqa: E402


class E2EDryRunTests(unittest.TestCase):
    """One composed loop through every core module; nothing real is touched."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_full_dry_run_loop(self):
        # 1. Start a session: IDLE -> notice -> consent -> LISTENING, then admit it.
        machine = SessionMachine()
        self.assertEqual(machine.state, SessionState.IDLE)
        for event in ("session.start", "notice.ack", "consent.granted"):
            machine.transition(event)
        self.assertEqual(machine.state, SessionState.LISTENING)
        admission = Admission(1)
        self.assertTrue(admission.acquire())
        self.assertFalse(admission.acquire())  # bounded: one active session
        self.addCleanup(admission.release)

        # 2. Stream a planner script through LineParser with an element table.
        parser = LineParser(element_ids={1, 2})
        script = (
            "I will click the button, then press element #2.\n"
            "click 100 200\n"
            "press #2\n"
            "press #9\n"
            'type "hello"\n'
            "All done.\n"
        )
        parsed = []
        for start in range(0, len(script), 23):  # arbitrary chunking: lines span buffers
            parsed.extend(parser.feed(script[start:start + 23]))
        parsed.extend(parser.flush())
        self.assertEqual([c.verb for c in parsed], ["click", "press", "type"])
        self.assertEqual(parsed[0].coords, (100, 200))
        self.assertEqual(parsed[1].element_id, 2)
        self.assertIn("press #9", parser.prose)  # element never shown: refused

        # 3. Classify every parsed command; the gate is total.
        actions = [c.to_action() for c in parsed]
        for action in actions:
            risk, decision, reason = classify(action)
            self.assertIsInstance(risk, Risk)
            self.assertIsInstance(decision, GateDecision)
            self.assertTrue(reason)
        click_action, press_action, _type_action = actions
        # BACKGROUND mode: pixel click refused, element-table press allowed.
        self.assertFalse(mode_allows(ActuationMode.BACKGROUND, click_action))
        self.assertTrue(mode_allows(ActuationMode.BACKGROUND, press_action))
        # A dangerous shell line never parses as a command, and the gate blocks it.
        self.assertIsNone(parse_line("sudo rm -rf /", {1, 2}))
        self.assertEqual(parser.feed("sudo rm -rf /\n"), [])
        self.assertIn("sudo rm -rf /", parser.prose)
        self.assertEqual(classify(Action(kind="script", text="sudo rm -rf /"))[1], GateDecision.BLOCK)

        # 4. Drive PLANNING/ACTING with a dry-run Worker; receipt the intents.
        machine.transition("speech.heard")
        self.assertEqual(machine.state, SessionState.PLANNING)
        machine.transition("plan.ready")
        self.assertEqual(machine.state, SessionState.ACTING)

        log = ReceiptLog(self.tmp / "receipts.jsonl")
        side_effects = []
        dry = Worker("dry-run")
        for action in actions:
            result = dry.execute(
                action.kind, machine.state, "action", lambda: side_effects.append(action)
            )
            self.assertIsNone(result)
            log.append("intent", {"verb": action.kind, "text": action.text, "target": action.target})
        self.assertEqual(side_effects, [])  # the side-effect callable was never called

        # A live worker behind a literal-True gate executes exactly one mock action.
        live_calls = []
        live = Worker("live", gate=lambda action, state, event: True)
        out = live.execute("click", machine.state, "action", lambda: live_calls.append("click") or 42)
        self.assertEqual(out, 42)
        self.assertEqual(live_calls, ["click"])

        # 5. Supersede mid-task: back to LISTENING, counted once.
        self.assertEqual(machine.superseded_count, 0)
        self.assertTrue(machine.supersede())
        self.assertEqual(machine.state, SessionState.LISTENING)
        self.assertEqual(machine.superseded_count, 1)
        self.assertFalse(machine.supersede())  # no-op outside planning/acting
        self.assertEqual(machine.superseded_count, 1)

        # Re-run the task and finish it through VERIFYING.
        for event in ("speech.heard", "plan.ready", "action.done", "verify.passed"):
            machine.transition(event)
        self.assertEqual(machine.state, SessionState.DONE)

        # 6. Decider: calibration abstains in the band; wake word is detected.
        abstain = judged(0.5, ModelCalibration(accept=0.9, reject=0.1))
        self.assertFalse(abstain.value)
        self.assertIn("abstain", abstain.reason)
        decider = RulesDecider()
        self.assertTrue(decider.speech_for_me("hey savvy, open mail").value)
        self.assertFalse(decider.speech_for_me("just thinking out loud").value)

        # 7. Phone routing and rendering.
        library = {"order-food": ["hungry", "food"]}
        self.assertEqual(route_macro("I am hungry", library), "order-food")
        self.assertIsNone(route_macro("check email", library))
        MacroStep(action="tap", package="com.example.app", x=1, y=2).validate()
        with self.assertRaises(ValueError):
            MacroStep(action="explode").validate()
        self.assertEqual(PhoneAction("tap", rx=500, ry=250).to_adb(1080, 2400), "input tap 540 600")

        # 8. Receipts: chain verifies; replay keeps only executed+verified steps;
        #    a forbidden payload key is rejected at the boundary.
        ok, message = verify(log.path)
        self.assertTrue(ok, message)
        self.assertTrue(message.startswith("chain ok ("))
        events = [
            {"kind": "click", "text": "", "target": "100,200", "executed": True, "verified": True},
            {"kind": "type", "text": "hello", "executed": True, "verified": False},
            {"kind": "press", "text": "#2", "target": "element", "executed": False, "verified": True},
        ]
        workflow = compile_workflow(events)
        self.assertEqual(len(workflow["steps"]), 1)
        self.assertEqual(workflow["steps"][0]["kind"], "click")
        self.assertEqual(workflow["dropped_unverified"], 2)
        with self.assertRaises(ValueError):
            log.append("bad", {"api_key": "sk-should-never-be-written"})

        # 9. Config redaction never shows the secret.
        secret = "sk-super-secret-value"
        rendered = redacted_repr(SavvyConfig(api_key=secret))
        self.assertNotIn(secret, rendered)
        self.assertIn("***", rendered)
        self.assertNotIn(secret, repr(SavvyConfig(api_key=secret)))

        # 10. The whole loop stayed stdlib-only: no heavy backends were imported.
        heavy = {"torch", "faster_whisper", "playwright"}
        imported = sorted(m for m in sys.modules if m.split(".")[0] in heavy)
        self.assertEqual(imported, [])


if __name__ == "__main__":
    unittest.main()
