"""Safe-mode confirmation tests: destructive actions need a host-issued,
single-use, exact-action approval token; injected input and timeouts deny."""
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.approval import ApprovalAuthority, ApprovalPrompt  # noqa: E402
from savvy.gate import Action  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.safe_mode import SafeModeGate, SafeModeSession  # noqa: E402

SECRET = b"host-only-secret-bytes"


class FakeClock:
    def __init__(self):
        self.now = 500.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def destructive():
    return Action("click", text="delete all files", target="desktop")


def benign():
    return Action("click", text="focus address bar", target="desktop")


class SafeModeGateTests(unittest.TestCase):
    def test_benign_action_allowed_and_hard_block_blocked(self):
        gate = SafeModeGate()
        self.assertTrue(gate.check(benign()).allowed)
        blocked = gate.check(Action("script", text="sudo rm -rf /"))
        self.assertEqual(blocked.decision, "blocked")
        self.assertEqual(blocked.reason_code, "gate_block")

    def test_destructive_needs_approval_and_host_token(self):
        clock = FakeClock()
        authority = ApprovalAuthority(SECRET, ttl_s=60, now=clock)
        gate = SafeModeGate(authority)
        action = destructive()
        self.assertEqual(gate.check(action).decision, "needs_approval")
        self.assertEqual(gate.check(action, approved=True).reason_code,
                         "approval_token_required")
        no_auth = SafeModeGate().check(action, approved=True)
        self.assertEqual(no_auth.reason_code, "no_authority")
        token = authority.issue(action)
        decision = gate.check(action, approved=True, approval=token)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason_code, "approved")
        # single-use: the same token cannot approve a second run
        reused = gate.check(action, approved=True, approval=token)
        self.assertEqual(reused.decision, "blocked")
        self.assertEqual(reused.reason_code, "approval_rejected")
        self.assertEqual(authority.last_error, "already used")

    def test_token_bound_to_exact_action_and_expiry(self):
        clock = FakeClock()
        authority = ApprovalAuthority(SECRET, ttl_s=60, now=clock)
        gate = SafeModeGate(authority)
        action = destructive()
        token = authority.issue(action)
        changed = Action("click", text="delete all files", target="browser")
        mismatch = gate.check(changed, approved=True, approval=token)
        self.assertEqual(mismatch.decision, "blocked")
        self.assertEqual(mismatch.reason_code, "approval_rejected")
        self.assertEqual(authority.last_error, "action mismatch")
        clock.advance(120)
        expired = gate.check(action, approved=True, approval=token)
        self.assertEqual(expired.decision, "blocked")
        self.assertEqual(authority.last_error, "expired")


class SafeModeSessionTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.authority = ApprovalAuthority(SECRET, ttl_s=60, now=self.clock)
        self.prompt = ApprovalPrompt(now=self.clock)
        self.tmp = tempfile.TemporaryDirectory()
        self.receipt_path = Path(self.tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.receipt_path)
        self.session = SafeModeSession(self.authority, self.prompt,
                                       receipts=self.receipts)

    def tearDown(self):
        self.tmp.cleanup()

    def test_approve_then_run_once(self):
        action = destructive()
        requested = self.session.request(action)
        self.assertEqual(requested.decision, "needs_approval")
        self.assertEqual(self.session.pending, action)
        # input inside the grace window is ignored, prompt stays open
        early = self.session.submit("approve")
        self.assertEqual(early.reason_code, "ignored")
        self.assertIsNotNone(self.session.pending)
        self.clock.advance(1.0)
        approved = self.session.submit("approve")
        self.assertTrue(approved.allowed)
        self.assertIsNotNone(approved.approval)
        self.assertIsNone(self.session.pending)
        ran = []

        def dispatch():
            ran.append("done")

        result = self.session.run(action, approved.approval, dispatch)
        self.assertTrue(result.allowed)
        self.assertEqual(result.reason_code, "dispatched")
        self.assertEqual(ran, ["done"])
        again = self.session.run(action, approved.approval, dispatch)
        self.assertEqual(again.decision, "blocked")
        self.assertEqual(again.reason_code, "approval_rejected")
        self.assertEqual(ran, ["done"])
        ok, detail = verify(self.receipt_path)
        self.assertTrue(ok, detail)
        text = self.receipt_path.read_text()
        self.assertNotIn("delete all files", text)
        self.assertNotIn(SECRET.decode(), text)

    def test_injected_timeout_default_and_deny_all_deny(self):
        for choice, source, expected in (
                ("approve", "injected", "prompt_injected"),
                ("timeout", "human", "prompt_timeout"),
                ("default", "human", "prompt_default"),
                ("deny", "human", "prompt_human")):
            action = destructive()
            self.session.request(action)
            self.clock.advance(1.0)
            decision = self.session.submit(choice, source)
            self.assertEqual(decision.decision, "denied", (choice, source))
            self.assertEqual(decision.reason_code, expected)
            self.assertIsNone(self.session.pending)
        # deny wins over a racing approve in the same prompt window
        self.session.request(destructive())
        self.clock.advance(1.0)
        self.session.submit("deny")
        self.assertEqual(self.session.submit("approve").reason_code, "no_pending")

    def test_benign_request_and_submit_without_pending(self):
        allowed = self.session.request(benign())
        self.assertTrue(allowed.allowed)
        no_pending = self.session.submit("approve")
        self.assertEqual(no_pending.decision, "blocked")
        self.assertEqual(no_pending.reason_code, "no_pending")

    def test_no_prompt_wired_and_dispatch_error_fail_closed(self):
        session = SafeModeSession(self.authority, None)
        session.request(destructive())
        denied = session.submit("approve")
        self.assertEqual(denied.decision, "denied")
        self.assertEqual(denied.reason_code, "no_prompt")

        def boom():
            raise RuntimeError("device error")

        action = destructive()
        session.request(action)
        token = self.authority.issue(action)
        result = session.run(action, token, boom)
        self.assertEqual(result.decision, "blocked")
        self.assertEqual(result.reason_code, "dispatch_error")


if __name__ == "__main__":
    unittest.main()
