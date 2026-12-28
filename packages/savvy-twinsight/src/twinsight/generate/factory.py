from __future__ import annotations

import hashlib
import random
from typing import Literal

from ..spec.schema import PROPERTIES, Action, Spec, Widget

SeedMode = Literal["offset", "hashed"]

NAMES = ("Northwind", "Contoso", "Fabrikam", "Initech", "Umbrella", "Globex",
         "Soylent", "Hooli", "Vandelay", "Wonka", "Stark", "Wayne")
FIELDS = ("Work email", "Full name", "Company", "Role", "Password", "Phone")

TABS = ("Overview", "Billing", "Team", "Audit")

# property -> (archetypes, instruction, answer_type)
SPEC = {
    "affordance_state": (
        ("form", "dashboard", "modal"),
        "Is the primary action button enabled right now? Answer yes or no.",
        "binary",
    ),
    "modal_occlusion": (
        ("form", "table", "modal"),
        "Is the primary action button reachable by a click at this moment? Answer yes or no.",
        "binary",
    ),
    "duplicate_label": (
        ("form", "table"),
        "Two controls share the same label. Which one will actually respond to a click? "
        "Answer first or second.",
        "binary",
    ),
    "scroll_dependence": (
        ("form", "table"),
        "Is the primary action button fully visible inside the current viewport? "
        "Answer yes or no.",
        "binary",
    ),
    "density_counting": (
        ("table",),
        "How many data rows are visible in the table? Answer with a number.",
        "count",
    ),
    "focus_state": (
        ("form",),
        "Which input field currently holds keyboard focus? Answer with the field label.",
        "label",
    ),
    "selection_state": (
        ("dashboard", "form"),
        "Which navigation tab is currently selected? Answer with the tab name.",
        "label",
    ),
    "label_swap": (
        ("form", "dashboard", "modal"),
        "What is the exact text on the primary action button? Answer with the label only.",
        "label",
    ),
}


def _widget(prop: str, rng: random.Random, kind: str) -> Widget:
    rows = rng.sample(NAMES, k=rng.randint(5, 9))
    fields = rng.sample(FIELDS, k=3)
    actions = [Action(label="Continue", kind="primary"), Action(label="Cancel", kind="secondary")]

    w = Widget(
        kind=kind,
        title={"form": "Account details", "table": "Customers",
               "dashboard": "Pipeline", "modal": "Settings"}[kind],
        actions=actions,
        fields=fields,
        rows=rows,
        tabs=list(TABS),
        primary_index=0,
    )

    if prop == "duplicate_label":
        w.actions = [Action(label="Continue", kind="primary", enabled=True),
                     Action(label="Continue", kind="secondary", enabled=False)]
    if prop == "focus_state":
        w.focus_field = 0
    if prop == "selection_state":
        w.selected_tab = rng.randrange(len(TABS))
    return w


def make_base(prop: str, seed: int, theme: str, density: str) -> Spec:
    rng = random.Random(f"{prop}:{seed}")
    kinds, _, _ = SPEC[prop]
    kind = kinds[seed % len(kinds)]
    w = _widget(prop, rng, kind)
    return Spec(
        id=f"{prop}-{seed:03d}-{theme[0]}{density[0]}",
        archetype=kind,
        theme=theme,
        density=density,
        property=prop,
        widget=w,
    )


def mutate(base: Spec) -> Spec:
    """Produce the twin. Exactly one property knob flips, so the pair differs in
    one semantic dimension and the ground truth is guaranteed to change."""
    w = base.widget.model_copy(deep=True)
    p = base.property
    if p == "affordance_state":
        w.actions[w.primary_index].enabled = False
    elif p == "modal_occlusion":
        w.modal_open = True
        w.modal_covers_action = w.primary_index
    elif p == "duplicate_label":
        w.actions[0].enabled, w.actions[1].enabled = False, True
        w.actions[0].kind, w.actions[1].kind = "secondary", "primary"
        w.primary_index = 1
    elif p == "scroll_dependence":
        w.scroll_spacer_px = 780
    elif p == "density_counting":
        extra = [n for n in NAMES if n not in w.rows][:2]
        w.rows = w.rows + extra
    elif p == "focus_state":
        w.focus_field = 2 if w.focus_field == 0 else 0
    elif p == "selection_state":
        w.selected_tab = (w.selected_tab + 1) % len(w.tabs)
    elif p == "label_swap":
        w.actions[w.primary_index].label = "Submit payment"
    else:
        raise ValueError(f"unknown property {p}")

    return base.model_copy(update={"id": base.id + "-t", "widget": w, "twin_of": base.id})


def derive_seed(master_seed: int, prop: str, index: int) -> int:
    """Derive a per-pair seed from ``(master_seed, prop, index)`` via SHA-256.

    The first 8 digest bytes (big-endian, unsigned) are the derived seed. The
    payload is domain-separated with a version tag so a future format change
    cannot silently reuse these values. Distinct triples collide only if a
    64-bit truncation of SHA-256 collides, which is negligible at dataset
    scale; the seed-independence tests pin the exact payload and assert
    disjoint derived seeds (and disjoint base templates) for the exercised
    master seeds.
    """
    if isinstance(master_seed, bool) or not isinstance(master_seed, int):
        raise TypeError(f"master_seed must be int, got {type(master_seed).__name__}")
    if not isinstance(prop, str):
        raise TypeError(f"prop must be str, got {type(prop).__name__}")
    if isinstance(index, bool) or not isinstance(index, int):
        raise TypeError(f"index must be int, got {type(index).__name__}")
    payload = f"twinsight-seed-v1:{master_seed}:{prop}:{index}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _check_seed_mode(seed_mode: str) -> None:
    if seed_mode not in ("offset", "hashed"):
        raise ValueError(f"unknown seed_mode {seed_mode!r}, expected 'offset' or 'hashed'")


def build_pairs(n_per_property: int, seed: int = 7,
                seed_mode: SeedMode = "offset") -> list[tuple[Spec, Spec]]:
    """Build ``n_per_property`` base/twin pairs for every property.

    ``seed`` is the master seed. With the default legacy ``seed_mode="offset"``
    the per-pair seed is ``seed + i``, so adjacent master seeds reuse the same
    base templates (master 7 index 1 and master 8 index 0 both use seed 8).
    That behaviour is retained as the default because the shipped v0.3 dataset
    digest depends on it. With ``seed_mode="hashed"`` the per-pair seed is
    ``derive_seed(seed, prop, i)`` instead, so different master seeds generate
    independent templates; use it for any new dataset that must not overlap a
    dataset built from another master seed.
    """
    _check_seed_mode(seed_mode)
    pairs = []
    themes = ("light", "dark")
    densities = ("comfortable", "compact")
    for prop in PROPERTIES:
        for i in range(n_per_property):
            effective_seed = derive_seed(seed, prop, i) if seed_mode == "hashed" else seed + i
            base = make_base(prop, effective_seed, themes[i % 2], densities[(i // 2) % 2])
            pairs.append((base, mutate(base)))
    return pairs
