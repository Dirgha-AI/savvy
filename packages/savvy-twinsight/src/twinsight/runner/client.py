from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .prompts import build_prompt, parse_answer

API_BASE = "https://openrouter.ai/api/v1"


@dataclass(frozen=True)
class Tier:
    key: str
    model: str
    provider_tag: str
    provider_slug: str
    supports_temperature: bool
    note: str

    @property
    def label(self) -> str:
        return f"{self.model} @ {self.provider_tag}" if self.provider_slug else self.model


# Verified against openrouter /models/<id>/endpoints on 2026-12-02; the three
# free tiers re-verified on 2026-12-06 (sole endpoint each, temperature/seed/
# max_tokens supported), so they can be provider-pinned like the paid tiers.
TIERS: dict[str, Tier] = {
    t.key: t
    for t in (
        Tier("frontier_anthropic", "anthropic/claude-sonnet-5.5", "anthropic",
             "anthropic", False, "no temperature param on this endpoint"),
        Tier("frontier_openai", "openai/gpt-6.2-sol", "openai",
             "openai", False, "seed supported, temperature is not"),
        Tier("fast_google", "google/gemini-3.8-flash", "google-vertex/global",
             "google-vertex", True, "cheapest with deterministic seed"),
        Tier("open_weight", "qwen/qwen3-vl-235b-a22b-instruct", "deepinfra/fp8",
             "deepinfra", True, "open weights, fp8"),
        Tier("gui_specialist", "bytedance/ui-tars-1.5-7b", "parasail/bf16",
             "parasail", True, "purpose-built GUI grounding model"),
        Tier("free_nemotron_3_5_super_vl", "nvidia/nemotron-3.5-super-vl:free",
             "nvidia", "nvidia", True, "free tier, sole endpoint at verification"),
        Tier("free_gemma_4_31b_it", "google/gemma-4-31b-it:free",
             "google-ai-studio", "google-ai-studio", True,
             "free tier, sole endpoint at verification"),
        Tier("free_gemma_4_26b_a4b_it", "google/gemma-4-26b-a4b-it:free",
             "google-ai-studio", "google-ai-studio", True,
             "free tier, sole endpoint at verification"),
    )
}

# The default run keeps its historical paid-tier selection; free VLMs are
# opt-in via --preset free-vlm / --tiers / --models so a bare `run` never
# silently widens a paid sweep.
DEFAULT_TIER_KEYS: tuple[str, ...] = (
    "frontier_anthropic", "frontier_openai", "fast_google", "open_weight",
    "gui_specialist",
)
FREE_TIER_KEYS: tuple[str, ...] = (
    "free_nemotron_3_5_super_vl", "free_gemma_4_31b_it", "free_gemma_4_26b_a4b_it",
)
PRESETS: dict[str, tuple[str, ...]] = {
    "free-vlm": FREE_TIER_KEYS,
    "free": FREE_TIER_KEYS,
}

# 300 (the previous hard-coded value) truncated reasoning models mid-JSON:
# a `length` finish with an unparseable fragment. 1024 leaves ample room for
# the one-field JSON answer while bounding free-tier latency/cost.
DEFAULT_MAX_TOKENS = 1024


# USD per 1M tokens (prompt, completion), read from the live catalog 2026-12-02.
PRICING = {
    "anthropic/claude-sonnet-5.5": (2.0, 10.0),
    "openai/gpt-6.2-sol": (2.0, 10.0),
    "google/gemini-3.8-flash": (0.825, 4.125),
    "qwen/qwen3-vl-235b-a22b-instruct": (0.21, 1.90),
    "bytedance/ui-tars-1.5-7b": (0.10, 0.20),
    "nvidia/nemotron-3.5-super-vl:free": (0.0, 0.0),
    "google/gemma-4-31b-it:free": (0.0, 0.0),
    "google/gemma-4-26b-a4b-it:free": (0.0, 0.0),
}


def call_cost(model: str, usage: dict | None) -> float:
    if not usage:
        return 0.0
    pin, pout = PRICING.get(model, (0.0, 0.0))
    return (usage.get("prompt_tokens", 0) * pin
            + usage.get("completion_tokens", 0) * pout) / 1_000_000


def slugify_model(model: str) -> str:
    """Stable tier key for an arbitrary OpenRouter model ID."""
    return "".join(ch if ch.isalnum() else "_" for ch in model.lower()).strip("_")


