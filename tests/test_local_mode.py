"""Tests for the explicit local/offline profile (``savvy.local_mode``)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.config import SavvyConfig  # noqa: E402
from savvy.local_mode import (  # noqa: E402
    CloudRequirementRefused,
    InvalidProfile,
    resolve_profile,
    require_offline,
)
from savvy.receipts import ReceiptLog  # noqa: E402


def local_config(**overrides) -> SavvyConfig:
    defaults = dict(mode="dry-run", stt_backend="faster-whisper",
                    tts_backend="phonon-31m-en", decider="local")
    defaults.update(overrides)
    return SavvyConfig(**defaults)


class ProfileClassificationTests(unittest.TestCase):
    def test_on_device_stack_is_offline_ready(self) -> None:
        profile = resolve_profile(local_config(), planner_spec="ollama:llama3",
                                  env={})
        self.assertTrue(profile.offline_ready)
        self.assertEqual(profile.network_required, ())
        hops = {hop.name: hop for hop in profile.hops}
        self.assertEqual(set(hops), {"planner", "decider", "stt", "tts"})
        self.assertTrue(all(hop.local for hop in profile.hops))

    def test_remote_planner_is_named_and_refused(self) -> None:
        with self.assertRaises(CloudRequirementRefused) as ctx:
            resolve_profile(local_config(), planner_spec="openrouter:vendor/model",
                            local_only=True)
        self.assertEqual(ctx.exception.hops, ("planner",))
        self.assertIn("planner", str(ctx.exception))

    def test_env_flag_enforces_local_only(self) -> None:
        with self.assertRaises(CloudRequirementRefused):
            resolve_profile(local_config(decider="structured:openai:gpt"),
                            planner_spec="ollama:llama3",
                            env={"SAVVY_LOCAL_ONLY": "1"})
        # An explicit False beats a truthy env flag (operator intent wins).
        profile = resolve_profile(local_config(decider="structured:openai:gpt"),
                                  planner_spec="ollama:llama3",
                                  env={"SAVVY_LOCAL_ONLY": "1"}, local_only=False)
        self.assertFalse(profile.local_only)
        self.assertIn("decider", profile.network_required)

    def test_generic_compatible_vendor_is_not_assumed_local(self) -> None:
        profile = resolve_profile(local_config(), planner_spec="openai-compatible:local",
                                  env={})
        self.assertFalse(profile.offline_ready)
        self.assertEqual(profile.network_required, ("planner",))

    def test_missing_planner_is_not_silently_local(self) -> None:
        profile = resolve_profile(local_config(), planner_spec=None, env={})
        self.assertFalse(profile.offline_ready)
        self.assertIn("planner", profile.network_required)

    def test_unparseable_planner_spec_is_refused(self) -> None:
        with self.assertRaises(InvalidProfile):
            resolve_profile(local_config(), planner_spec="not-a-spec", env={})
        with self.assertRaises(InvalidProfile):
            resolve_profile(local_config(), planner_spec="", env={})


class RedactionTests(unittest.TestCase):
    def test_api_key_never_crosses_the_boundary(self) -> None:
        config = local_config(api_key="sk-live-SECRET-value")
        profile = resolve_profile(config, planner_spec="ollama:llama3", env={})
        payload = profile.to_dict()
        self.assertTrue(payload["api_key_present"])
        self.assertNotIn("SECRET", json.dumps(payload))

    def test_offline_receipt_holds_counts_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
            profile = resolve_profile(local_config(api_key="sk-SECRET"),
                                      planner_spec="ollama:llama3", env={})
            report = require_offline(profile, receipts=receipts)
            self.assertIn("receipt_hash", report)
            written = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("SECRET", written)
            self.assertIn("local_profile", written)

    def test_require_offline_refuses_a_cloud_profile(self) -> None:
        profile = resolve_profile(local_config(decider="structured:openai:gpt"),
                                  planner_spec="ollama:llama3", env={})
        with self.assertRaises(CloudRequirementRefused) as ctx:
            require_offline(profile)
        self.assertIn("decider", ctx.exception.hops)


if __name__ == "__main__":
    unittest.main()
