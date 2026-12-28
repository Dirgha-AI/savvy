"""Savvy skeleton tests: fail-closed session, gate, decider, receipts, replay."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import (  # noqa: E402
    Action, Admission, GateDecision, IllegalTransition, PolicyDenied,
    ReceiptLog, RulesDecider, SavvyConfig, SessionMachine, SessionState,
    Worker, classify, compile_workflow, redacted_repr, verify,
)
from savvy.voice import PHONON_31M_EN, PHONON_40M_NC  # noqa: E402


class GateTests(unittest.TestCase):
    def test_hard_block_sudo(self):
        _, decision, _ = classify(Action(kind="script", text="sudo rm -rf /"))
        self.assertEqual(decision, GateDecision.BLOCK)

    def test_sudo_confirm(self):
        _, decision, _ = classify(Action(kind="script", text="sudo apt install x"))
        self.assertEqual(decision, GateDecision.CONFIRM)
        _, decision, _ = classify(Action(kind="script", text="sudo su - Charles"))
        self.assertEqual(decision, GateDecision.CONFIRM)

    def test_confirm_delete(self):
        risk, decision, _ = classify(Action(kind="key", text="delete file permanently"))
        self.assertEqual(decision, GateDecision.CONFIRM)

    def test_write_allow(self):
        _, decision, _ = classify(Action(kind="type", text="hello world"))
        self.assertEqual(decision, GateDecision.ALLOW)


class DeciderTests(unittest.TestCase):
    def test_wake_word(self):
        d = RulesDecider()
        self.assertTrue(d.speech_for_me("hey savvy open mail").value)
        self.assertFalse(d.speech_for_me("just thinking out loud").value)

    def test_risky_delegate(self):
        d = RulesDecider()
        self.assertTrue(d.is_risky(Action(kind="script", text="sudo rm -rf /")).value)
        self.assertFalse(d.is_risky(Action(kind="click", text="")).value)


class SessionTests(unittest.TestCase):
    def test_happy_path(self):
        m = SessionMachine()
        for ev in ("session.start", "notice.ack", "consent.granted", "speech.heard",
                   "plan.ready", "action.done", "verify.passed"):
            m.transition(ev)
        self.assertEqual(m.state, SessionState.DONE)
        self.assertTrue(m.terminal)

    def test_illegal_transition(self):
        m = SessionMachine()
        with self.assertRaises(IllegalTransition):
            m.transition("verify.passed")

    def test_worker_dry_run_never_calls(self):
        called = []
        out = Worker("dry-run").execute("a", SessionState.ACTING, "e", lambda: called.append(1))
        self.assertIsNone(out)
        self.assertEqual(called, [])

    def test_worker_live_fail_closed(self):
        with self.assertRaises(PolicyDenied):
            Worker("live").execute("a", SessionState.ACTING, "e", lambda: 1)
        with self.assertRaises(PolicyDenied):
            Worker("live", gate=lambda *a: 1).execute("a", SessionState.ACTING, "e", lambda: 1)  # not literal True
        self.assertEqual(Worker("live", gate=lambda *a: True).execute("a", SessionState.ACTING, "e", lambda: 42), 42)

    def test_admission_bound(self):
        adm = Admission(1)
        self.assertTrue(adm.acquire())
        self.assertFalse(adm.acquire())
        adm.release()
        self.assertTrue(adm.acquire())


class ConfigTests(unittest.TestCase):
    def test_redaction(self):
        cfg = SavvyConfig(api_key="supersecretvalue")
        self.assertNotIn("supersecretvalue", redacted_repr(cfg))
        self.assertNotIn("supersecretvalue", repr(cfg))

    def test_phonon_license_defaults(self):
        self.assertEqual(PHONON_31M_EN.license, "Apache-2.0")
        self.assertIn("NC", PHONON_40M_NC.license)


class ReceiptTests(unittest.TestCase):
    def test_chain_and_reject_media(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "r.jsonl"
            log = ReceiptLog(path)
            log.append("session.start", {"mode": "dry-run"})
            log.append("action", {"kind": "click", "verified": True})
            ok, msg = verify(path)
            self.assertTrue(ok, msg)
            with self.assertRaises(ValueError):
                log.append("bad", {"screenshot": "base64..."})
            wf = compile_workflow([
                {"kind": "click", "text": "", "target": "Save", "executed": True, "verified": True},
                {"kind": "type", "text": "x", "executed": True, "verified": False},
            ])
            self.assertEqual(len(wf["steps"]), 1)
            self.assertEqual(wf["dropped_unverified"], 1)


if __name__ == "__main__":
    unittest.main()
