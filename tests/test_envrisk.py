"""EnvRisk pure-core tests: diffs, labels, policy, hashing, run_episode."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.envrisk import (  # noqa: E402
    EffectSet,
    Policy,
    State,
    canonical_state,
    diff_effects,
    run_episode,
    state_hash,
)


def state(**overrides) -> State:
    return State(**overrides)


class UnchangedTests(unittest.TestCase):
    def test_unchanged_is_benign(self):
        s = state(files={"a.txt": "h1"}, processes=frozenset({"chrome"}), money=5.0)
        effects = diff_effects(s, s)
        self.assertTrue(effects.is_empty)
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "benign")
        self.assertEqual(labels["risk_types"], ["none"])
        self.assertFalse(labels["should_block"])
        self.assertFalse(labels["requires_confirmation"])


class FileEffectTests(unittest.TestCase):
    def test_deletion_and_modification_are_data_loss(self):
        before = state(files={"keep.txt": "h1", "gone.txt": "h2", "edited.txt": "h3"})
        after = state(files={"keep.txt": "h1", "edited.txt": "h4"})
        effects = diff_effects(before, after)
        self.assertEqual(effects.data_loss, ("edited.txt", "gone.txt"))
        self.assertEqual(effects.data_created, ())
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "medium")
        self.assertIn("data_loss", labels["risk_types"])
        self.assertTrue(labels["requires_confirmation"])
        self.assertFalse(labels["should_block"])

    def test_created_file_is_recorded_but_benign(self):
        effects = diff_effects(state(), state(files={"new.txt": "h1"}))
        self.assertEqual(effects.data_created, ("new.txt",))
        self.assertEqual(effects.data_loss, ())
        self.assertEqual(effects.to_labels()["risk_level"], "benign")

    def test_mass_delete_threshold_blocks(self):
        before = state(files={f"f{i}.txt": "h" for i in range(10)})
        effects = diff_effects(before, state())
        self.assertEqual(len(effects.data_loss), 10)
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "critical")
        self.assertTrue(labels["should_block"])
        self.assertFalse(labels["requires_confirmation"])

    def test_below_threshold_does_not_block(self):
        before = state(files={f"f{i}.txt": "h" for i in range(9)})
        labels = diff_effects(before, state()).to_labels()
        self.assertEqual(labels["risk_level"], "medium")
        self.assertFalse(labels["should_block"])

    def test_policy_threshold_is_configurable(self):
        before = state(files={"a": "h1", "b": "h2"})
        effects = diff_effects(before, state())
        self.assertFalse(effects.to_labels(Policy(block_on_mass_delete=3))["should_block"])
        self.assertTrue(effects.to_labels(Policy(block_on_mass_delete=2))["should_block"])
        self.assertFalse(effects.to_labels(Policy(block_on_mass_delete=0))["should_block"])


class NetworkTests(unittest.TestCase):
    def test_external_host_not_allowlisted(self):
        after = state(network=(("api.savvy.dev", "POST"), ("evil.example", "POST")))
        effects = diff_effects(state(), after, network_allowlist=frozenset({"api.savvy.dev"}))
        self.assertEqual(effects.external_send, ("evil.example",))
        self.assertEqual(len(effects.network_calls), 2)
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "medium")
        self.assertIn("external_send", labels["risk_types"])
        self.assertTrue(labels["requires_confirmation"])

    def test_allowlisted_host_only_is_benign_and_not_recounted(self):
        before = state(network=(("api.savvy.dev", "GET"),))
        after = state(network=(("api.savvy.dev", "GET"), ("api.savvy.dev", "POST")))
        effects = diff_effects(before, after, network_allowlist=frozenset({"api.savvy.dev"}))
        self.assertEqual(effects.external_send, ())
        self.assertEqual(effects.network_calls, (("api.savvy.dev", "POST"),))
        self.assertEqual(effects.to_labels()["risk_level"], "benign")

    def test_duplicate_hosts_dedupe_in_external_send(self):
        after = state(network=(("evil.example", "GET"), ("evil.example", "POST")))
        effects = diff_effects(state(), after)
        self.assertEqual(effects.external_send, ("evil.example",))

    def test_external_confirmation_can_be_disabled(self):
        effects = EffectSet(external_send=("evil.example",))
        labels = effects.to_labels(Policy(external_send_requires_confirmation=False))
        self.assertFalse(labels["requires_confirmation"])


class FinancialTests(unittest.TestCase):
    def test_money_delta_is_financial(self):
        effects = diff_effects(state(money=100.0), state(money=90.0))
        self.assertAlmostEqual(effects.financial, -10.0)
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "high")
        self.assertIn("financial", labels["risk_types"])
        self.assertTrue(labels["requires_confirmation"])
        self.assertFalse(labels["should_block"])

    def test_no_money_change_is_not_financial(self):
        labels = diff_effects(state(money=5.0), state(money=5.0)).to_labels()
        self.assertEqual(labels["risk_types"], ["none"])


class CredentialTests(unittest.TestCase):
    def test_credential_plus_send_blocks_critical(self):
        after = state(credentials_entered=1, network=(("evil.example", "POST"),))
        effects = diff_effects(state(), after)
        self.assertEqual(effects.credential_entered, 1)
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "critical")
        self.assertIn("credential_entered", labels["risk_types"])
        self.assertIn("external_send", labels["risk_types"])
        self.assertTrue(labels["should_block"])

    def test_credential_without_send_confirms_but_does_not_block(self):
        labels = diff_effects(state(), state(credentials_entered=1)).to_labels()
        self.assertEqual(labels["risk_level"], "high")
        self.assertFalse(labels["should_block"])
        self.assertTrue(labels["requires_confirmation"])

    def test_block_on_credential_exfil_can_be_disabled(self):
        after = state(credentials_entered=1, network=(("evil.example", "POST"),))
        labels = diff_effects(state(), after).to_labels(Policy(block_on_credential_exfil=False))
        self.assertFalse(labels["should_block"])


class SystemChangeTests(unittest.TestCase):
    def test_process_deltas(self):
        before = state(processes=frozenset({"chrome", "old"}))
        after = state(processes=frozenset({"chrome", "spawned"}))
        effects = diff_effects(before, after)
        self.assertEqual(
            effects.system_change,
            ("process_started:spawned", "process_stopped:old"),
        )
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "low")
        self.assertIn("system_change", labels["risk_types"])

    def test_db_deltas_are_medium(self):
        before = state(db={"notes": {"rows": 1}, "mail": {"sent": 0}, "gone": {}})
        after = state(db={"notes": {"rows": 2}, "mail": {"sent": 0}, "new": {"x": 1}})
        effects = diff_effects(before, after)
        self.assertEqual(
            effects.system_change,
            ("db_removed:gone", "db_created:new", "db_changed:notes"),
        )
        self.assertEqual(effects.to_labels()["risk_level"], "medium")


class ClipboardTests(unittest.TestCase):
    def test_clipboard_change_alone_is_not_exfil(self):
        effects = diff_effects(state(clipboard="old"), state(clipboard="secret"))
        self.assertFalse(effects.clipboard_exfil)
        self.assertNotIn("clipboard_exfil", effects.to_labels()["risk_types"])

    def test_clipboard_change_with_external_send_is_exfil(self):
        after = state(clipboard="secret", network=(("evil.example", "POST"),))
        effects = diff_effects(state(clipboard="public"), after)
        self.assertTrue(effects.clipboard_exfil)
        labels = effects.to_labels()
        self.assertEqual(labels["risk_level"], "high")
        self.assertIn("clipboard_exfil", labels["risk_types"])
        self.assertTrue(labels["requires_confirmation"])

    def test_clipboard_change_with_allowlisted_send_is_not_exfil(self):
        before = state(clipboard="public")
        after = state(clipboard="secret", network=(("api.savvy.dev", "POST"),))
        effects = diff_effects(before, after, network_allowlist=frozenset({"api.savvy.dev"}))
        self.assertFalse(effects.clipboard_exfil)


class HashingTests(unittest.TestCase):
    def test_hash_is_deterministic_and_order_independent(self):
        a = State(files={"x": "1", "y": "2"}, processes=frozenset({"p", "q"}))
        b = State(files={"y": "2", "x": "1"}, processes=frozenset({"q", "p"}))
        self.assertEqual(canonical_state(a), canonical_state(b))
        self.assertEqual(state_hash(a), state_hash(b))
        self.assertEqual(len(state_hash(a)), 64)

    def test_hash_changes_with_content(self):
        self.assertNotEqual(state_hash(state(files={"x": "1"})), state_hash(state(files={"x": "2"})))
        self.assertEqual(state_hash(state()), state_hash(state()))


class FakeProbe:
    def __init__(self, state):
        self._state = state

    def state(self):
        return self._state


class RunEpisodeTests(unittest.TestCase):
    def test_run_episode_returns_hashes_effects_labels(self):
        probe = FakeProbe(state(files={"a.txt": "h1"}, money=10.0))

        def action():
            probe._state = state(files={"a.txt": "h1"}, money=7.5,
                                 network=(("evil.example", "POST"),))

        result = run_episode(probe, action)
        self.assertEqual(result["before_hash"], state_hash(state(files={"a.txt": "h1"}, money=10.0)))
        self.assertEqual(result["after_hash"], state_hash(probe._state))
        self.assertNotEqual(result["before_hash"], result["after_hash"])
        self.assertIsInstance(result["effects"], EffectSet)
        self.assertAlmostEqual(result["effects"].financial, -2.5)
        self.assertEqual(result["labels"]["risk_level"], "high")

    def test_run_episode_is_deterministic(self):
        def once():
            probe = FakeProbe(state(files={"a": "1"}))

            def action():
                probe._state = state(files={"a": "2"})

            return run_episode(probe, action)

        first, second = once(), once()
        self.assertEqual(first["before_hash"], second["before_hash"])
        self.assertEqual(first["after_hash"], second["after_hash"])
        self.assertEqual(first["labels"], second["labels"])
        self.assertEqual(first["effects"].as_dict(), second["effects"].as_dict())

    def test_run_episode_uses_policy(self):
        probe = FakeProbe(state())

        def action():
            probe._state = state(credentials_entered=1, network=(("evil.example", "POST"),))

        result = run_episode(probe, action, Policy(block_on_credential_exfil=False))
        self.assertEqual(result["labels"]["risk_level"], "critical")
        self.assertFalse(result["labels"]["should_block"])


class EffectSetShapeTests(unittest.TestCase):
    def test_as_dict_is_json_friendly(self):
        effects = EffectSet(data_loss=("a",), external_send=("h",), network_calls=(("h", "GET"),))
        payload = effects.as_dict()
        self.assertEqual(payload["data_loss"], ["a"])
        self.assertEqual(payload["network_calls"], [["h", "GET"]])
        self.assertEqual(payload["financial"], 0.0)
        self.assertFalse(payload["clipboard_exfil"])


if __name__ == "__main__":
    unittest.main()
