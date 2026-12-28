from __future__ import annotations

import json

import pytest

from twinsight.gate import integrity
from twinsight.runner.client import (DEFAULT_MAX_TOKENS, FREE_TIER_KEYS, PRESETS,
                                     TIERS, BudgetExceeded, Runner, error_record,
                                     manifest, resolve_api_key,
                                     resolve_tiers, stratified_limit, tier_for_model)


class Flaky:
    """Raises a given number of times, then returns a canned completion."""

    def __init__(self, failures: int, error: Exception, payload: dict | None = None):
        self.failures = failures
        self.error = error
        self.payload = payload or _payload()
        self.calls = 0
        self.bodies: list[dict] = []
        self.chat = self

    @property
    def completions(self):
        return self

    def create(self, **body):
        self.calls += 1
        self.bodies.append(body)
        if self.calls <= self.failures:
            raise self.error
        return _Model(self.payload)


class _Model:
    def __init__(self, payload: dict):
        self._payload = payload

    def model_dump(self) -> dict:
        return self._payload


def _payload(answer="yes", model="anthropic/claude-sonnet-5.5",
             usage=None, content=None) -> dict:
    return {
        "model": model,
        "provider": "Amazon Bedrock",
        "choices": [{"message": {"content": content if content is not None
                                 else json.dumps({"answer": answer})},
                     "finish_reason": "stop"}],
        "usage": usage if usage is not None else {"prompt_tokens": 1800,
                                                  "completion_tokens": 20},
    }


TASK = {"id": "t1", "image": "x.png", "instruction": "Is it enabled?",
        "image_size": [1280, 720], "ask": "Continue"}


@pytest.fixture()
def task(tmp_path):
    p = tmp_path / "x.png"
    p.write_bytes(b"\x89PNG fake")
    return dict(TASK, image=str(p))


def _runner(tmp_path, fake, **kw):
    kw.setdefault("retry_sleep", 0)
    return Runner(tmp_path / "cache", api_key="test", client_factory=lambda: fake,
                  **kw)


def test_recovers_from_transient_429(tmp_path, task):
    fake = Flaky(2, Exception("429 rate limited"))
    r = _runner(tmp_path, fake)
    rec = r.ask(TIERS["frontier_anthropic"], task)
    assert rec["pred"] == "yes"
    assert fake.calls == 3


def test_gives_up_after_retries_and_says_so(tmp_path, task):
    fake = Flaky(99, Exception("502 bad gateway"))
    r = _runner(tmp_path, fake, retries=3)
    with pytest.raises(RuntimeError, match="failed after 3 attempts"):
        r.ask(TIERS["frontier_anthropic"], task)


def test_malformed_json_is_a_category_not_a_crash(tmp_path, task):
    fake = Flaky(0, Exception(), _payload(content="<<<not json at all>>>"))
    rec = _runner(tmp_path, fake).ask(TIERS["frontier_anthropic"], task)
    assert rec["pred"] == "unparseable"


def test_substituted_model_is_recorded_and_fails_the_gate(tmp_path, task):
    fake = Flaky(0, Exception(), _payload(model="anthropic/claude-haiku-5.5"))
    rec = _runner(tmp_path, fake).ask(TIERS["frontier_anthropic"], task)
    assert rec["served_model"] == "anthropic/claude-haiku-5.5"
    assert integrity([rec])["served_drift"] == 1


def test_routing_suffix_is_not_drift(tmp_path, task):
    fake = Flaky(0, Exception(), _payload(model="anthropic/claude-sonnet-5.5:free"))
    rec = _runner(tmp_path, fake).ask(TIERS["frontier_anthropic"], task)
    assert integrity([rec])["served_drift"] == 0


def test_budget_stops_before_the_call_and_keeps_cache(tmp_path, task):
    fake = Flaky(0, Exception(), _payload(usage={"prompt_tokens": 900_000,
                                                 "completion_tokens": 1000}))
    r = _runner(tmp_path, fake, max_usd=0.5)
    r.ask(TIERS["frontier_anthropic"], task)          # ~$1.81, over budget
    assert r.estimated_usd > 0.5
    # A cached result stays free (CLI contract); only a new call is blocked.
    assert r.ask(TIERS["frontier_anthropic"], task)["cached"] is True
    other = tmp_path / "y.png"
    other.write_bytes(b"different-image-bytes")
    with pytest.raises(BudgetExceeded):
        r.ask(TIERS["frontier_anthropic"], dict(task, id="t2", image=str(other)))
    assert len(list((tmp_path / "cache").glob("*.json"))) == 1


