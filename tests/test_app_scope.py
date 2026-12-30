"""Scoped app permission tests: grants, expiry, read-only, approval, fail-closed."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.app_scope import (  # noqa: E402
    AppScope,
    MAX_TTL_S,
    ScopeRegistry,
    check_action,
)
from savvy.gate import Action, GateDecision, Risk, classify  # noqa: E402


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class TestScopeRegistry(unittest.TestCase):
    def test_missing_scope_denies(self):
        reg = ScopeRegistry(now=Clock())
        d = reg.check("mail", Risk.READ)
        self.assertEqual(d.decision, "deny")
        self.assertIn("no scope", d.reason)

    def test_blank_app_denies(self):
        reg = ScopeRegistry(now=Clock())
        self.assertEqual(reg.check("", Risk.READ).decision, "deny")

    def test_grant_allows_until_expiry(self):
        clock = Clock()
        reg = ScopeRegistry(now=clock)
        scope = reg.grant("Mail", 60)
        self.assertEqual(scope.app, "mail")
        self.assertEqual(reg.check("mail", Risk.WRITE).decision, "allow")
        clock.t += 59
        d = reg.check("mail", Risk.WRITE)
        self.assertEqual(d.decision, "allow")
        self.assertAlmostEqual(d.remaining_s, 1.0)
        clock.t += 1
        d = reg.check("mail", Risk.WRITE)
        self.assertEqual(d.decision, "deny")
        self.assertIn("expired", d.reason)

    def test_read_only_denies_mutation_allows_read(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("mail", 300, read_only=True)
        self.assertEqual(reg.check("mail", Risk.READ).decision, "allow")
        for risk in (Risk.WRITE, Risk.SPEND, Risk.DESTRUCTIVE):
            d = reg.check("mail", risk)
            self.assertEqual(d.decision, "deny")
            self.assertIn("read-only", d.reason)

    def test_require_approval_confirms_mutation(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("mail", 300, require_approval=True)
        self.assertEqual(reg.check("mail", Risk.READ).decision, "allow")
        d = reg.check("mail", Risk.WRITE)
        self.assertEqual(d.decision, "confirm")
        self.assertIn("requires approval", d.reason)

    def test_revoke_denies_immediately(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("mail", 300)
        self.assertTrue(reg.revoke("MAIL"))
        self.assertFalse(reg.revoke("mail"))
        self.assertEqual(reg.check("mail", Risk.READ).decision, "deny")

    def test_ttl_bounds_are_enforced(self):
        reg = ScopeRegistry(now=Clock())
        for bad in (0, 0.5, MAX_TTL_S + 1, "60", None):
            with self.assertRaises(ValueError):
                reg.grant("mail", bad)

    def test_conflicting_modes_rejected(self):
        with self.assertRaises(ValueError):
            AppScope(app="mail", until=2000, read_only=True, require_approval=True)

    def test_scope_duration_max_enforced(self):
        with self.assertRaises(ValueError):
            AppScope(app="mail", until=1000 + MAX_TTL_S + 1, granted_at=1000)

    def test_manifest_roundtrip_and_digest(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("mail", 300, read_only=True)
        reg.grant("files", 600, require_approval=True)
        manifest = reg.to_manifest()
        loaded = ScopeRegistry.from_manifest(manifest, now=Clock())
        self.assertEqual(loaded.digest, reg.digest)
        self.assertEqual(len(loaded.scopes()), 2)
        tampered = dict(manifest)
        tampered["scopes"] = [dict(s, read_only=False) for s in manifest["scopes"]]
        with self.assertRaises(ValueError):
            ScopeRegistry.from_manifest(tampered)

    def test_manifest_rejects_unknown_fields(self):
        with self.assertRaises(ValueError):
            ScopeRegistry.from_manifest({"scopes": [{"app": "mail", "until": 2000, "wildcard": True}]})
        with self.assertRaises(ValueError):
            ScopeRegistry.from_manifest({"scopes": [], "default": "allow"})
        with self.assertRaises(ValueError):
            ScopeRegistry.from_manifest({"not_scopes": []})


class TestCheckAction(unittest.TestCase):
    def _classify(self, action):
        return classify(action)

    def test_scope_denial_tightens_gate_allow(self):
        reg = ScopeRegistry(now=Clock())
        action = Action(kind="click", text="ok")
        risk, decision, reason = check_action(action, "mail", reg, classify=self._classify)
        self.assertEqual(decision, GateDecision.BLOCK)
        self.assertIn("no scope", reason)

    def test_gate_block_wins_over_scope_allow(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("terminal", 300)
        action = Action(kind="script", text="rm -rf /")
        risk, decision, reason = check_action(action, "terminal", reg, classify=self._classify)
        self.assertEqual(decision, GateDecision.BLOCK)
        self.assertIn("hard rule", reason)

    def test_scope_confirm_upgrades_allow(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("mail", 300, require_approval=True)
        action = Action(kind="type", text="hello")
        risk, decision, reason = check_action(action, "mail", reg, classify=self._classify)
        self.assertEqual(decision, GateDecision.CONFIRM)
        self.assertIn("requires approval", reason)

    def test_scope_allow_keeps_gate_allow(self):
        reg = ScopeRegistry(now=Clock())
        reg.grant("mail", 300)
        action = Action(kind="click", text="ok")
        risk, decision, reason = check_action(action, "mail", reg, classify=self._classify)
        self.assertEqual(decision, GateDecision.ALLOW)


if __name__ == "__main__":
    unittest.main()
