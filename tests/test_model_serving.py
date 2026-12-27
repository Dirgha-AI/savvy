"""Tests for expanded model profiles and serving recipes (CU-60)."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.model_profiles import (  # noqa: E402
    SERVING_RUNTIMES,
    ServingRecipe,
    get_profile,
    list_profiles,
    profile_ids,
    serving_recipe,
)


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class ExpandedProfileTests(unittest.TestCase):
    def test_new_profiles_registered(self):
        ids = profile_ids()
        for expected in ("ui-tars-1.5-7b", "ui-tars-2b-sft", "ui-tars-7b-dpo",
                         "ui-tars-72b-dpo", "doubao-1.5-ui-tars", "qwen3-vl-4b",
                         "qwen2.5-vl-7b", "fara1.5-9b", "generic"):
            self.assertIn(expected, ids)
        self.assertEqual(len(ids), len(set(ids)))

    def test_open_ui_tars_profiles_record_facts(self):
        for pid, hf_id in (
            ("ui-tars-1.5-7b", "ByteDance-Seed/UI-TARS-1.5-7B"),
            ("ui-tars-2b-sft", "ByteDance-Seed/UI-TARS-2B-SFT"),
            ("ui-tars-7b-dpo", "ByteDance-Seed/UI-TARS-7B-DPO"),
            ("ui-tars-72b-dpo", "ByteDance-Seed/UI-TARS-72B-DPO"),
        ):
            with self.subTest(pid=pid):
                profile = get_profile(pid)
                self.assertEqual(profile.id, pid)
                self.assertEqual(profile.family, "ui-tars")
                self.assertEqual(profile.coordinate_space, "0-1000")
                self.assertEqual(profile.licence, "Apache-2.0")
                self.assertEqual(profile.hf_id, hf_id)
                self.assertEqual(profile.context_tokens, 32768)
                self.assertIn("vllm", profile.serving)
                self.assertIn("hf-endpoint", profile.serving)

    def test_doubao_profile_is_hosted_only(self):
        profile = get_profile("doubao-1.5-ui-tars")
        self.assertEqual(profile.id, "doubao-1.5-ui-tars")
        self.assertEqual(profile.family, "ui-tars")
        self.assertEqual(profile.hf_id, "")
        self.assertIsNone(profile.context_tokens)
        self.assertIn("proprietary", profile.licence)
        self.assertEqual(profile.serving, ("volcengine-ark", "openai-compatible"))
        self.assertNotIn("vllm", profile.serving)

    def test_aliases_resolve_to_specific_profiles(self):
        cases = {
            "ByteDance-Seed/UI-TARS-2B-SFT": "ui-tars-2b-sft",
            "ByteDance-Seed/UI-TARS-7B-DPO": "ui-tars-7b-dpo",
            "ByteDance-Seed/UI-TARS-72B-DPO": "ui-tars-72b-dpo",
            "UI-TARS-7B": "ui-tars-7b-dpo",
            "UI-TARS-72B": "ui-tars-72b-dpo",
            "doubao-1.5-ui-tars-250328": "doubao-1.5-ui-tars",
            "Doubao-1-5-UI-TARS": "doubao-1.5-ui-tars",
            "ByteDance-Seed/UI-TARS-1.5-7B": "ui-tars-1.5-7b",
        }
        for model_id, expected in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(get_profile(model_id).id, expected)

    def test_closed_ui_tars_2_does_not_resolve_to_open_weights(self):
        self.assertEqual(get_profile("ui-tars-2").id, "generic")
        self.assertEqual(get_profile("ByteDance-Seed/UI-TARS-2").id, "generic")
        self.assertEqual(get_profile("ui-tars-2b-sft").id, "ui-tars-2b-sft")

    def test_every_profile_has_a_default_recipe(self):
        for profile in list_profiles():
            with self.subTest(profile=profile.id):
                recipe = serving_recipe(profile)
                self.assertIsInstance(recipe, ServingRecipe)
                self.assertEqual(recipe.runtime, profile.serving[0])
                payload = recipe.to_dict()
                self.assertEqual(payload["runtime"], recipe.runtime)
                self.assertIsInstance(payload["command"], list)
                self.assertIsInstance(payload["env"], dict)
                self.assertTrue(payload["notes"])


class ServingRecipeTests(unittest.TestCase):
    def test_vllm_recipe(self):
        recipe = serving_recipe(get_profile("ui-tars-1.5-7b"), "vllm")
        self.assertEqual(recipe.endpoint, "http://127.0.0.1:8000/v1")
        self.assertEqual(recipe.model, "ui-tars-1.5-7b")
        self.assertEqual(recipe.command[:3], ("vllm", "serve", "ByteDance-Seed/UI-TARS-1.5-7B"))
        self.assertIn("--served-model-name", recipe.command)
        self.assertIn("--max-model-len", recipe.command)
        self.assertEqual(recipe.command[recipe.command.index("--max-model-len") + 1], "32768")
        self.assertEqual(recipe.env, ())

    def test_indeed_ui_8b_vllm_recipe(self):
        profile = get_profile("indeed-ui-8b")
        recipe = serving_recipe(profile)
        self.assertEqual(recipe.runtime, "vllm")
        self.assertEqual(recipe.model, "indeed-ui-8b")
        self.assertEqual(recipe.command[:3], ("vllm", "serve", "./indeed-ui-8b"))
        self.assertIn("--served-model-name", recipe.command)
        self.assertEqual(recipe.command[recipe.command.index("--max-model-len") + 1], "16384")
        self.assertEqual(recipe.command[recipe.command.index("--limit-mm-per-prompt") + 1],
                         "image=1")
        self.assertIn("ModelScope", recipe.notes)
        self.assertIn("modelscope download", recipe.notes)
        for runtime in ("llama.cpp", "hf-endpoint", "volcengine-ark"):
            with self.subTest(runtime=runtime):
                with self.assertRaises(ValueError):
                    serving_recipe(profile, runtime)

    def test_llama_cpp_recipe(self):
        recipe = serving_recipe(get_profile("ui-tars-1.5-7b"), "llama.cpp")
        self.assertEqual(recipe.endpoint, "http://127.0.0.1:8080/v1")
        self.assertEqual(recipe.command[0], "llama-server")
        self.assertIn("--mmproj", recipe.command)
        self.assertEqual(recipe.command[recipe.command.index("--ctx-size") + 1], "32768")

    def test_hf_endpoint_recipe_matches_deploy_guide(self):
        recipe = serving_recipe(get_profile("ui-tars-1.5-7b"), "hf-endpoint")
        env = dict(recipe.env)
        self.assertEqual(env["CUDA_GRAPHS"], "0")
        self.assertEqual(env["PAYLOAD_LIMIT"], "8000000")
        self.assertEqual(env["MAX_INPUT_LENGTH"], "65536")
        self.assertEqual(env["MAX_BATCH_PREFILL_TOKENS"], "65536")
        self.assertEqual(env["MAX_TOTAL_TOKENS"], "65537")
        self.assertIn("text-generation-inference:3.2.1", recipe.notes)
        self.assertIn("L40S", recipe.notes)
        self.assertEqual(recipe.command, ())

    def test_openai_compatible_recipe_points_at_run(self):
        recipe = serving_recipe(get_profile("qwen3-vl-4b"), "openai-compatible")
        self.assertEqual(recipe.command[:2], ("savvy", "run"))
        self.assertIn("--base-url", recipe.command)
        self.assertIn("http://127.0.0.1:8000/v1", recipe.command)
        self.assertIn("SAVVY_API_KEY", recipe.notes)

    def test_doubao_recipe_uses_ark_endpoint_and_model(self):
        recipe = serving_recipe(get_profile("doubao-1.5-ui-tars"))
        self.assertEqual(recipe.runtime, "volcengine-ark")
        self.assertEqual(recipe.endpoint, "https://ark.cn-beijing.volces.com/api/v3")
        self.assertEqual(recipe.model, "doubao-1.5-ui-tars-250328")
        self.assertEqual(recipe.command, ())
        compat = serving_recipe(get_profile("doubao-1.5-ui-tars"), "openai-compatible")
        self.assertEqual(compat.endpoint, "https://ark.cn-beijing.volces.com/api/v3")
        self.assertIn("doubao-1.5-ui-tars-250328", compat.command)

    def test_unsupported_runtime_fails_closed(self):
        with self.assertRaises(ValueError):
            serving_recipe(get_profile("ui-tars-1.5-7b"), "volcengine-ark")
        with self.assertRaises(ValueError):
            serving_recipe(get_profile("doubao-1.5-ui-tars"), "vllm")
        with self.assertRaises(ValueError):
            serving_recipe(get_profile("generic"), "llama.cpp")
        with self.assertRaises(ValueError):
            serving_recipe(get_profile("ui-tars-1.5-7b"), "telepathy")

    def test_runtime_list_covers_every_profile(self):
        for profile in list_profiles():
            for runtime in profile.serving:
                with self.subTest(profile=profile.id, runtime=runtime):
                    self.assertIn(runtime, SERVING_RUNTIMES)
                    self.assertEqual(serving_recipe(profile, runtime).runtime, runtime)


class ModelsServeCliTests(unittest.TestCase):
    def test_serve_json_default_runtime(self):
        code, out, _err = run_cli(native_cli.cmd_models, ["serve", "ui-tars-1.5-7b", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["runtime"], "vllm")
        self.assertEqual(payload["resolved"], "ui-tars-1.5-7b")
        self.assertEqual(payload["command"][0], "vllm")
        self.assertEqual(payload["endpoint"], "http://127.0.0.1:8000/v1")

    def test_serve_text_output(self):
        code, out, _err = run_cli(native_cli.cmd_models,
                                  ["serve", "ui-tars-1.5-7b", "--runtime", "llama.cpp"])
        self.assertEqual(code, 0)
        self.assertIn("runtime: llama.cpp", out)
        self.assertIn("endpoint: http://127.0.0.1:8080/v1", out)
        self.assertIn("command: llama-server -m ui-tars-1.5-7b.gguf", out)

    def test_serve_hf_endpoint_prints_env(self):
        code, out, _err = run_cli(native_cli.cmd_models,
                                  ["serve", "ui-tars-1.5-7b", "--runtime", "hf-endpoint"])
        self.assertEqual(code, 0)
        self.assertIn("env: CUDA_GRAPHS=0", out)
        self.assertIn("env: PAYLOAD_LIMIT=8000000", out)

    def test_serve_doubao_defaults_to_ark(self):
        code, out, _err = run_cli(native_cli.cmd_models,
                                  ["serve", "doubao-1.5-ui-tars-250328", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["runtime"], "volcengine-ark")
        self.assertEqual(payload["resolved"], "doubao-1.5-ui-tars")
        self.assertEqual(payload["model"], "doubao-1.5-ui-tars-250328")

    def test_serve_rejects_unsupported_runtime(self):
        code, _out, err = run_cli(native_cli.cmd_models,
                                  ["serve", "ui-tars-1.5-7b", "--runtime", "volcengine-ark"])
        self.assertEqual(code, 2)
        self.assertIn("not available", err)

    def test_serve_and_show_indeed_ui_8b(self):
        code, out, _err = run_cli(native_cli.cmd_models, ["serve", "indeed-ui-8b", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["resolved"], "indeed-ui-8b")
        self.assertEqual(payload["runtime"], "vllm")
        self.assertEqual(payload["command"][0], "vllm")
        code, out, _err = run_cli(native_cli.cmd_models,
                                  ["show", "IntellgenceIndeed/Indeed-UI-8B", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["resolved"], "indeed-ui-8b")
        self.assertEqual(payload["licence"], "not declared")

    def test_models_list_includes_new_profiles(self):
        code, out, _err = run_cli(native_cli.cmd_models, ["list", "--json"])
        self.assertEqual(code, 0)
        ids = [p["id"] for p in json.loads(out)["profiles"]]
        self.assertIn("ui-tars-72b-dpo", ids)
        self.assertIn("doubao-1.5-ui-tars", ids)
        code, out, _err = run_cli(native_cli.cmd_models, ["show", "ui-tars-7b-dpo"])
        self.assertEqual(code, 0)
        self.assertIn("hf_id: ByteDance-Seed/UI-TARS-7B-DPO", out)


if __name__ == "__main__":
    unittest.main()
