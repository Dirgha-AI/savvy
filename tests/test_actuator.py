"""Actuator tests: the one-step ladder -- gate, approval, mode, verify,
dispatch, receipt -- plus fail-closed executor handling.

A fake device executor and a temporary hash-chained ReceiptLog stand in for
the real device: no screen, no network, no secrets.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import ActOutcome, Actuator  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class FakeExecutor:
    """Records commands; optionally raises to exercise the fail-closed path."""

    def __init__(self, result="ok", error=None):
        self.calls = []
        self.result = result
        self.error = error

    def run(self, command):
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        return self.result


def element(bounds=(10, 10, 100, 40), enabled=True, ref=3):
    return Element(ref=ref, source="uia", role="Button", name="OK",
                   bounds=bounds, enabled=enabled, score=1.0)


class ActuatorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)

    def records(self):
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def assert_chain_ok(self, count=None):
        ok, message = verify(self.path)
        self.assertTrue(ok, message)
        if count is not None:
            self.assertEqual(len(self.records()), count)

    def test_hard_rule_is_blocked_and_receipted(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="script", text="sudo shutdown now"), None, None)
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("hard rule", outcome.reason)
        self.assertEqual(outcome.command, "")
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")
        self.assert_chain_ok(1)

    def test_needs_approval_then_approved_executes(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE, executor=executor)
        action = Action(kind="click", text="delete file", target="element")
        pending = actuator.act(action, None, None)
        self.assertEqual(pending.status, "needs_approval")
        self.assertEqual(executor.calls, [])
        done = actuator.act(action, None, None, approved=True)
        self.assertEqual(done.status, "executed")
        self.assertEqual(executor.calls, ["click delete file"])
        self.assertEqual([o.status for o in actuator.history],
                         ["needs_approval", "executed"])
        self.assert_chain_ok(2)

    def test_approved_confirm_still_dry_run_without_live_mode(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, executor=executor)
        outcome = actuator.act(Action(kind="click", text="delete file"), None, None,
                               approved=True)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(executor.calls, [])

    def test_mode_forbids_pixel_click_in_guide(self):
        actuator = Actuator(self.receipts, mode=ActuationMode.GUIDE,
                            executor=FakeExecutor())
        outcome = actuator.act(Action(kind="click", text="ok"), element(), (50, 20))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("guide", outcome.reason)
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")

    def test_verifier_rejects_far_point(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="click", text="ok"), element(), (500, 500))
        self.assertEqual(outcome.status, "verify_failed")
        self.assertIsNotNone(outcome.verdict)
        self.assertFalse(outcome.verdict.ok)
        self.assertEqual(outcome.command, "")
        self.assert_chain_ok(1)

    def test_verifier_accepts_point_inside_bounds(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="click", text="ok"), element(), (50, 20))
        self.assertEqual(outcome.status, "dry_run")
        self.assertTrue(outcome.verdict.ok)

    def test_dry_run_never_calls_the_executor(self):
        executor = FakeExecutor(error=AssertionError("must not run"))
        actuator = Actuator(self.receipts, executor=executor)
        outcome = actuator.act(Action(kind="type", text="hello"), None, None)
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(executor.calls, [])
        self.assertIn("input text", outcome.command)
        self.assert_chain_ok(1)

    def test_live_success_records_command_and_receipt_chain(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE, executor=executor)
        outcome = actuator.act(Action(kind="click", text="ok"),
                               element(bounds=(500, 1100, 200, 200)), (540, 1200))
        self.assertIsInstance(outcome, ActOutcome)
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(outcome.command, "input tap 540 1200")
        self.assertEqual(executor.calls, ["input tap 540 1200"])
        self.assertEqual(outcome.receipt_hash, self.records()[-1]["hash"])
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["status"], "executed")
        for phase in ("observe", "inference", "dispatch"):
            self.assertIn(phase, payload)
        self.assert_chain_ok(1)

    def test_executor_exception_is_receipted_and_blocked(self):
        executor = FakeExecutor(error=RuntimeError("boom"))
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE, executor=executor)
        outcome = actuator.act(Action(kind="type", text="hello"), None, None)
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("boom", outcome.reason)
        self.assertEqual(self.records()[-1]["payload"]["status"], "blocked")
        self.assert_chain_ok(1)

    def test_live_without_executor_raises_after_receipting(self):
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE)
        with self.assertRaises(ValueError):
            actuator.act(Action(kind="type", text="hello"), None, None)
        self.assert_chain_ok(1)

    def test_receipts_never_carry_credential_text(self):
        actuator = Actuator(self.receipts)
        outcome = actuator.act(Action(kind="type", text="password is hunter2"),
                               None, None)
        self.assertEqual(outcome.status, "blocked")
        self.assertNotIn("hunter2", self.path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