def test_cache_prevents_a_second_paid_call(tmp_path, task):
    fake = Flaky(0, Exception())
    r = _runner(tmp_path, fake)
    first = r.ask(TIERS["frontier_anthropic"], task)
    second = r.ask(TIERS["frontier_anthropic"], task)
    assert fake.calls == 1
    assert second["cached"] is True
    assert first["pred"] == second["pred"]


def test_zero_usage_is_treated_as_missing(tmp_path, task):
    fake = Flaky(0, Exception(), _payload(usage={}))
    rec = _runner(tmp_path, fake).ask(TIERS["frontier_anthropic"], task)
    assert integrity([rec])["missing_usage"] == 1


def test_a_fatal_error_is_not_retried(tmp_path, task):
    """A bad key will not fix itself: one call, then fail."""
    fake = Flaky(99, Exception("401 invalid api key"))
    r = _runner(tmp_path, fake, retries=3)
    with pytest.raises(RuntimeError, match="failed after 1 attempt"):
        r.ask(TIERS["frontier_anthropic"], task)
    assert fake.calls == 1


def test_no_sleep_after_the_final_attempt(tmp_path, task, monkeypatch):
    import twinsight.runner.client as client_mod
    slept: list[float] = []
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: slept.append(s))
    fake = Flaky(99, Exception("503 service unavailable"))
    r = Runner(tmp_path / "cache", api_key="test", client_factory=lambda: fake,
               retries=3, retry_sleep=1.0)
    with pytest.raises(RuntimeError, match="failed after 3 attempts"):
        r.ask(TIERS["frontier_anthropic"], task)
    assert fake.calls == 3
    assert slept == [1.0, 2.0]


def test_default_max_tokens_is_1024_not_the_truncating_300(tmp_path, task):
    fake = Flaky(0, Exception())
    rec = _runner(tmp_path, fake).ask(TIERS["frontier_anthropic"], task)
    assert DEFAULT_MAX_TOKENS == 1024
    assert fake.bodies[0]["max_tokens"] == 1024
    assert rec["max_tokens"] == 1024
    assert rec["attempts"] == 1


def test_max_tokens_is_configurable_and_part_of_the_cache_key(tmp_path, task):
    fake = Flaky(0, Exception())
    small = _runner(tmp_path, fake, max_tokens=300)
    assert small.ask(TIERS["frontier_anthropic"], task)["max_tokens"] == 300
    # Same budget: served from cache, no second call.
    assert _runner(tmp_path, fake, max_tokens=300).ask(
        TIERS["frontier_anthropic"], task)["cached"] is True
    assert fake.calls == 1
    # A larger budget is a different request: the 300-token result (possibly
    # truncated mid-JSON) must never be reused for it.
    big = _runner(tmp_path, fake, max_tokens=1024)
    rec = big.ask(TIERS["frontier_anthropic"], task)
    assert rec["cached"] is False
    assert rec["max_tokens"] == 1024
    assert fake.calls == 2
    assert [b["max_tokens"] for b in fake.bodies] == [300, 1024]


def test_attempts_are_recorded_through_retries(tmp_path, task):
    fake = Flaky(2, Exception("429 rate limited"))
    rec = _runner(tmp_path, fake).ask(TIERS["frontier_anthropic"], task)
    assert rec["attempts"] == 3


@pytest.mark.parametrize("kw", [{"max_tokens": 0}, {"max_tokens": -5},
                                {"retries": 0}, {"retries": -1},
                                {"retry_sleep": -0.1}])
def test_invalid_runner_budgets_are_rejected(tmp_path, kw):
    with pytest.raises(ValueError):
        _runner(tmp_path, Flaky(0, Exception()), **kw)


