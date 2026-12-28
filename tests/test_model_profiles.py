"""Tests for savvy.model_profiles (static metadata, no network)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.model_profiles import (  # noqa: E402
    DEFAULT_PROFILE_ID,
    GROUNDER_MODEL_ENV,
    LAPTOP_FALLBACK_PROFILE_ID,
    ModelProfile,
    default_profile,
    get_profile,
    grounder_model_source,
    laptop_fallback_profile,
    list_profiles,
    profile_ids,
    resolve_grounder_model,
)


class ModelProfileTests(unittest.TestCase):
    def test_profiles_are_unique_and_serializable(self):
        ids = profile_ids()
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("indeed-ui-8b", ids)
        self.assertIn("ui-tars-1.5-7b", ids)
        self.assertIn("qwen3-vl-4b", ids)
        self.assertIn("qwen2.5-vl-7b", ids)
        self.assertIn("fara1.5-9b", ids)
        self.assertIn("generic", ids)
        for profile in list_profiles():
            self.assertIsInstance(profile, ModelProfile)
            payload = profile.to_dict()
            self.assertEqual(payload["id"], profile.id)
            self.assertIn(payload["coordinate_space"], ("0-1000", "absolute-pixels"))
            self.assertIn(payload["prompt_template"], ("computer_use", "mobile_use"))
            self.assertIsInstance(payload["serving"], list)

    def test_resolve_by_id_and_hf_model_name(self):
        self.assertEqual(get_profile("ui-tars-1.5-7b").id, "ui-tars-1.5-7b")
        self.assertEqual(get_profile("ByteDance-Seed/UI-TARS-1.5-7B").id, "ui-tars-1.5-7b")
        self.assertEqual(get_profile("Qwen/Qwen3-VL-4B-Instruct").id, "qwen3-vl-4b")
        self.assertEqual(get_profile("Qwen/Qwen2.5-VL-7B-Instruct").id, "qwen2.5-vl-7b")
        self.assertEqual(get_profile("microsoft/Fara1.5-9B").id, "fara1.5-9b")
        self.assertEqual(get_profile("IntellgenceIndeed/Indeed-UI-8B").id, "indeed-ui-8b")
        self.assertEqual(get_profile("Indeed-UI-8B").id, "indeed-ui-8b")
        self.assertEqual(get_profile("indeed_ui_8b").id, "indeed-ui-8b")

    def test_unknown_model_falls_back_to_generic(self):
        profile = get_profile("vendor/unknown-7B")
        self.assertEqual(profile.id, "generic")
        self.assertEqual(profile.family, "qwen3-vl")
        self.assertEqual(profile.coordinate_space, "0-1000")
        self.assertIsNone(profile.context_tokens)

    def test_recorded_facts(self):
        ui_tars = get_profile("ui-tars-1.5-7b")
        self.assertEqual(ui_tars.family, "ui-tars")
        self.assertEqual(ui_tars.coordinate_space, "0-1000")
        self.assertEqual(ui_tars.licence, "Apache-2.0")
        self.assertEqual(ui_tars.context_tokens, 32768)
        qwen25 = get_profile("qwen2.5-vl-7b")
        self.assertEqual(qwen25.coordinate_space, "absolute-pixels")
        self.assertEqual(qwen25.context_tokens, 32768)
        fara = get_profile("fara1.5-9b")
        self.assertEqual(fara.licence, "MIT")
        self.assertEqual(fara.context_tokens, 262144)
        qwen3 = get_profile("qwen3-vl-4b")
        self.assertEqual(qwen3.context_tokens, 262144)
        indeed = get_profile("indeed-ui-8b")
        self.assertEqual(indeed.family, "qwen3-vl")
        self.assertEqual(indeed.coordinate_space, "0-1000")
        self.assertEqual(indeed.prompt_template, "computer_use")
        self.assertEqual(indeed.licence, "not declared")
        self.assertIsNone(indeed.context_tokens)
        self.assertEqual(indeed.hf_id, "IntellgenceIndeed/Indeed-UI-8B")
        self.assertEqual(indeed.serving, ("vllm", "openai-compatible"))

    def test_default_and_laptop_fallback_profiles(self):
        self.assertEqual(DEFAULT_PROFILE_ID, "indeed-ui-8b")
        self.assertEqual(LAPTOP_FALLBACK_PROFILE_ID, "qwen3-vl-4b")
        self.assertEqual(default_profile().id, "indeed-ui-8b")
        self.assertEqual(laptop_fallback_profile().id, "qwen3-vl-4b")
        self.assertIn("Default 8B grounder", default_profile().notes)
        self.assertIn("Laptop fallback", laptop_fallback_profile().notes)
        self.assertIn("vllm", default_profile().serving)
        self.assertIn("llama.cpp", laptop_fallback_profile().serving)


class GrounderModelResolutionTests(unittest.TestCase):
    def test_default_when_no_value_or_env(self):
        self.assertEqual(GROUNDER_MODEL_ENV, "SAVVY_GROUNDER_MODEL")
        self.assertEqual(resolve_grounder_model(env={}), "indeed-ui-8b")
        self.assertEqual(resolve_grounder_model("", env={}), "indeed-ui-8b")
        self.assertEqual(resolve_grounder_model(None, env={}), "indeed-ui-8b")
        self.assertEqual(grounder_model_source(None, env={}), "default")

    def test_env_override_and_sentinels(self):
        env = {GROUNDER_MODEL_ENV: "laptop-fallback"}
        self.assertEqual(resolve_grounder_model(env=env), "qwen3-vl-4b")
        self.assertEqual(grounder_model_source(env=env), "env")
        for sentinel in ("laptop", "laptop-fallback", "fallback", "4b", "Qwen3-VL-4B"):
            self.assertEqual(resolve_grounder_model(sentinel, env={}), "qwen3-vl-4b")
        for sentinel in ("default", "8b", "indeed-ui-8b", "Indeed-UI-8B"):
            self.assertEqual(resolve_grounder_model(sentinel, env={}), "indeed-ui-8b")

    def test_cli_value_beats_env_and_custom_id_passes_through(self):
        env = {GROUNDER_MODEL_ENV: "laptop-fallback"}
        self.assertEqual(resolve_grounder_model("ui-tars-1.5-7b", env=env), "ui-tars-1.5-7b")
        self.assertEqual(grounder_model_source("ui-tars-1.5-7b", env=env), "cli")
        self.assertEqual(resolve_grounder_model("vendor/custom-7b", env={}), "vendor/custom-7b")
        self.assertEqual(resolve_grounder_model("  ", env=env), "qwen3-vl-4b")


if __name__ == "__main__":
    unittest.main()
