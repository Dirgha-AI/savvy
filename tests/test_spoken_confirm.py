"""Spoken confirmation tests: gate-first, confirm/cancel/timeout, receipt binding.

Injected clock, fake executor and temporary hash-chained receipt log only.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import Actuator  # noqa: E402
from savvy.approval import action_hash  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.spoken_confirm import VoiceCommandSession  # noqa: E402


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeExecutor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def run(self, command: str) -> str:
        self.calls.append(command)
        return "ok"


class SpokenConfirmTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)
        self.clock = FakeClock()

    def make_session(self, mode=ActuationMode.DRY_RUN, executor=None, ttl_s=10.0):
        return VoiceCommandSession(
            self.receipts,
            mode=mode,
            executor=executor,
            ttl_s=ttl_s,
            clock=self.clock,
        )

    def records(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def assert_chain_ok(self):
        ok, message = verify(self.path)
        self.assertTrue(ok, message)

    def test_read_command_runs_dry_run_without_confirm(self):
        session = self.make_session()
        result = session.handle("open the settings app")
        self.assertEqual(result.status, "dry_run")
        self.assertFalse(result.confirmed)
        self.assertIsNone(session.pending)
        self.assertEqual(result.outcome.status, "dry_run")
        self.assertEqual(result.outcome.command, "open settings app")
        self.assertEqual(self.records()[-1]["payload"]["decision"], "allowed")
        self.assert_chain_ok()

    def test_write_requires_explicit_spoken_confirm_and_is_dry_run(self):
        executor = FakeExecutor()
        session = self.make_session(mode=ActuationMode.DRIVE, executor=executor)
        pending = session.handle("type hello world")
        self.assertEqual(pending.status, "needs_confirm")
        self.assertEqual(pending.risk, "write")
        self.assertRegex(pending.confirm_code, r"^\d{4}$")
        self.assertIsNotNone(session.pending)
        self.assertEqual(executor.calls, [])
        self.assert_chain_ok()

        # Bare yes is not consent; the pending confirmation stays open.
        bare = session.handle("yes")
        self.assertEqual(bare.status, "clarify")
        self.assertIsNotNone(session.pending)
        self.assertEqual(executor.calls, [])

        confirmed = session.handle(f"confirm {pending.confirm_code}")
        self.assertTrue(confirmed.confirmed)
        self.assertEqual(confirmed.status, "executed")
        self.assertEqual(executor.calls, ["input text 'hello world'"])
        self.assertIsNone(session.pending)
        self.assert_chain_ok()

    def test_dry_run_is_default_and_no_executor_is_needed(self):
        session = VoiceCommandSession(self.receipts, clock=self.clock)
        self.assertEqual(session.mode, ActuationMode.DRY_RUN)
        session.handle("click save")
        result = session.handle("confirm click save")
        self.assertTrue(result.confirmed)
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.outcome.status, "dry_run")
        self.assert_chain_ok()

    def test_destructive_confirm_binds_action_and_target(self):
        session = self.make_session()
        pending = session.handle("delete report.pdf")
        self.assertEqual(pending.status, "needs_confirm")
        self.assertEqual(pending.risk, "destructive")
        action = Action(kind="script", text="delete report.pdf", target="voice")
        self.assertEqual(pending.action_hash, action_hash(action))

        mismatch = session.handle("confirm delete other.txt")
        self.assertEqual(mismatch.status, "rejected")
        self.assertIsNotNone(session.pending)
        self.assertEqual(self.records()[-1]["payload"]["reason"], "target_mismatch")

        confirmed = session.handle("confirm delete report.pdf")
        self.assertTrue(confirmed.confirmed)
        self.assertEqual(confirmed.status, "dry_run")
        self.assertIsNone(session.pending)
        self.assertEqual(confirmed.action_hash, action_hash(action))
        self.assert_chain_ok()

        confirm_rec = self.records()[-1]
        self.assertEqual(confirm_rec["kind"], "spoken_confirm")
        payload = confirm_rec["payload"]
        self.assertTrue(payload["confirmed"])
        self.assertEqual(payload["action_hash"], action_hash(action))
        actuation = self.records()[-2]
        self.assertEqual(actuation["kind"], "actuation")
        self.assertEqual(payload["actuation_receipt_hash"], actuation["hash"])
        self.assertEqual(actuation["payload"]["status"], "dry_run")

    def test_spend_goes_through_gate_and_confirm_token(self):
        session = self.make_session()
        pending = session.handle("pay 20 dollars to alice")
        self.assertEqual(pending.status, "needs_confirm")
        self.assertEqual(pending.risk, "spend")
        self.assertEqual(session.pending.action.kind, "api")
        self.assertIn("pay 20 USD to alice", session.pending.action.text)

        wrong_code = "9999" if pending.confirm_code != "9999" else "0000"
        rejected = session.handle(f"confirm {wrong_code}")
        self.assertEqual(rejected.status, "rejected")
        self.assertIsNotNone(session.pending)

        confirmed = session.handle(f"confirm {pending.confirm_code}")
        self.assertTrue(confirmed.confirmed)
        self.assertEqual(confirmed.status, "dry_run")
        self.assertEqual(confirmed.risk, "spend")
        self.assert_chain_ok()

    def test_cancel_aborts_without_actuation(self):
        session = self.make_session()
        pending = session.handle("delete report.pdf")
        self.assertEqual(pending.status, "needs_confirm")
        cancelled = session.handle("cancel")
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(session.pending)
        self.assertEqual(self.records()[-1]["payload"]["reason"], "cancelled")
        self.assertFalse(any(r["kind"] == "actuation" for r in self.records()))

        after = session.handle("confirm delete report.pdf")
        self.assertEqual(after.status, "rejected")
        self.assertFalse(after.confirmed)
        self.assert_chain_ok()

    def test_negated_utterance_cancels_pending(self):
        session = self.make_session()
        session.handle("delete report.pdf")
        cancelled = session.handle("don't delete that file")
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(session.pending)
        self.assertFalse(any(r["kind"] == "actuation" for r in self.records()))

    def test_timeout_expires_and_never_executes(self):
        session = self.make_session(ttl_s=10.0)
        session.handle("delete report.pdf")
        self.assertIsNotNone(session.pending)
        self.assertIsNone(session.expire())  # not yet expired

        self.clock.advance(10.5)
        expired = session.handle("confirm delete report.pdf")
        self.assertEqual(expired.status, "expired")
        self.assertFalse(expired.confirmed)
        self.assertIsNone(session.pending)
        self.assertEqual(self.records()[-1]["payload"]["reason"], "timeout")
        self.assertFalse(any(r["kind"] == "actuation" for r in self.records()))

        # expire() is idempotent once cleared.
        self.assertIsNone(session.expire())
        self.assert_chain_ok()

    def test_expire_method_reports_timeout(self):
        session = self.make_session(ttl_s=5.0)
        session.handle("type hello")
        self.clock.advance(6.0)
        result = session.expire()
        self.assertIsNotNone(result)
        self.assertEqual(result.status, "expired")
        self.assertIsNone(session.pending)
        self.assert_chain_ok()

    def test_bare_confirm_is_insufficient(self):
        session = self.make_session()
        session.handle("delete report.pdf")
        clarify = session.handle("confirm")
        self.assertEqual(clarify.status, "clarify")
        self.assertIsNotNone(session.pending)
        self.assertFalse(any(r["kind"] == "actuation" for r in self.records()))

    def test_blocked_command_never_creates_pending(self):
        session = self.make_session()
        blocked = session.handle("type my password is hunter2")
        self.assertEqual(blocked.status, "blocked")
        self.assertIsNone(session.pending)
        self.assertIn("credential", blocked.reply)
        self.assertFalse(any(r["kind"] == "actuation" for r in self.records()))
        self.assert_chain_ok()

    def test_new_command_supersedes_pending(self):
        session = self.make_session()
        session.handle("delete report.pdf")
        result = session.handle("open settings")
        self.assertEqual(result.status, "dry_run")
        self.assertIsNone(session.pending)
        reasons = [r["payload"].get("reason") for r in self.records()
                   if r["kind"] == "spoken_confirm"]
        self.assertIn("superseded", reasons)
        self.assert_chain_ok()

    def test_receipts_exclude_raw_utterance_targets_and_codes(self):
        session = self.make_session()
        session.handle("delete report.pdf")
        session.handle("confirm delete report.pdf")
        session.handle("pay 20 dollars to alice")
        session.handle("cancel")
        text = self.path.read_text(encoding="utf-8")
        for secret in ("report.pdf", "alice", "delete report", "20 dollars"):
            self.assertNotIn(secret, text)
        self.assertIn("confirm_code_sha256", text)
        self.assert_chain_ok()

    def test_invalid_ttl_rejected(self):
        with self.assertRaises(ValueError):
            VoiceCommandSession(self.receipts, ttl_s=0, clock=self.clock)

    def test_custom_confirm_risks_can_require_only_destructive(self):
        session = VoiceCommandSession(
            self.receipts,
            clock=self.clock,
            confirm_risks=frozenset(),
            actuator=Actuator(self.receipts, mode=ActuationMode.DRY_RUN),
        )
        # Gate CONFIRM still wins even when the caller narrows confirm_risks.
        pending = session.handle("delete report.pdf")
        self.assertEqual(pending.status, "needs_confirm")
        # A plain write is allowed when confirm_risks is empty.
        result = session.handle("type hello")
        self.assertEqual(result.status, "dry_run")


if __name__ == "__main__":
    unittest.main()
