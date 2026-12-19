"""ApprovalAuthority tests: out-of-band tokens the model cannot mint."""
import inspect
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import approval as approval_module  # noqa: E402
from savvy.approval import (  # noqa: E402
    Approval,
    ApprovalAuthority,
    ApprovalPrompt,
    action_hash,
    model_cannot_approve,
)
from savvy.gate import Action  # noqa: E402

SECRET = bytes.fromhex("deadbeef" * 8)
OTHER_SECRET = bytes.fromhex("cafebabe" * 8)

CLICK = Action(kind="click", text="", target="save-button")
TYPED = Action(kind="type", text="hello", target="entry")


class Clock:
    """Deterministic now() for tests."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class ActionHashTests(unittest.TestCase):
    def test_deterministic_across_equal_actions(self):
        self.assertEqual(
            action_hash(CLICK), action_hash(Action(kind="click", text="", target="save-button"))
        )
        self.assertEqual(len(action_hash(CLICK)), 64)

    def test_differs_per_field(self):
        base = action_hash(Action(kind="click", text="a", target="b"))
        self.assertNotEqual(base, action_hash(Action(kind="type", text="a", target="b")))
        self.assertNotEqual(base, action_hash(Action(kind="click", text="c", target="b")))
        self.assertNotEqual(base, action_hash(Action(kind="click", text="a", target="c")))

    def test_is_stable_pinned_value(self):
        # Pinned so a refactor cannot silently change what a token binds to.
        self.assertEqual(
            action_hash(Action(kind="click", text="", target="save-button")),
            "5665165a3b6e74f7c9887ba0e341f56dde6544797a4ca1ce8532e45b86df055d",
        )


class IssueVerifyTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.auth = ApprovalAuthority(SECRET, ttl_s=60, now=self.clock)

    def test_happy_path(self):
        approval = self.auth.issue(CLICK)
        self.assertIsInstance(approval, Approval)
        self.assertEqual(approval.action_hash, action_hash(CLICK))
        self.assertEqual(approval.expires_at, 1060.0)
        self.assertEqual(len(approval.nonce), 32)  # 16 bytes of hex
        int(approval.nonce, 16)  # nonce is valid hex
        self.assertTrue(self.auth.verify(CLICK, approval))
        self.assertIsNone(self.auth.last_error)

    def test_nonce_is_fresh_per_issue(self):
        self.assertNotEqual(self.auth.issue(CLICK).nonce, self.auth.issue(CLICK).nonce)

    def test_wrong_action(self):
        approval = self.auth.issue(CLICK)
        self.assertFalse(self.auth.verify(TYPED, approval))
        self.assertEqual(self.auth.last_error, "action mismatch")

    def test_expired(self):
        approval = self.auth.issue(CLICK)
        self.clock.t = approval.expires_at  # boundary is still valid
        self.assertTrue(self.auth.verify(CLICK, approval))
        self.clock.t = approval.expires_at + 0.001
        self.assertFalse(self.auth.verify(CLICK, approval))
        self.assertEqual(self.auth.last_error, "expired")

    def test_tampered_signature(self):
        approval = self.auth.issue(CLICK)
        bad = replace(approval, signature=approval.signature[::-1])
        self.assertFalse(self.auth.verify(CLICK, bad))
        self.assertEqual(self.auth.last_error, "bad signature")

    def test_tampered_nonce(self):
        approval = self.auth.issue(CLICK)
        bad = replace(approval, nonce="0" * 32)
        self.assertFalse(self.auth.verify(CLICK, bad))
        self.assertEqual(self.auth.last_error, "bad signature")

    def test_extended_expiry_breaks_signature(self):
        approval = self.auth.issue(CLICK)
        bad = replace(approval, expires_at=approval.expires_at + 1000)
        self.assertFalse(self.auth.verify(CLICK, bad))
        self.assertEqual(self.auth.last_error, "bad signature")

    def test_wrong_secret(self):
        approval = self.auth.issue(CLICK)
        other = ApprovalAuthority(OTHER_SECRET, now=self.clock)
        self.assertFalse(other.verify(CLICK, approval))
        self.assertEqual(other.last_error, "bad signature")

    def test_malformed_approval_fails_closed(self):
        approval = self.auth.issue(CLICK)
        self.assertFalse(self.auth.verify(CLICK, replace(approval, signature=123)))  # type: ignore[arg-type]
        self.assertEqual(self.auth.last_error, "malformed approval")

    def test_error_clears_on_next_success(self):
        approval = self.auth.issue(CLICK)
        self.assertFalse(self.auth.verify(TYPED, approval))
        self.assertTrue(self.auth.verify(CLICK, approval))
        self.assertIsNone(self.auth.last_error)

    def test_verify_uses_compare_digest(self):
        source = inspect.getsource(approval_module.ApprovalAuthority.verify)
        self.assertIn("compare_digest", source)


class ConsumeTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.auth = ApprovalAuthority(SECRET, ttl_s=60, now=self.clock)

    def test_consume_once(self):
        approval = self.auth.issue(CLICK)
        self.assertTrue(self.auth.consume(CLICK, approval))
        self.assertFalse(self.auth.consume(CLICK, approval))
        self.assertEqual(self.auth.last_error, "already used")

    def test_reused_token_rejected_by_verify_too(self):
        approval = self.auth.issue(CLICK)
        self.assertTrue(self.auth.consume(CLICK, approval))
        self.assertFalse(self.auth.verify(CLICK, approval))
        self.assertEqual(self.auth.last_error, "already used")

    def test_failed_consume_does_not_burn_nonce(self):
        approval = self.auth.issue(CLICK)
        self.assertFalse(self.auth.consume(TYPED, approval))
        self.assertTrue(self.auth.consume(CLICK, approval))

    def test_tokens_are_independent(self):
        first = self.auth.issue(CLICK)
        second = self.auth.issue(CLICK)
        self.assertTrue(self.auth.consume(CLICK, first))
        self.assertTrue(self.auth.consume(CLICK, second))


class ConstructionTests(unittest.TestCase):
    def test_empty_secret_rejected(self):
        with self.assertRaises(ValueError):
            ApprovalAuthority(b"")

    def test_non_positive_ttl_rejected(self):
        for ttl in (0, -1):
            with self.assertRaises(ValueError):
                ApprovalAuthority(SECRET, ttl_s=ttl)

    def test_redacted_hides_secret(self):
        auth = ApprovalAuthority(SECRET)
        text = auth.redacted()
        self.assertIn("redacted", text)
        self.assertNotIn(SECRET.hex(), text)
        self.assertNotIn("deadbeef", text)
        self.assertNotIn(repr(SECRET), text)


class ModelCannotApproveTests(unittest.TestCase):
    def test_model_cannot_approve(self):
        with self.assertRaises(PermissionError) as ctx:
            model_cannot_approve()
        self.assertEqual(
            str(ctx.exception), "approval must come from the host, not the model"
        )


class ApprovalSourceTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.auth = ApprovalAuthority(SECRET, ttl_s=60, now=self.clock)

    def test_human_grant_records_source(self):
        approval = self.auth.issue(CLICK)
        self.assertEqual(approval.source, "human")

    def test_injected_issue_is_denied(self):
        with self.assertRaises(PermissionError):
            self.auth.issue(CLICK, source="injected")
        self.assertEqual(self.auth.last_error, "injected input cannot approve")

    def test_request_injected_records_denial(self):
        decision = self.auth.request(CLICK, source="injected")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.source, "injected")
        self.assertIn("cannot approve", decision.reason)
        self.assertIsNone(decision.approval)

    def test_request_human_grants_with_token(self):
        decision = self.auth.request(CLICK)
        self.assertTrue(decision.granted)
        self.assertEqual(decision.source, "human")
        self.assertIsNotNone(decision.approval)

    def test_unknown_source_rejected(self):
        with self.assertRaises(ValueError):
            self.auth.issue(CLICK, source="robot")


class ApprovalPromptTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.prompt = ApprovalPrompt(now=self.clock)

    def test_human_approve_after_grace_grants(self):
        self.prompt.show()
        self.clock.t += 0.5
        decision = self.prompt.submit("approve")
        self.assertTrue(decision.granted)
        self.assertEqual(decision.source, "human")

    def test_injected_approve_denies_with_source(self):
        self.prompt.show()
        self.clock.t += 1.0
        decision = self.prompt.submit("approve", source="injected")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.source, "injected")
        self.assertIn("injected", decision.reason)

    def test_return_with_nothing_focused_denies(self):
        self.prompt.show()
        self.clock.t += 1.0
        decision = self.prompt.submit("default")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.source, "default")
        self.assertIn("default is deny", decision.reason)

    def test_input_within_grace_is_ignored(self):
        self.prompt.show()
        self.clock.t += 0.25
        self.assertIsNone(self.prompt.submit("approve"))
        self.assertEqual(self.prompt.decisions, ())

    def test_deny_beats_approve_in_same_window(self):
        self.prompt.show()
        self.clock.t += 1.0
        decision = self.prompt.submit_all(["approve", "deny"])
        self.assertFalse(decision.granted)

    def test_approve_after_deny_is_denied(self):
        self.prompt.show()
        self.clock.t += 1.0
        self.prompt.submit("deny")
        decision = self.prompt.submit("approve")
        self.assertFalse(decision.granted)
        self.assertIn("deny wins", decision.reason)

    def test_timeout_denies_with_source(self):
        self.prompt.show()
        self.clock.t += 1.0
        decision = self.prompt.submit("timeout")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.source, "timeout")

    def test_every_decision_is_receipted(self):
        self.prompt.show()
        self.clock.t += 1.0
        self.prompt.submit("approve")
        self.prompt.submit("deny")
        self.assertEqual([d.granted for d in self.prompt.decisions], [True, False])
        self.assertEqual([d.source for d in self.prompt.decisions], ["human", "human"])


if __name__ == "__main__":
    unittest.main()