def tier_for_model(model: str) -> Tier:
    """Known models keep their verified pin; unknown/custom models run unpinned.

    An unpinned custom tier sends no provider block and no temperature/seed
    (both are endpoint-specific and a wrong guess is a hard 400), but records
    the serving provider per call, so drift stays auditable after the fact.
    """
    known = next((t for t in TIERS.values() if t.model == model), None)
    if known is not None:
        return known
    return Tier(slugify_model(model), model, "unpinned", "", False,
                "custom model via --models; provider unpinned, serving provider recorded")


def resolve_tiers(models: list[str] | None = None, preset: str | None = None,
                  tiers: list[str] | None = None) -> list[Tier]:
    """Selection precedence: explicit --models, then --preset, then --tiers,
    then the historical default tiers. Unknown names fail loudly."""
    selected: list[Tier] = []
    if models:
        expanded: list[str] = []
        for token in models:
            expanded += [m.strip() for m in token.split(",") if m.strip()]
        selected = [tier_for_model(m) for m in expanded]
    elif preset:
        keys = PRESETS.get(preset)
        if keys is None:
            raise ValueError(f"unknown preset {preset!r}; available: {sorted(PRESETS)}")
        selected = [TIERS[k] for k in keys]
    elif tiers:
        unknown = [k for k in tiers if k not in TIERS]
        if unknown:
            raise ValueError(f"unknown tier(s) {unknown}; available: {sorted(TIERS)}")
        selected = [TIERS[k] for k in tiers]
    else:
        selected = [TIERS[k] for k in DEFAULT_TIER_KEYS]
    seen: set[str] = set()
    unique: list[Tier] = []
    for tier in selected:
        if tier.key not in seen:
            seen.add(tier.key)
            unique.append(tier)
    return unique


def stratified_limit(tasks: list[dict], limit: int | None, seed: int = 7) -> list[dict]:
    """Select ``limit`` pairs per property (both frames always kept together).

    Deterministic for a given seed (properties visited in sorted order, pair
    IDs shuffled with one seeded RNG). Selection is prefix-stable: widening
    ``limit`` under the same seed only adds pairs, so a smoke run's cached
    calls stay valid for the larger run. Input order is preserved in the
    output. ``limit=None`` selects everything; oversize limits cap at the
    pairs a property actually has.
    """
    if limit is None:
        return list(tasks)
    if limit < 0:
        raise ValueError(f"limit must be >= 0 or None, got {limit}")
    if limit == 0:
        return []
    by_property: dict[str, set[str]] = {}
    for task in tasks:
        by_property.setdefault(task["property"], set()).add(task["pair_id"])
    rng = random.Random(seed)
    selected: set[str] = set()
    for prop in sorted(by_property):
        pair_ids = sorted(by_property[prop])
        rng.shuffle(pair_ids)
        selected.update(pair_ids[:limit])
    return [t for t in tasks if t["pair_id"] in selected]


def resolve_api_key(api_key: str | None = None, *, environ=None) -> str | None:
    """Explicit key, else ``$OPENROUTER_API_KEY``. Nothing else is read.

    The runner never reads local credential stores: a key comes from the caller
    or the process environment only. The key is returned to the caller only: it
    is never logged, recorded in a prediction/manifest, or included in an
    exception message here.
    """
    if api_key:
        return api_key
    env = os.environ if environ is None else environ
    env_key = (env.get("OPENROUTER_API_KEY") or "").strip()
    return env_key or None