def test_free_vlm_tiers_are_pinned_zero_priced_and_preset_addressable():
    assert set(FREE_TIER_KEYS) == {
        "free_nemotron_3_5_super_vl", "free_gemma_4_31b_it",
        "free_gemma_4_26b_a4b_it"}
    assert PRESETS["free-vlm"] == FREE_TIER_KEYS
    expected_models = {
        "nvidia/nemotron-3.5-super-vl:free",
        "google/gemma-4-31b-it:free",
        "google/gemma-4-26b-a4b-it:free",
    }
    tiers = resolve_tiers(preset="free-vlm")
    assert {t.model for t in tiers} == expected_models
    for tier in tiers:
        assert tier.model.endswith(":free")
        assert tier.provider_slug  # pinned, never silently unpinned
        assert tier.supports_temperature
    assert resolve_tiers(preset="free") == tiers


def test_free_tier_sends_its_provider_pin(tmp_path, task):
    fake = Flaky(0, Exception())
    rec = _runner(tmp_path, fake).ask(TIERS["free_gemma_4_31b_it"], task)
    provider = fake.bodies[0]["extra_body"]["provider"]
    assert provider == {"only": ["google-ai-studio"], "allow_fallbacks": False,
                        "sort": "price"}
    assert rec["provider_pin"] == "google-ai-studio"
    assert rec["requested_model"] == "google/gemma-4-31b-it:free"


def test_custom_model_is_unpinned_and_sends_no_provider_or_temperature(tmp_path, task):
    tier = tier_for_model("acme/custom-vl-1")
    assert tier.key == "acme_custom_vl_1"
    assert tier.provider_slug == ""
    assert tier.supports_temperature is False
    fake = Flaky(0, Exception())
    rec = _runner(tmp_path, fake).ask(tier, task)
    assert "extra_body" not in fake.bodies[0]
    assert "temperature" not in fake.bodies[0]
    assert "seed" not in fake.bodies[0]
    assert rec["provider_pin"] is None
    assert rec["requested_model"] == "acme/custom-vl-1"


def test_known_model_id_resolves_to_its_pinned_tier():
    tier = tier_for_model("nvidia/nemotron-3.5-super-vl:free")
    assert tier.key == "free_nemotron_3_5_super_vl"
    assert tier.provider_slug == "nvidia"


def test_resolve_tiers_models_preset_tiers_and_default():
    by_models = resolve_tiers(models=["google/gemma-4-31b-it:free", "acme/x-1,acme/y-2"])
    assert [t.key for t in by_models] == [
        "free_gemma_4_31b_it", "acme_x_1", "acme_y_2"]
    by_tiers = resolve_tiers(tiers=["free_nemotron_3_5_super_vl"])
    assert [t.model for t in by_tiers] == ["nvidia/nemotron-3.5-super-vl:free"]
    default = resolve_tiers()
    assert [t.model for t in default] == [
        "anthropic/claude-sonnet-5.5", "openai/gpt-6.2-sol",
        "google/gemini-3.8-flash", "qwen/qwen3-vl-235b-a22b-instruct",
        "bytedance/ui-tars-1.5-7b"]  # free tiers are opt-in, never in a bare default
    assert resolve_tiers(models=["acme/x-1", "acme/x-1"]) == resolve_tiers(
        models=["acme/x-1"])  # deduped


def test_resolve_tiers_rejects_unknown_names():
    with pytest.raises(ValueError, match="unknown tier"):
        resolve_tiers(tiers=["nope"])
    with pytest.raises(ValueError, match="unknown preset"):
        resolve_tiers(preset="nope")


def _roster():
    tasks = []
    for prop in ("alpha", "beta"):
        for n in range(4):
            for variant in ("base", "twin"):
                tasks.append({"id": f"{prop}-{n}-{variant}", "pair_id": f"{prop}-{n}",
                              "property": prop, "variant": variant})
    return tasks


