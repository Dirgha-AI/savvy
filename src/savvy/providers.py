"""Provider/decider spec parsing — `vendor:model` strings, no vendor SDKs.

One `vendor:model` string selects the planner; each vendor is a thin HTTP
client behind a common interface, so adding a provider is a small module. Savvy core parses specs only — transport
adapters are plugs. Decider specs: `local` (offline rules) |
`structured:<vendor:model>` (JSON judgments) | `openai:<model>` (decisions API).
"""
from __future__ import annotations

from dataclasses import dataclass

PLANNER_VENDORS = frozenset({
    "openai", "openai-realtime", "anthropic", "gemini", "gemini-live",
    "gemini-computer-use", "openrouter", "ollama", "lmstudio", "vllm",
    "openai-compatible", "deepseek", "chatgpt", "vercel",
})


@dataclass(frozen=True)
class ProviderRef:
    vendor: str
    model: str

    def __str__(self) -> str:  # keep "vendor:model" round-trippable ("://" models keep slashes)
        return f"{self.vendor}:{self.model}"


def parse_provider(spec: str) -> ProviderRef:
    """Parse `vendor:model`. Model ids may contain '/' (e.g. openrouter:anthropic/claude-x)."""
    if ":" not in spec:
        raise ValueError(f"provider spec must be vendor:model, got {spec!r}")
    vendor, model = spec.split(":", 1)
    vendor = vendor.strip().lower()
    if vendor not in PLANNER_VENDORS:
        raise ValueError(f"unknown planner vendor {vendor!r}; known: {sorted(PLANNER_VENDORS)}")
    if not model.strip():
        raise ValueError(f"empty model in provider spec {spec!r}")
    return ProviderRef(vendor, model.strip())


@dataclass(frozen=True)
class DeciderRef:
    kind: str  # local | structured | decisions-api | jev | nemotron
    provider: ProviderRef | None = None
    model: str | None = None


def parse_decider(spec: str) -> DeciderRef:
    """Decider spec forms: local/heuristic/none, structured:<provider>,
    openai[-decisions]:<model>, jev[:<model>|openrouter:<model>],
    nemotron[:<model>] (self-hosted). No bundled model — specs only."""
    s = (spec or "local").strip()
    if s in ("local", "heuristic", "none"):
        return DeciderRef("local")
    if s.startswith("structured:"):
        return DeciderRef("structured", parse_provider(s.split(":", 1)[1]))
    if s in ("jev", "typesafe"):
        return DeciderRef("jev")
    if s.startswith("jev:"):
        rest = s[4:]
        try:
            provider = parse_provider(rest)
            return DeciderRef("jev", provider, provider.model)
        except ValueError:
            return DeciderRef("jev", None, rest)
    if s == "nemotron":
        return DeciderRef("nemotron")
    if s.startswith("nemotron:"):
        return DeciderRef("nemotron", None, s[len("nemotron:"):])
    if s.startswith(("openai:", "openai-decisions:", "decisions:")):
        return DeciderRef("decisions-api", parse_provider(s), parse_provider(s).model)
    return DeciderRef("structured", parse_provider(s))