def error_record(tier: Tier, task: dict, exc: Exception,
                 max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    """A failed call as a first-class record (never a silent skip): the task
    is scored unparseable, the error carries ``finish_reason: error`` for the
    integrity gate, and ``error`` keeps the provider's reason for audit."""
    return {
        "task_id": task["id"],
        "tier": tier.key,
        "requested_model": tier.model,
        "provider_pin": tier.provider_slug or None,
        "served_model": None,
        "served_provider": None,
        "raw": "",
        "pred": "unparseable",
        "usage": None,
        "latency_ms": 0,
        "finish_reason": "error",
        "cached": False,
        "error": str(exc),
        "max_tokens": max_tokens,
        "attempts": None,
    }


class BudgetExceeded(RuntimeError):
    pass


_RETRYABLE_NAMES = {"APIConnectionError", "APITimeoutError", "RateLimitError",
                    "InternalServerError", "ServiceUnavailableError"}
_RETRYABLE_TEXT = ("429", "rate limit", "timeout", "timed out", "connection",
                   "500", "502", "503", "504")


def _retryable(exc: Exception) -> bool:
    """True for failures a retry can fix. A bad key, a bad request or a rejected
    model fails at once instead of spending the budget three times over."""
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if isinstance(status, int):
        return status in {408, 409, 425, 429} or status >= 500
    if type(exc).__name__ in _RETRYABLE_NAMES:
        return True
    text = str(exc).lower()
    return any(token in text for token in _RETRYABLE_TEXT)


def _cache_key(tier: Tier, prompt: str, image_bytes: bytes,
               max_tokens: int = DEFAULT_MAX_TOKENS) -> str:
    # max_tokens and the provider pin are part of the request identity:
    # re-running at a larger budget must not serve a result truncated at 300.
    h = hashlib.sha256()
    h.update(tier.label.encode())
    h.update(tier.provider_slug.encode())
    h.update(str(max_tokens).encode())
    h.update(prompt.encode())
    h.update(image_bytes)
    return h.hexdigest()[:32]


class Runner:
    """OpenRouter runner with provider pinning, disk cache and honest provenance.

    Every call records which provider actually served it: an unpinned slug can
    silently change weights mid-sweep, which would invalidate the comparison.
    """

    def __init__(self, cache_dir: Path, api_key: str | None = None,
                 timeout: float = 90.0, retries: int = 3, max_usd: float | None = None,
                 client_factory=None, retry_sleep: float = 1.5,
                 dataset_dir: Path | None = None,
                 max_tokens: int = DEFAULT_MAX_TOKENS):
        if retries < 1:
            raise ValueError(f"retries must be >= 1, got {retries}")
        if max_tokens <= 0:
            raise ValueError(f"max_tokens must be > 0, got {max_tokens}")
        if retry_sleep < 0:
            raise ValueError(f"retry_sleep must be >= 0, got {retry_sleep}")
        self.dataset_dir = Path(dataset_dir) if dataset_dir else None
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.api_key = resolve_api_key(api_key)
        self.timeout = timeout
        self.retries = retries
        self.max_usd = max_usd
        self.client_factory = client_factory
        self.retry_sleep = retry_sleep
        self.max_tokens = max_tokens
        self.spent_usd = 0.0
        self.calls = 0

    def _client(self):
        """Injection point: tests replace this with a fake that raises 429, returns
        malformed JSON or substitutes the served model."""
        if self.client_factory is not None:
            return self.client_factory()
        from openai import OpenAI

        return OpenAI(base_url=API_BASE, api_key=self.api_key, timeout=self.timeout)

    @property
    def estimated_usd(self) -> float:
        return round(self.spent_usd, 4)

    def available(self) -> bool:
        return bool(self.api_key)

    def _post(self, tier: Tier, prompt: str, b64: str) -> tuple[dict, int]:
        client = self._client()
        body = {
            "model": tier.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }],
            "max_tokens": self.max_tokens,
        }
        if tier.provider_slug:
            body["extra_body"] = {
                "provider": {
                    "only": [tier.provider_slug],
                    "allow_fallbacks": False,
                    "sort": "price",
                },
            }
        if tier.supports_temperature:
            body["temperature"] = 0
            body["seed"] = 7
        last = None
        attempts = 0
        for attempt in range(self.retries):
            attempts = attempt + 1
            try:
                return client.chat.completions.create(**body).model_dump(), attempts
            except Exception as exc:  # noqa: BLE001 - re-raised below with the tier
                last = exc
                if not _retryable(exc) or attempt == self.retries - 1:
                    break
                if self.retry_sleep:
                    time.sleep(self.retry_sleep * (attempt + 1))
        raise RuntimeError(f"{tier.model} failed after {attempts} "
                           f"attempt{'s' if attempts != 1 else ''}: {last}")

    def ask(self, tier: Tier, task: dict) -> dict:
        image_path = Path(task["image"])
        if not image_path.is_absolute():
            image_path = (self.dataset_dir or Path.cwd()) / image_path
        image = image_path.read_bytes()
        prompt = build_prompt(task)
        key = _cache_key(tier, prompt, image, self.max_tokens)
        cached = self.cache_dir / f"{key}.json"
        if cached.exists():
            rec = json.loads(cached.read_text())
            rec["cached"] = True
            return rec
        if self.max_usd is not None and self.spent_usd >= self.max_usd:
            raise BudgetExceeded(
                f"budget of ${self.max_usd:.2f} reached after ${self.spent_usd:.2f} "
                f"and {self.calls} calls; cached results are kept, raise --max-usd to continue")

        started = time.time()
        b64 = base64.b64encode(image).decode()
        payload, attempts = self._post(tier, prompt, b64)
        latency = int((time.time() - started) * 1000)
        usage = payload.get("usage")
        self.spent_usd += call_cost(tier.model, usage)
        self.calls += 1
        choice = (payload.get("choices") or [{}])[0]
        raw = (choice.get("message") or {}).get("content") or ""
        rec = {
            "task_id": task["id"],
            "tier": tier.key,
            "requested_model": tier.model,
            "provider_pin": tier.provider_slug or None,
            "served_model": payload.get("model"),
            "served_provider": payload.get("provider"),
            "raw": raw,
            "pred": parse_answer(raw, task.get("answer_type")),
            "usage": usage,
            "latency_ms": latency,
            "finish_reason": choice.get("finish_reason"),
            "cached": False,
            "max_tokens": self.max_tokens,
            "attempts": attempts,
        }
        cached.write_text(json.dumps(rec, indent=2))
        return rec