def test_stratified_limit_keeps_pairs_stratifies_and_is_deterministic():
    tasks = _roster()
    picked = stratified_limit(tasks, 1, seed=7)
    assert len(picked) == 4  # 1 pair/property x 2 properties x 2 frames
    for prop in ("alpha", "beta"):
        pairs = {t["pair_id"] for t in picked if t["property"] == prop}
        assert len(pairs) == 1
        variants = {t["variant"] for t in picked if t["pair_id"] in pairs}
        assert variants == {"base", "twin"}  # a pair is never split
    assert [t["id"] for t in stratified_limit(tasks, 1, seed=7)] == [
        t["id"] for t in picked]
    assert [t["id"] for t in picked] == [
        t["id"] for t in tasks if t in picked]  # input order preserved
    widened = stratified_limit(tasks, 2, seed=7)
    assert {t["pair_id"] for t in picked} <= {t["pair_id"] for t in widened}


def test_stratified_limit_edges():
    tasks = _roster()
    assert stratified_limit(tasks, None) == tasks
    assert stratified_limit(tasks, 0) == []
    assert stratified_limit(tasks, 99) == tasks
    with pytest.raises(ValueError, match="limit"):
        stratified_limit(tasks, -1)


def test_error_record_is_scored_unparseable_and_keeps_the_reason(task):
    rec = error_record(TIERS["free_nemotron_3_5_super_vl"], task,
                       RuntimeError("429 rate limit exceeded"))
    assert rec["pred"] == "unparseable"
    assert rec["finish_reason"] == "error"
    assert rec["served_model"] is None
    assert rec["provider_pin"] == "nvidia"
    assert "429" in rec["error"]
    assert integrity([{**rec, "engine": "free_nemotron_3_5_super_vl"}])["error_rate"] == 1.0


def test_records_and_manifest_never_contain_the_api_key(tmp_path, task):
    secret = "testsecret-" + "do-not-leak-value"
    fake = Flaky(0, Exception())
    runner = Runner(tmp_path / "cache", api_key=secret,
                    client_factory=lambda: fake, retry_sleep=0)
    rec = runner.ask(TIERS["free_nemotron_3_5_super_vl"], task)
    man = manifest({}, ["free_nemotron_3_5_super_vl"], 1,
                   [TIERS["free_nemotron_3_5_super_vl"]], 0.0, False,
                   max_tokens=1024, preset="free-vlm")
    assert secret not in json.dumps(rec)
    assert secret not in json.dumps(man)
    assert man["max_tokens"] == 1024
    assert man["preset"] == "free-vlm"
    assert man["tiers"][0]["provider"] == "nvidia"


def test_api_key_resolution_is_explicit_or_env_only(tmp_path, monkeypatch):
    # The runner reads a key from the caller or OPENROUTER_API_KEY only. It must
    # never fall back to a local credential store (OpenCode auth.json / opencode.db).
    home = tmp_path / "home"
    (home / ".local" / "share" / "opencode").mkdir(parents=True)
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / ".local" / "share" / "opencode" / "auth.json").write_text(
        json.dumps({"openrouter": {"type": "api", "key": "authfile-test-key"}}))
    (home / ".config" / "opencode" / "auth.json").write_text(
        json.dumps({"openrouter": {"type": "api", "key": "config-test-key"}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert resolve_api_key("explicit", environ={"OPENROUTER_API_KEY": "env"}) == "explicit"
    assert resolve_api_key(environ={"OPENROUTER_API_KEY": " env-key "}) == "env-key"
    assert resolve_api_key(environ={}) is None
    assert resolve_api_key() is None


def test_runner_has_no_local_credential_store_fallback():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "src" / "twinsight" / "runner"
              / "client.py").read_text(encoding="utf-8")
    for needle in ("opencode", "auth.json", "sqlite3", "key_from_auth_file"):
        assert needle not in source.lower(), needle


def test_cli_run_rejects_unknown_tier_without_creating_a_run(tmp_path):
    from twinsight.__main__ import main
    name = "cli-reject-test"
    rc = main(["run", "--tiers", "no-such-tier", "--run-name", name])
    assert rc == 2
    import pathlib
    assert not pathlib.Path("runs", name).exists()


def test_cli_run_rejects_non_positive_max_tokens(tmp_path):
    from twinsight.__main__ import main
    assert main(["run", "--max-tokens", "0", "--run-name", "cli-reject-test"]) == 2
