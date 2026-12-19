"""Policy manifest tests: matching, precedence, validation, digest, example."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import Action  # noqa: E402
from savvy.policy_manifest import (  # noqa: E402
    DECISIONS,
    VERSION,
    PolicyEngine,
    PolicyManifest,
    Rule,
    canonical_json,
    compute_digest,
    example_manifest,
    load,
)


def manifest(*rules, name="test"):
    return PolicyManifest(version=VERSION, name=name, rules=list(rules))


def rule(rule_id, match=None, decision="deny", priority=0, reason=""):
    return Rule(id=rule_id, match=match or {}, decision=decision, priority=priority, reason=reason)


def payload(rules, **overrides):
    data = {"version": VERSION, "name": "test", "rules": rules}
    data.update(overrides)
    return data


def write_json(tmp, data, name="policy.json"):
    path = Path(tmp) / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class MatchingTests(unittest.TestCase):
    def test_tool_matches_action_kind(self):
        engine = PolicyEngine(manifest(rule("r", {"tool": "script"}, "allow")))
        self.assertEqual(engine.evaluate(Action("script", "ls")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("click", "ls")).rule_id, None)

    def test_tool_accepts_a_list(self):
        engine = PolicyEngine(manifest(rule("r", {"tool": ["script", "api"]}, "allow")))
        self.assertEqual(engine.evaluate(Action("api", "x")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("script", "x")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("click", "x")).rule_id, None)

    def test_kind_matches_action_kind(self):
        engine = PolicyEngine(manifest(rule("r", {"kind": ["type", "key"]}, "allow")))
        self.assertEqual(engine.evaluate(Action("type", "x")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("key", "x")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("click", "x")).rule_id, None)

    def test_text_regex_searches_action_text(self):
        engine = PolicyEngine(manifest(rule("r", {"text_regex": r"\bsudo\b"}, "allow")))
        self.assertEqual(engine.evaluate(Action("script", "please sudo now")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("script", "sudoers file")).rule_id, None)
        self.assertEqual(engine.evaluate(Action("script", "SUDO")).rule_id, None)

    def test_target_role_matches_action_target(self):
        engine = PolicyEngine(manifest(rule("r", {"target_role": "button"}, "allow")))
        self.assertEqual(engine.evaluate(Action("click", "", "button")).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("click", "", "link")).rule_id, None)

    def test_domain_comes_from_context(self):
        engine = PolicyEngine(manifest(rule("r", {"domain": "bank.example"}, "allow")))
        self.assertEqual(engine.evaluate(Action("click"), {"domain": "bank.example"}).rule_id, "r")
        self.assertEqual(engine.evaluate(Action("click"), {"domain": "other"}).rule_id, None)
        self.assertEqual(engine.evaluate(Action("click")).rule_id, None)

    def test_all_keys_must_match(self):
        match = {
            "tool": "script",
            "kind": "script",
            "text_regex": "rm",
            "target_role": "shell",
            "domain": "host",
        }
        engine = PolicyEngine(manifest(rule("all", match, "allow")))
        context = {"domain": "host"}
        self.assertEqual(engine.evaluate(Action("script", "rm x", "shell"), context).rule_id, "all")
        self.assertEqual(engine.evaluate(Action("click", "rm x", "shell"), context).rule_id, None)
        self.assertEqual(engine.evaluate(Action("script", "ls x", "shell"), context).rule_id, None)
        self.assertEqual(engine.evaluate(Action("script", "rm x", "button"), context).rule_id, None)
        self.assertEqual(engine.evaluate(Action("script", "rm x", "shell")).rule_id, None)
        self.assertEqual(
            engine.evaluate(Action("script", "rm x", "shell"), {"domain": "other"}).rule_id, None
        )

    def test_empty_match_is_a_catch_all(self):
        engine = PolicyEngine(manifest(rule("all", {}, "allow")))
        for action in (Action("click"), Action("script", "x", "y"), Action("scroll", "", "z")):
            self.assertEqual(engine.evaluate(action).rule_id, "all")


class PrecedenceTests(unittest.TestCase):
    def test_higher_priority_wins_over_decision(self):
        engine = PolicyEngine(
            manifest(rule("low-deny", {}, "deny", 0), rule("high-allow", {}, "allow", 10))
        )
        self.assertEqual(engine.evaluate(Action("click")).rule_id, "high-allow")

    def test_deny_beats_confirm_beats_allow_at_equal_priority(self):
        rules = [rule("a-allow", {}, "allow"), rule("b-confirm", {}, "confirm"), rule("c-deny", {}, "deny")]
        self.assertEqual(PolicyEngine(manifest(*rules)).evaluate(Action("click")).decision, "deny")
        self.assertEqual(PolicyEngine(manifest(*rules[:2])).evaluate(Action("click")).decision, "confirm")
        self.assertEqual(PolicyEngine(manifest(*rules[:1])).evaluate(Action("click")).decision, "allow")

    def test_equal_priority_same_decision_sorted_by_id(self):
        engine = PolicyEngine(manifest(rule("z-allow", {}, "allow"), rule("a-allow", {}, "allow")))
        self.assertEqual(engine.evaluate(Action("click")).rule_id, "a-allow")

    def test_manifest_order_does_not_matter(self):
        rules = [rule("b", {}, "confirm", 1), rule("a", {}, "allow", 1), rule("c", {}, "deny", 5)]
        forward = PolicyEngine(manifest(*rules)).evaluate(Action("click"))
        backward = PolicyEngine(manifest(*reversed(rules))).evaluate(Action("click"))
        self.assertEqual((forward.decision, forward.rule_id), (backward.decision, backward.rule_id))
        self.assertEqual(forward.rule_id, "c")

    def test_default_deny_when_nothing_matches(self):
        engine = PolicyEngine(manifest())
        decision = engine.evaluate(Action("click", "x"))
        self.assertEqual(decision.decision, "deny")
        self.assertIsNone(decision.rule_id)
        self.assertEqual(decision.reason, "default deny")

    def test_default_deny_when_rules_miss(self):
        engine = PolicyEngine(manifest(rule("r", {"kind": "script"}, "allow")))
        self.assertEqual(engine.evaluate(Action("click")).rule_id, None)


class DigestTests(unittest.TestCase):
    def test_stable_across_match_key_order(self):
        a = Rule("r", {"tool": "script", "domain": "host"}, "deny", 1, "why")
        b = Rule("r", {"domain": "host", "tool": "script"}, "deny", 1, "why")
        self.assertEqual(canonical_json([a]), canonical_json([b]))
        self.assertEqual(compute_digest([a]), compute_digest([b]))

    def test_changes_when_rules_change(self):
        digest = compute_digest([Rule("r", {"tool": "script"}, "deny", 1, "why")])
        variants = [
            Rule("r", {"tool": "api"}, "deny", 1, "why"),
            Rule("r", {"tool": "script"}, "allow", 1, "why"),
            Rule("r", {"tool": "script"}, "deny", 2, "why"),
            Rule("s", {"tool": "script"}, "deny", 1, "why"),
            Rule("r", {"tool": "script"}, "deny", 1, "because"),
        ]
        for variant in variants:
            self.assertNotEqual(digest, compute_digest([variant]))

    def test_manifest_computes_digest_when_absent(self):
        manifest_ = manifest(rule("r", {}, "deny"))
        self.assertEqual(manifest_.digest, compute_digest(manifest_.rules))

    def test_load_accepts_reordered_json_keys(self):
        digest = compute_digest([Rule("r", {"tool": "script", "domain": "host"}, "deny", 1, "why")])
        rule_a = {
            "id": "r",
            "match": {"tool": "script", "domain": "host"},
            "decision": "deny",
            "priority": 1,
            "reason": "why",
        }
        rule_b = {
            "reason": "why",
            "priority": 1,
            "decision": "deny",
            "match": {"domain": "host", "tool": "script"},
            "id": "r",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for index, raw_rule in enumerate((rule_a, rule_b)):
                path = write_json(
                    tmp,
                    {"version": VERSION, "name": "n", "rules": [raw_rule], "digest": digest},
                    f"p{index}.json",
                )
                self.assertEqual(load(path).digest, digest)


class LoadValidationTests(unittest.TestCase):
    def assert_load_error(self, data, pattern=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, data)
            if pattern is None:
                with self.assertRaises(ValueError):
                    load(path)
            else:
                with self.assertRaisesRegex(ValueError, pattern):
                    load(path)

    def test_valid_manifest_roundtrip_with_digest(self):
        expected = compute_digest([Rule("r1", {"kind": "script"}, "deny", 5, "x")])
        data = payload(
            [{"id": "r1", "match": {"kind": "script"}, "decision": "deny", "priority": 5, "reason": "x"}],
            digest=expected,
        )
        with tempfile.TemporaryDirectory() as tmp:
            loaded = load(write_json(tmp, data))
        self.assertEqual(loaded.version, VERSION)
        self.assertEqual(loaded.name, "test")
        self.assertEqual(loaded.default, "deny")
        self.assertEqual(loaded.digest, expected)
        self.assertEqual(loaded.rules[0].id, "r1")

    def test_digest_computed_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            loaded = load(write_json(tmp, payload([{"id": "r", "match": {}, "decision": "allow"}])))
        self.assertEqual(loaded.digest, compute_digest(loaded.rules))

    def test_bad_version(self):
        self.assert_load_error(payload([], version="savvy-policy-v2"), "version")

    def test_missing_version(self):
        data = payload([])
        del data["version"]
        self.assert_load_error(data, "version")

    def test_bad_name(self):
        self.assert_load_error(payload([], name=""), "name")
        data = payload([])
        del data["name"]
        self.assert_load_error(data, "name")

    def test_rules_not_a_list(self):
        self.assert_load_error(payload({"id": "r"}), "rules")

    def test_bad_decision(self):
        self.assert_load_error(payload([{"id": "r", "match": {}, "decision": "maybe"}]), "decision")

    def test_missing_decision(self):
        self.assert_load_error(payload([{"id": "r", "match": {}}]), "decision")

    def test_invalid_regex(self):
        self.assert_load_error(
            payload([{"id": "r", "match": {"text_regex": "("}, "decision": "deny"}]), "text_regex"
        )

    def test_unknown_match_key(self):
        self.assert_load_error(
            payload([{"id": "r", "match": {"command": "rm"}, "decision": "deny"}]), "unknown match"
        )

    def test_duplicate_rule_ids(self):
        rules = [
            {"id": "same", "match": {}, "decision": "deny"},
            {"id": "same", "match": {}, "decision": "allow"},
        ]
        self.assert_load_error(payload(rules), "duplicate")

    def test_digest_mismatch(self):
        self.assert_load_error(payload([], digest="0" * 64), "digest")

    def test_default_allow_rejected(self):
        self.assert_load_error(payload([], default="allow"), "default")

    def test_unknown_manifest_field(self):
        self.assert_load_error(payload([], extra=True), "unknown fields")

    def test_unknown_rule_field(self):
        self.assert_load_error(
            payload([{"id": "r", "match": {}, "decision": "deny", "notes": "x"}]), "unknown fields"
        )

    def test_bad_match_value_types(self):
        for match in ({"tool": []}, {"tool": 5}, {"kind": ["ok", 3]}, {"text_regex": 5}, {"domain": ["x"]}):
            self.assert_load_error(payload([{"id": "r", "match": match, "decision": "deny"}]))

    def test_bad_priority(self):
        for priority in ("high", True, 1.5):
            self.assert_load_error(
                payload([{"id": "r", "match": {}, "decision": "deny", "priority": priority}])
            )


class ManifestShapeTests(unittest.TestCase):
    def test_manifest_cannot_default_to_allow(self):
        with self.assertRaises(ValueError):
            PolicyManifest(version=VERSION, name="x", default="allow")

    def test_bad_version_and_name(self):
        with self.assertRaises(ValueError):
            PolicyManifest(version="v0", name="x")
        with self.assertRaises(ValueError):
            PolicyManifest(version=VERSION, name="  ")

    def test_duplicate_ids_rejected_even_without_json(self):
        with self.assertRaises(ValueError):
            manifest(rule("same", {}, "deny"), rule("same", {}, "allow"))

    def test_rule_rejects_bad_values_directly(self):
        with self.assertRaises(ValueError):
            Rule("r", {}, "maybe")
        with self.assertRaises(ValueError):
            Rule("", {}, "deny")
        with self.assertRaises(ValueError):
            Rule("r", {"nope": "x"}, "deny")
        with self.assertRaises(ValueError):
            Rule("r", {"text_regex": "("}, "deny")

    def test_declared_digest_must_match(self):
        with self.assertRaises(ValueError):
            PolicyManifest(version=VERSION, name="x", rules=[rule("r")], digest="0" * 64)


class ExampleManifestTests(unittest.TestCase):
    def setUp(self):
        self.engine = PolicyEngine(example_manifest())

    def check(self, action, decision, rule_id, context=None):
        result = self.engine.evaluate(action, context)
        self.assertEqual((result.decision, result.rule_id), (decision, rule_id), result)

    def test_has_three_unique_rules(self):
        ids = [r.id for r in example_manifest().rules]
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)

    def test_sudo_script_denied(self):
        self.check(Action("script", "sudo rm -rf /"), "deny", "deny-sudo-script")

    def test_sudo_denied_even_if_text_also_needs_confirmation(self):
        self.check(Action("script", "sudo delete everything"), "deny", "deny-sudo-script")

    def test_delete_confirmed(self):
        self.check(Action("click", "delete account"), "confirm", "confirm-destructive")

    def test_send_confirmed(self):
        self.check(Action("type", "send email to bob"), "confirm", "confirm-destructive")

    def test_spend_confirmed(self):
        self.check(Action("api", "purchase tokens"), "confirm", "confirm-destructive")

    def test_transfer_confirmed(self):
        self.check(Action("script", "transfer funds"), "confirm", "confirm-destructive")

    def test_plain_click_allowed_by_read_rule(self):
        self.check(Action("click", "open settings"), "allow", "allow-read")

    def test_scroll_allowed(self):
        self.check(Action("scroll", ""), "allow", "allow-read")

    def test_unlisted_kind_falls_through_to_default_deny(self):
        self.check(Action("type", "hello"), "deny", None)
        self.assertEqual(self.engine.evaluate(Action("type", "hello")).reason, "default deny")


class FailClosedTests(unittest.TestCase):
    def test_odd_action_text_never_raises(self):
        engine = PolicyEngine(example_manifest())
        for text in ("(unclosed [regex *", "\\", "a" * 10000, None, 42):
            result = engine.evaluate(Action("click", text))
            self.assertIn(result.decision, DECISIONS)

    def test_non_dict_context_is_ignored(self):
        engine = PolicyEngine(manifest(rule("r", {"domain": "host"}, "allow")))
        self.assertEqual(engine.evaluate(Action("click"), "host").decision, "deny")

    def test_none_action_is_denied(self):
        engine = PolicyEngine(example_manifest())
        self.assertEqual(engine.evaluate(None).decision, "deny")

    def test_malformed_kind_and_target_do_not_raise(self):
        engine = PolicyEngine(manifest(rule("r", {"kind": ["click"]}, "allow")))
        result = engine.evaluate(Action(None, "", None))
        self.assertEqual(result.decision, "deny")


if __name__ == "__main__":
    unittest.main()
