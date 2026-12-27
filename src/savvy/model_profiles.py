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
* Qwen3-VL-4B-Instruct: model card (Apache-2.0, native 256K context,
  expandable to 1M; 0-1000 ``point_2d`` JSON grounding).
* Qwen2.5-VL-7B-Instruct: model card (Apache-2.0, config.json context 32,768;
  absolute-pixel coordinates in the model input frame).
* Fara1.5-9B: model card (MIT, 262,144-token context; ``<tool_call>``
  ``computer_use`` JSON on the 0-1000 display space).
"""
from __future__ import annotations

from dataclasses import dataclass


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
            "notes": self.notes,
        }


PROFILES: tuple[ModelProfile, ...] = (
    ModelProfile(
        id="ui-tars-1.5-7b",
        family="ui-tars",
        display_name="UI-TARS-1.5-7B",
        coordinate_space="0-1000",
        prompt_template="computer_use",
        context_tokens=32768,
        licence="Apache-2.0",
        serving=("vllm", "llama.cpp", "openai-compatible", "hf-endpoint"),
        notes=(
            "Native Thought/Action lines; click(start_box='<|box_start|>(x,y)<|box_end|>') "
            "on 0-1000 relative coordinates. Paper section 4.1 uses a 32k sequence length; "
            "the HF endpoint recipe configures 65536 input tokens."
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
        notes=(
            "Native point JSON {\"point_2d\": [x, y]} on 0-1000; native 256K context "
            "expandable to 1M. Savvy's default grounder."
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

# Ordered substring aliases: the first match wins, so the more specific id
# (ui-tars-1.5-7b) is checked before the family token (ui-tars).
_ALIASES: tuple[tuple[str, str], ...] = (
    ("ui-tars-1.5-7b", "ui-tars-1.5-7b"),
    ("ui_tars-1.5-7b", "ui-tars-1.5-7b"),
    ("ui-tars-1.5", "ui-tars-1.5-7b"),
    ("ui_tars-1.5", "ui-tars-1.5-7b"),
    ("ui-tars", "ui-tars-1.5-7b"),
    ("ui_tars", "ui-tars-1.5-7b"),
    ("uitars", "ui-tars-1.5-7b"),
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


def get_profile(model_id: str) -> ModelProfile:
    """Resolve a model id (or family alias) to a profile; unknown -> generic."""
    key = (model_id or "").strip().lower()
    if key in _BY_ID:
        return _BY_ID[key]
    for token, profile_id in _ALIASES:
        if token in key:
            return _BY_ID[profile_id]
    return _GENERIC
