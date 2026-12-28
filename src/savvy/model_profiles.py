"""Model profiles: coordinate space, prompt template, context and serving notes.

One place to look up how a model family expects to be prompted and parsed.
Profiles are static metadata (no network, no model import); :func:`get_profile`
resolves a model id to the closest profile and falls back to a generic
0-1000 JSON profile for unknown ids.

Sources for the recorded facts (checked 2026-12-27):

* UI-TARS-1.5-7B: model card (Apache-2.0, 0-1000 relative coordinates,
  ``click(start_box='<|box_start|>(x,y)<|box_end|>')``); UI-TARS paper
  arXiv:2501.12326 section 4.1 (32k sequence length example); deployment guide
  configures a 65536-token HF endpoint input length.
* UI-TARS-2B-SFT, UI-TARS-7B-DPO, UI-TARS-72B-DPO: model cards (Apache-2.0,
  Qwen2-VL backbone, same action space; the cards do not state a context
  length, the paper's 32k example is used).
* Doubao-1.5-UI-TARS: closed hosted model on VolcEngine Ark; the UI-TARS
  Desktop quick start configures base URL ``https://ark.cn-beijing.volces.com/api/v3``
  and model ``doubao-1.5-ui-tars-250328``.
* Qwen3-VL-4B-Instruct: model card (Apache-2.0, native 256K context,
  expandable to 1M; 0-1000 ``point_2d`` JSON grounding).
* Indeed-UI-8B: ModelScope model card ``IntellgenceIndeed/Indeed-UI-8B``
  (Qwen3-VL-8B backbone, 0-1000 ``point_2d`` JSON grounding; the card declares
  no licence and no context length; the Hugging Face copy is unavailable).
* Qwen2.5-VL-7B-Instruct: model card (Apache-2.0, config.json context 32,768;
  absolute-pixel coordinates in the model input frame).
* Fara1.5-9B: model card (MIT, 262,144-token context; ``<tool_call>``
  ``computer_use`` JSON on the 0-1000 display space).
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

_ARK_ENDPOINT = "https://ark.cn-beijing.volces.com/api/v3"
_ARK_MODEL = "doubao-1.5-ui-tars-250328"


@dataclass(frozen=True)
class ModelProfile:
    id: str
    family: str
    display_name: str
    coordinate_space: str  # "0-1000" | "absolute-pixels"
    prompt_template: str   # "computer_use" | "mobile_use"
    context_tokens: int | None
    licence: str
    serving: tuple[str, ...]
    max_output_tokens: int | None = None
    image_max_pixels: int | None = None
    notes: str = ""
    hf_id: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "family": self.family,
            "display_name": self.display_name,
            "coordinate_space": self.coordinate_space,
            "prompt_template": self.prompt_template,
            "context_tokens": self.context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "image_max_pixels": self.image_max_pixels,
            "licence": self.licence,
            "serving": list(self.serving),
            "hf_id": self.hf_id,
            "notes": self.notes,
        }


PROFILES: tuple[ModelProfile, ...] = (
    ModelProfile(
        id="indeed-ui-8b",
        family="qwen3-vl",
        display_name="Indeed-UI-8B",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=None,
        licence="not declared",
        serving=("vllm", "openai-compatible"),
        hf_id="IntellgenceIndeed/Indeed-UI-8B",
        notes=(
            "Qwen3-VL-8B backbone; native point JSON {\"point_2d\": [x, y]} on 0-1000. "
            "Default 8B grounder with adaptive two-pass zoom (70.33% two-pass, 62.00% "
            "one-shot on the ScreenSpot-Pro 300 slice). Weights are published on "
            "ModelScope (IntellgenceIndeed/Indeed-UI-8B); the card declares no licence "
            "or context length."
        ),
    ),
    ModelProfile(
        id="ui-tars-1.5-7b",
        family="ui-tars",
        display_name="UI-TARS-1.5-7B",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=32768,
        licence="Apache-2.0",
        serving=("vllm", "llama.cpp", "openai-compatible", "hf-endpoint"),
        hf_id="ByteDance-Seed/UI-TARS-1.5-7B",
        notes=(
            "Native Thought/Action lines; click(start_box='<|box_start|>(x,y)<|box_end|>') "
            "on 0-1000 relative coordinates. Paper section 4.1 uses a 32k sequence length; "
            "the HF endpoint recipe configures 65536 input tokens."
        ),
    ),
    ModelProfile(
        id="ui-tars-2b-sft",
        family="ui-tars",
        display_name="UI-TARS-2B-SFT",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=32768,
        licence="Apache-2.0",
        serving=("vllm", "llama.cpp", "openai-compatible", "hf-endpoint"),
        hf_id="ByteDance-Seed/UI-TARS-2B-SFT",
        notes=(
            "Qwen2-VL backbone; same Thought/Action action space as UI-TARS-1.5. "
            "The model card does not state a context length; the paper's 32k example is used."
        ),
    ),
    ModelProfile(
        id="ui-tars-7b-dpo",
        family="ui-tars",
        display_name="UI-TARS-7B-DPO",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=32768,
        licence="Apache-2.0",
        serving=("vllm", "llama.cpp", "openai-compatible", "hf-endpoint"),
        hf_id="ByteDance-Seed/UI-TARS-7B-DPO",
        notes=(
            "Qwen2-VL backbone; DPO-tuned UI-TARS. The model card does not state a "
            "context length; the paper's 32k example is used."
        ),
    ),
    ModelProfile(
        id="ui-tars-72b-dpo",
        family="ui-tars",
        display_name="UI-TARS-72B-DPO",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=32768,
        licence="Apache-2.0",
        serving=("vllm", "openai-compatible", "hf-endpoint"),
        hf_id="ByteDance-Seed/UI-TARS-72B-DPO",
        notes=(
            "Qwen2-VL backbone; 72B DPO-tuned UI-TARS. The model card does not state a "
            "context length; the paper's 32k example is used."
        ),
    ),
    ModelProfile(
        id="doubao-1.5-ui-tars",
        family="ui-tars",
        display_name="Doubao-1.5-UI-TARS (VolcEngine Ark)",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=None,
        licence="proprietary (VolcEngine Ark)",
        serving=("volcengine-ark", "openai-compatible"),
        notes=(
            "Closed hosted model; OpenAI-compatible Ark endpoint "
            f"{_ARK_ENDPOINT} with model {_ARK_MODEL} per the UI-TARS Desktop quick start."
        ),
    ),
    ModelProfile(
        id="qwen3-vl-4b",
        family="qwen3-vl",
        display_name="Qwen3-VL-4B-Instruct",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=262144,
        licence="Apache-2.0",
        serving=("vllm", "llama.cpp", "openai-compatible"),
        hf_id="Qwen/Qwen3-VL-4B-Instruct",
        notes=(
            "Native point JSON {\"point_2d\": [x, y]} on 0-1000; native 256K context "
            "expandable to 1M. Laptop fallback grounder (4B SFT fine-tune: 64.33% "
            "two-pass, 53.33% one-shot on the ScreenSpot-Pro 300 slice)."
        ),
    ),
    ModelProfile(
        id="qwen2.5-vl-7b",
        family="qwen2.5-vl",
        display_name="Qwen2.5-VL-7B-Instruct",
        coordinate_space="absolute-pixels",
        prompt_template="computer_use",
        context_tokens=32768,
        licence="Apache-2.0",
        serving=("vllm", "llama.cpp", "openai-compatible"),
        hf_id="Qwen/Qwen2.5-VL-7B-Instruct",
        notes=(
            "Absolute pixel coordinates in the model input frame; pass image_width and "
            "image_height to the parser. Model card config.json context is 32,768."
        ),
    ),
    ModelProfile(
        id="fara1.5-9b",
        family="fara",
        display_name="Fara1.5-9B",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=262144,
        licence="MIT",
        serving=("vllm", "openai-compatible"),
        hf_id="microsoft/Fara1.5-9B",
        notes=(
            "Emits <tool_call> computer_use JSON; 0-1000 display space; 262,144-token "
            "context per model card."
        ),
    ),
    ModelProfile(
        id="generic",
        family="qwen3-vl",
        display_name="Generic OpenAI-compatible VLM",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=None,
        licence="operator-supplied",
        serving=("openai-compatible",),
        notes=(
            "Fallback profile for an unknown model id: computer-use action prompt and "
            "the 0-1000 JSON point parser."
        ),
    ),
)

_BY_ID: dict[str, ModelProfile] = {profile.id: profile for profile in PROFILES}
_GENERIC = _BY_ID["generic"]
# "ui-tars-2" / "ui-tars-2.0" (closed) but not "ui-tars-2b-sft" or a dated
# hosted id such as "doubao-1.5-ui-tars-250328".
_CLOSED_UI_TARS_2_RE = re.compile(r"ui[-_]tars[-_]2(?!b|\d)")

# Ordered substring aliases: the first match wins, so the more specific id
# (ui-tars-1.5-7b) is checked before the family token (ui-tars).
_ALIASES: tuple[tuple[str, str], ...] = (
    ("ui-tars-1.5-7b", "ui-tars-1.5-7b"),
    ("ui_tars-1.5-7b", "ui-tars-1.5-7b"),
    ("ui-tars-1.5", "ui-tars-1.5-7b"),
    ("ui_tars-1.5", "ui-tars-1.5-7b"),
    ("ui-tars-2b-sft", "ui-tars-2b-sft"),
    ("ui_tars-2b-sft", "ui-tars-2b-sft"),
    ("ui-tars-2b", "ui-tars-2b-sft"),
    ("ui-tars-7b-dpo", "ui-tars-7b-dpo"),
    ("ui_tars-7b-dpo", "ui-tars-7b-dpo"),
    ("ui-tars-7b", "ui-tars-7b-dpo"),
    ("ui-tars-72b-dpo", "ui-tars-72b-dpo"),
    ("ui_tars-72b-dpo", "ui-tars-72b-dpo"),
    ("ui-tars-72b", "ui-tars-72b-dpo"),
    ("doubao-1.5-ui-tars", "doubao-1.5-ui-tars"),
    ("doubao-1-5-ui-tars", "doubao-1.5-ui-tars"),
    ("doubao", "doubao-1.5-ui-tars"),
    ("ui-tars", "ui-tars-1.5-7b"),
    ("ui_tars", "ui-tars-1.5-7b"),
    ("uitars", "ui-tars-1.5-7b"),
    ("indeed-ui-8b", "indeed-ui-8b"),
    ("indeed_ui_8b", "indeed-ui-8b"),
    ("qwen3-vl-4b", "qwen3-vl-4b"),
    ("qwen3-vl", "qwen3-vl-4b"),
    ("qwen3_vl", "qwen3-vl-4b"),
    ("qwen2.5-vl-7b", "qwen2.5-vl-7b"),
    ("qwen2.5-vl", "qwen2.5-vl-7b"),
    ("qwen2_5-vl", "qwen2.5-vl-7b"),
    ("fara1.5-9b", "fara1.5-9b"),
    ("fara1.5", "fara1.5-9b"),
    ("fara", "fara1.5-9b"),
)


def list_profiles() -> tuple[ModelProfile, ...]:
    """All known profiles, in display order."""
    return PROFILES


def profile_ids() -> tuple[str, ...]:
    return tuple(profile.id for profile in PROFILES)


DEFAULT_PROFILE_ID = "indeed-ui-8b"
LAPTOP_FALLBACK_PROFILE_ID = "qwen3-vl-4b"
GROUNDER_MODEL_ENV = "SAVVY_GROUNDER_MODEL"

_GROUNDER_SENTINELS = {
    "default": DEFAULT_PROFILE_ID,
    "8b": DEFAULT_PROFILE_ID,
    "indeed-ui-8b": DEFAULT_PROFILE_ID,
    "laptop": LAPTOP_FALLBACK_PROFILE_ID,
    "laptop-fallback": LAPTOP_FALLBACK_PROFILE_ID,
    "fallback": LAPTOP_FALLBACK_PROFILE_ID,
    "4b": LAPTOP_FALLBACK_PROFILE_ID,
    "qwen3-vl-4b": LAPTOP_FALLBACK_PROFILE_ID,
}


def default_profile() -> ModelProfile:
    """The default 8B grounder profile; pair it with adaptive two-pass zoom."""
    return _BY_ID[DEFAULT_PROFILE_ID]


def laptop_fallback_profile() -> ModelProfile:
    """The 4B profile for laptops and CPU-only machines."""
    return _BY_ID[LAPTOP_FALLBACK_PROFILE_ID]


def resolve_grounder_model(value: str | None = None,
                           env: Mapping[str, str] | None = None) -> str:
    """Resolve the grounder model: explicit value, then env, then default.

    ``value`` is the CLI ``--model`` override. When it is absent, the
    ``SAVVY_GROUNDER_MODEL`` environment variable is read. Sentinels
    ``default``/``8b`` resolve to Indeed-UI-8B and
    ``laptop``/``laptop-fallback``/``fallback``/``4b`` resolve to
    Qwen3-VL-4B; any other id is returned unchanged so an operator can point
    at a custom OpenAI-compatible model.
    """
    source = value if value is not None and str(value).strip() else None
    if source is None:
        environ = os.environ if env is None else env
        raw = environ.get(GROUNDER_MODEL_ENV, "")
        source = raw if str(raw).strip() else None
    if source is None:
        return DEFAULT_PROFILE_ID
    key = str(source).strip()
    return _GROUNDER_SENTINELS.get(key.casefold(), key)


def grounder_model_source(value: str | None = None,
                          env: Mapping[str, str] | None = None) -> str:
    """Where the resolved grounder model came from: cli, env or default."""
    if value is not None and str(value).strip():
        return "cli"
    environ = os.environ if env is None else env
    if str(environ.get(GROUNDER_MODEL_ENV, "")).strip():
        return "env"
    return "default"


def get_profile(model_id: str) -> ModelProfile:
    """Resolve a model id (or family alias) to a profile; unknown -> generic."""
    key = (model_id or "").strip().lower()
    if key in _BY_ID:
        return _BY_ID[key]
    # UI-TARS-2 weights are not open; do not silently resolve the closed 2
    # series to the open 1.5-7B profile (the 2B-SFT alias is matched below).
    if _CLOSED_UI_TARS_2_RE.search(key):
        return _GENERIC
    for token, profile_id in _ALIASES:
        if token in key:
            return _BY_ID[profile_id]
    return _GENERIC


# ---------------------------------------------------------------------------
# Serving recipes (static command/env templates; nothing is executed here)
# ---------------------------------------------------------------------------

SERVING_RUNTIMES: tuple[str, ...] = (
    "vllm", "llama.cpp", "openai-compatible", "hf-endpoint", "volcengine-ark",
)


@dataclass(frozen=True)
class ServingRecipe:
    """How to serve one profile on one runtime (a template, not a live check)."""

    runtime: str
    model: str
    endpoint: str
    command: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    notes: str

    def to_dict(self) -> dict:
        return {
            "runtime": self.runtime,
            "model": self.model,
            "endpoint": self.endpoint,
            "command": list(self.command),
            "env": dict(self.env),
            "notes": self.notes,
        }


def _served_model(profile: ModelProfile) -> str:
    return _ARK_MODEL if profile.id == "doubao-1.5-ui-tars" else profile.id


def _endpoint(profile: ModelProfile, runtime: str) -> str:
    if profile.id == "doubao-1.5-ui-tars":
        return _ARK_ENDPOINT
    if runtime == "vllm":
        return "http://127.0.0.1:8000/v1"
    if runtime == "llama.cpp":
        return "http://127.0.0.1:8080/v1"
    if runtime == "hf-endpoint":
        return "https://<endpoint>.endpoints.huggingface.cloud/v1"
    return "http://127.0.0.1:8000/v1"


def serving_recipe(profile: ModelProfile, runtime: str | None = None) -> ServingRecipe:
    """Return the serving recipe for one profile and runtime.

    ``runtime`` defaults to the profile's first listed runtime. A runtime the
    profile does not list raises ``ValueError`` (fail closed, no guessing).
    """
    chosen = runtime or (profile.serving[0] if profile.serving else "")
    if chosen not in profile.serving:
        raise ValueError(
            f"runtime {chosen!r} is not available for {profile.id!r}; "
            f"supported: {', '.join(profile.serving) or 'none'}")
    model = _served_model(profile)
    endpoint = _endpoint(profile, chosen)
    ctx = str(profile.context_tokens or 32768)
    hf_id = profile.hf_id or profile.id
    if chosen == "vllm":
        if profile.id == "indeed-ui-8b":
            # Weights live on ModelScope (no HF copy) and the card states no
            # context length; serve the downloaded directory at the tested
            # 16,384-token window with one image per prompt.
            command = ("vllm", "serve", "./indeed-ui-8b", "--served-model-name", model,
                       "--max-model-len", "16384", "--limit-mm-per-prompt", "image=1")
            notes = ("OpenAI-compatible server; point savvy run at the endpoint with "
                     f"--model {model}. Weights are published on ModelScope "
                     "(IntellgenceIndeed/Indeed-UI-8B); download them first "
                     "(modelscope download --model IntellgenceIndeed/Indeed-UI-8B "
                     "--local_dir indeed-ui-8b) and serve the local directory.")
        else:
            command = ("vllm", "serve", hf_id, "--served-model-name", model,
                       "--max-model-len", ctx, "--limit-mm-per-prompt", "image=5")
            notes = ("OpenAI-compatible server; point savvy run at the endpoint with "
                     f"--model {model}.")
        env: tuple[tuple[str, str], ...] = ()
    elif chosen == "llama.cpp":
        command = ("llama-server", "-m", f"{profile.id}.gguf", "--mmproj", "mmproj.gguf",
                   "--host", "127.0.0.1", "--port", "8080", "--ctx-size", ctx)
        env = ()
        notes = ("Use a multimodal GGUF build; the model file name is a placeholder "
                 "for the local quantised weights.")
    elif chosen == "hf-endpoint":
        command = ()
        env = (("CUDA_GRAPHS", "0"), ("PAYLOAD_LIMIT", "8000000"),
               ("MAX_INPUT_LENGTH", "65536"), ("MAX_BATCH_PREFILL_TOKENS", "65536"),
               ("MAX_TOTAL_TOKENS", "65537"))
        notes = ("HF Inference Endpoints: L40S 48G recommended (L4/A100 acceptable); "
                 "container URI ghcr.io/huggingface/text-generation-inference:3.2.1; "
                 "set Max Input Length 65536, Max Batch Prefill Tokens 65536 and Max "
                 "Number of Tokens 65537; the endpoint URL ends with /v1/.")
    elif chosen == "volcengine-ark":
        command = ()
        env = ()
        notes = ("VolcEngine Ark OpenAI-compatible endpoint; model name "
                 f"{model} per the UI-TARS Desktop quick start; put the key in "
                 "SAVVY_API_KEY (never printed).")
    else:  # openai-compatible
        command = ("savvy", "run", "--instruction", "<instruction>",
                   "--base-url", endpoint, "--model", model)
        env = ()
        notes = ("Point --base-url at any OpenAI-compatible chat-completions server; "
                 "the key is read from the environment variable named by --api-key-env "
                 "(default SAVVY_API_KEY).")
    return ServingRecipe(runtime=chosen, model=model, endpoint=endpoint,
                         command=command, env=env, notes=notes)
