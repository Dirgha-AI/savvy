from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .generate.factory import SPEC, SeedMode, build_pairs
from .render.browser import Renderer
from .spec.schema import Spec
from .validate import truth_dom, truth_spec


@dataclass
class Dataset:
    root: Path
    tasks: list[dict] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def write(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / "tasks.jsonl"
        with open(path, "w", encoding="utf-8") as fh:
            for t in self.tasks:
                fh.write(json.dumps(t) + "\n")
        return path


def _task_row(base: Spec, twin: Spec, variant: str, spec: Spec, dom: dict, gt: str) -> dict:
    _, instruction, answer_type = SPEC[spec.property]
    return {
        "id": f"{spec.id}",
        "pair_id": base.id,
        "property": spec.property,
        "variant": variant,
        "image": f"images/{Path(dom['image']).name}",
        "image_size": [dom["viewport"]["w"], dom["viewport"]["h"]],
        "instruction": instruction,
        "answer_type": answer_type,
        "ground_truth": gt,
        "ask": _ask_for(spec),
        "text_layer": _text_layer(dom),
        "aria_layer": _aria_layer(dom),
    }


def _text_layer(dom: dict) -> dict:
    """The strings a text reader could recover from the screenshot: no roles, no
    boxes, no state.

    Rows keep only fully visible ones, by the same rule the geometry path uses, so
    the layer carries what an OCR pass can actually read off the picture. That also
    hands `density_counting` to a text-only reader for free, which is why the OCR
    control scores 100% on it: the layer is pre-filtered by visibility, so counting
    it is a text-extraction shortcut rather than visual counting.
    """
    return {
        "actions": [a["text"] for a in dom["actions"]
                    if a["bbox"]["h"] > 0 and a["visible_fraction"] > 0.9],
        "fields": [f["label"] for f in dom["fields"] if f["bbox"]["h"] > 0],
        "tabs": [t["text"] for t in dom["tabs"]],
        "rows": [str(r["index"]) for r in dom["rows"]
                 if r["bbox"]["h"] > 0 and r["visible_fraction"] > truth_dom.VISIBLE_FRACTION],
    }


def _aria_layer(dom: dict) -> dict:
    """Roles, names and states only. No boxes, so geometry stays out of this arm."""
    return {"aria": dom.get("aria", ""), "focus": dom.get("focus_name")}


def _ask_for(spec: Spec) -> str:
    """What the model is pointed at. Kept identical across a pair."""
    p = spec.property
    w = spec.widget
    if p in {"affordance_state", "modal_occlusion", "scroll_dependence"}:
        return w.actions[w.primary_index].label
    if p == "duplicate_label":
        return "Continue"
    if p == "density_counting":
        return "data rows"
    if p == "focus_state":
        return "input fields"
    if p == "selection_state":
        return "navigation tabs"
    return "primary action"


def validate_spec_dom(spec: Spec, dom: dict) -> list[str]:
    """Per-render validation ``build()`` applies to every variant: the measured
    DOM truth must agree with the spec truth, must not be degenerate, and the
    page must not have attempted network access. Returns failure strings in
    ``build()``'s original format (empty when the render passes)."""
    failures = []
    dom_gt = truth_dom.truth(dom, spec.property)
    spec_gt = truth_spec.truth(spec, spec.property)
    if dom_gt != spec_gt:
        failures.append(f"{spec.id}: dom/spec disagree ({dom_gt!r} vs {spec_gt!r})")
    if dom_gt in {"ambiguous", "none", ""}:
        failures.append(f"{spec.id}: degenerate ground truth {dom_gt!r}")
    if dom["blocked_requests"]:
        failures.append(f"{spec.id}: page attempted network")
    return failures


def validate_pair(base: Spec, twin: Spec, base_dom: dict, twin_dom: dict) -> list[str]:
    """Pair-level validation ``build()`` applies once both variants are rendered:
    the twin must flip the measured truth and must not have the base's hash."""
    failures = []
    bt = truth_dom.truth(base_dom, base.property)
    tt = truth_dom.truth(twin_dom, base.property)
    if bt == tt:
        failures.append(f"{base.id}: twin did not flip ({bt!r})")
    if base.hash == twin.hash:
        failures.append(f"{base.id}: twin spec hash identical")
    return failures


def build(n_pairs: int, out: Path, seed: int = 7, renderer: Renderer | None = None,
          progress=None, seed_mode: SeedMode = "offset") -> Dataset:
    # Expand the pairs first: an invalid seed_mode must fail before the output
    # directory is replaced.
    pairs = build_pairs(n_pairs, seed=seed, seed_mode=seed_mode)
    if out.exists():
        shutil.rmtree(out)
    ds = Dataset(root=out)
    own = renderer is None
    renderer = renderer or Renderer()
    try:
        for i, (base, twin) in enumerate(pairs):
            doms = {}
            for variant, spec in (("base", base), ("twin", twin)):
                dom = renderer.render(spec, out / "images", f"{spec.id}")
                doms[variant] = dom

                ds.failures.extend(validate_spec_dom(spec, dom))
                ds.tasks.append(_task_row(base, twin, variant, spec, dom,
                                          truth_dom.truth(dom, spec.property)))

            ds.failures.extend(
                validate_pair(base, twin, doms["base"], doms["twin"]))
            if progress and i % 10 == 0:
                progress(i, len(pairs))
    finally:
        if own:
            renderer.close()
    ds.write()
    return ds