class Synthetic:
    """Offline stand-in used only to exercise the pipeline. Never reported as a
    model result: the report marks any synthetic run as SYNTHETIC."""

    name = "synthetic"

    def __init__(self, behaviour: str):
        self.behaviour = behaviour

    def _rng(self, task: dict) -> float:
        h = hashlib.sha256(f"{task['id']}".encode()).hexdigest()
        return int(h[:8], 16) / 0xFFFFFFFF

    def ask(self, tier, task: dict) -> dict:
        gt = task["ground_truth"]
        prop = task["property"]
        r = self._rng(task)
        v = task["variant"]
        pred = gt

        if self.behaviour == "prior_biased":
            if task["answer_type"] == "binary":
                pred = "yes" if gt == "no" else ("no" if r > 0.85 else gt)
            elif task["answer_type"] == "count" and v == "twin":
                pred = str(max(0, int(gt) - 2))
        elif self.behaviour == "blind":
            pred = {"binary": "yes" if r < 0.5 else "no",
                    "count": str(5 + int(r * 4)),
                    "label": "unable"}[task["answer_type"]]
        else:  # grounded
            if v == "twin" and r < 0.45:
                pred = {"affordance_state": "yes", "modal_occlusion": "yes",
                        "scroll_dependence": "yes"}.get(prop, pred)
            if v == "base" and r > 0.93:
                pred = "unparseable"

        return {"task_id": task["id"], "tier": getattr(tier, "key", "synthetic"),
                "pred": pred, "raw": json.dumps({"answer": pred}),
                "served_model": None, "served_provider": None, "usage": None,
                "latency_ms": 0, "finish_reason": "synthetic", "cached": False}


def manifest(meta: dict, engines: list[str], n_tasks: int, tiers: list, spent: float,
             synthetic: bool, *, max_tokens: int | None = None,
             selection: dict | None = None, preset: str | None = None) -> dict:
    """Everything needed to reproduce or audit a run without reading the code."""
    import platform

    from .. import __version__

    return {
        "schema": "twinsight.run/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "twinsight_version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "dataset": {"name": meta.get("name"), "digest": meta.get("digest"),
                    "n_pairs": meta.get("n_pairs"), "n_images": meta.get("n_images")},
        "n_tasks": n_tasks,
        "engines": engines,
        "synthetic": synthetic,
        "preset": preset,
        "max_tokens": max_tokens,
        "selection": selection,
        "tiers": [{"key": t.key, "model": t.model,
                   "provider": t.provider_slug or None,
                   "temperature": 0 if t.supports_temperature else None,
                   "note": t.note} for t in tiers],
        "estimated_usd": round(spent, 4),
    }


def dump_tiers() -> str:
    return json.dumps({k: asdict(v) for k, v in TIERS.items()}, indent=2)
