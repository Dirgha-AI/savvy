from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from pathlib import Path

import imagehash
from PIL import Image

from ..spec.schema import Spec


@dataclass
class Gate:
    name: str
    passed: bool
    detail: str


def determinism(renderer, spec: Spec, workdir: Path) -> Gate:
    a = renderer.render(spec, workdir / "det", f"{spec.id}-r1")
    b = renderer.render(spec, workdir / "det", f"{spec.id}-r2")
    same = Path(a["image"]).read_bytes() == Path(b["image"]).read_bytes()
    same_dom = a["actions"] == b["actions"]
    return Gate("determinism", same and same_dom,
                "two renders byte-identical" if same else "render drift between runs")


def no_network(dom: dict) -> Gate:
    return Gate("no_network", not dom["blocked_requests"],
                f"{len(dom['blocked_requests'])} attempted requests")


def phash_separation(pairs: list[tuple[Spec, Spec]], root: Path) -> tuple[Gate, dict]:
    """Two measures, because an 8x8 perceptual hash cannot see two added table rows:
    a 16x16 pHash distance and the fraction of pixels that changed materially."""
    import numpy as np
    from PIL import ImageChops

    intra = []
    pixel = []
    for base, twin in pairs:
        ib = Image.open(root / "images" / f"{base.id}.png").convert("L")
        it = Image.open(root / "images" / f"{twin.id}.png").convert("L")
        intra.append(int(imagehash.phash(ib, hash_size=16) - imagehash.phash(it, hash_size=16)))
        diff = np.asarray(ImageChops.difference(ib, it))
        pixel.append(float((diff > 8).mean()))

    med = int(statistics.median(intra)) if intra else 0
    med_px = statistics.median(pixel) if pixel else 0.0
    identical = [i for i, (d, p) in enumerate(zip(intra, pixel)) if d == 0 and p == 0.0]
    ok = bool(med >= 2 and not identical)
    return Gate("phash_separation", ok,
                f"median pHash16 {med}, median changed pixels {100 * med_px:.2f}%, "
                f"{len(identical)} identical pairs"), {
        "median": med,
        "min": int(min(intra)) if intra else 0,
        "median_pixel_fraction": round(med_px, 5),
        "min_pixel_fraction": round(min(pixel), 6) if pixel else 0.0,
        "n_zero": len(identical),
    }


def mutant_suite(renderer, base: Spec, workdir: Path) -> list[Gate]:
    """Inject known corruptions and confirm the gates we rely on actually fail.

    M1 and M4 are routed through the same validators ``pipeline.build()``
    applies (``validate_spec_dom`` / ``validate_pair``), so the suite cannot
    pass on a private reimplementation of the build-time checks. M2 requires
    the layout change to move boxes on both measurement paths: page JS
    (getBoundingClientRect) and the independent CDP DOM.getBoxModel probe
    that ``Renderer.render()`` attaches as ``cdp_boxes``/``bbox_agreement``.
    """
    from ..generate.factory import make_base
    from ..pipeline import validate_pair, validate_spec_dom
    from ..render.browser import bbox_agreement

    gates = []
    dom_base = renderer.render(base, workdir / "mut", base.id + "-orig")

    # M1: a spec that lies about its own label must be caught by the same
    # dom/spec cross-check build() runs. The lie is fed with the DOM of the
    # honest render it contradicts, mirroring a generator/renderer mismatch.
    honest_label = make_base("label_swap", 0, base.theme, base.density)
    dom_honest_label = renderer.render(honest_label, workdir / "mut",
                                       honest_label.id + "-m1orig")
    lied = honest_label.model_copy(deep=True)
    lied.id = honest_label.id + "-m1"
    lied.widget.actions[lied.widget.primary_index].label = "Definitely not on screen"
    m1_failures = validate_spec_dom(lied, dom_honest_label)
    caught = any("dom/spec disagree" in f for f in m1_failures)
    gates.append(Gate("M1_SPEC_LIE", caught,
                      f"pipeline dom/spec cross-check catches a lying spec ({m1_failures[0]})"
                      if caught and m1_failures
                      else "a lying spec passed the pipeline cross-check"))

    # M2: boxes must come from this render, not from a cached or hardcoded layout.
    taller = base.model_copy(deep=True)
    taller.id = base.id + "-m2"
    taller.widget.title = taller.widget.title + " " + ("detail " * 22)
    dom_tall = renderer.render(taller, workdir / "mut", taller.id)

    def anchor(dom):
        for key in ("fields", "rows", "actions"):
            for el in dom[key]:
                if el["bbox"]["h"] > 0:
                    return el["bbox"]["y"]
        return None

    def cdp_anchor(dom):
        for key in ("fields", "rows", "actions"):
            for el in (dom.get("cdp_boxes") or {}).get(key, []):
                box = el.get("bbox")
                if box and box["h"] > 0:
                    return box["y"]
        return None

    def agreement(dom):
        summary = dom.get("bbox_agreement")
        if isinstance(summary, dict):
            return {"ok": bool(summary.get("ok")),
                    "checked": summary.get("checked", 0),
                    "max_delta": summary.get("max_delta"),
                    "mismatches": summary.get("mismatches", [])}
        boxes = dom.get("cdp_boxes")
        return bbox_agreement(dom, boxes) if boxes else {
            "ok": False, "checked": 0, "max_delta": None,
            "mismatches": ["no CDP boxes attached by renderer"]}

    a_y, b_y = anchor(dom_base), anchor(dom_tall)
    moved = a_y is not None and b_y is not None and abs(a_y - b_y) > 1
    c_y, d_y = cdp_anchor(dom_base), cdp_anchor(dom_tall)
    cdp_moved = c_y is not None and d_y is not None and abs(c_y - d_y) > 1
    agr_base, agr_tall = agreement(dom_base), agreement(dom_tall)
    caught = bool(moved and cdp_moved and agr_base["ok"] and agr_tall["ok"])
    gates.append(Gate("M2_BBOX_REMEASURE", caught,
                      f"first element y moved {a_y} -> {b_y} (JS) and {c_y} -> {d_y} (CDP); "
                      f"CDP agreement checked={agr_base['checked']}/{agr_tall['checked']}, "
                      f"max delta {agr_base['max_delta']}/{agr_tall['max_delta']}px"
                      if caught else
                      f"bbox remeasure failed: JS moved={moved} ({a_y} -> {b_y}), "
                      f"CDP moved={cdp_moved} ({c_y} -> {d_y}), "
                      f"CDP agreement base={agr_base} tall={agr_tall}"))

    # M3: a disabled attribute must survive into measured state.
    disabled = base.model_copy(deep=True)
    disabled.id = base.id + "-m3"
    disabled.widget.actions[disabled.widget.primary_index].enabled = False
    dom_dis = renderer.render(disabled, workdir / "mut", disabled.id)
    live = [a for a in dom_dis["actions"] if a["kind"] == "primary" and a["bbox"]["h"] > 0]
    was = [a for a in dom_base["actions"] if a["kind"] == "primary" and a["bbox"]["h"] > 0]
    caught = bool(live and was and was[0]["enabled"] and not live[0]["enabled"])
    gates.append(Gate("M3_DISABLED_VISIBLE", caught,
                      "disabled state is visible to measurement" if caught
                      else "disabled state lost between spec and measurement"))

    # M4: an unmutated twin must break the same flip assertion build() applies
    # to every pair (via pipeline.validate_pair).
    noop = base.model_copy(update={"id": base.id + "-m4"})
    dom_noop = renderer.render(noop, workdir / "mut", noop.id)
    m4_failures = validate_pair(base, noop, dom_base, dom_noop)
    caught = any("did not flip" in f for f in m4_failures)
    gates.append(Gate("M4_NOOP_TWIN", caught,
                      f"pipeline flip assertion catches an unmutated twin ({m4_failures[0]})"
                      if caught and m4_failures
                      else "NOOP twin was not caught by the pipeline flip assertion"))

    # M5: occlusion must be detected by hit testing, not assumed from the spec.
    behind = base.model_copy(deep=True)
    behind.id = base.id + "-m5"
    behind.widget.modal_open = True
    behind.widget.modal_covers_action = behind.widget.primary_index
    dom_cov = renderer.render(behind, workdir / "mut", behind.id)
    primary = next((a for a in dom_cov["actions"]
                    if a["kind"] == "primary" and a["bbox"]["h"] > 0), None)
    caught = bool(primary and primary["covered"])
    gates.append(Gate("M5_OCCLUSION", caught,
                      "elementFromPoint detects the covering modal" if caught
                      else "occlusion not detected"))
    return gates


def run_all(renderer, pairs, root: Path, workdir: Path) -> dict:
    reps: dict[str, Spec] = {}
    for b, _ in pairs:
        reps.setdefault(b.widget.kind, b)
    base = reps.get("form") or pairs[0][0]
    det = [determinism(renderer, spec, workdir) for spec in reps.values()]
    det_ok = all(g.passed for g in det)
    gates = [Gate("determinism", det_ok,
                  f"{len(reps)} archetypes byte-identical ({', '.join(sorted(reps))})"
                  if det_ok else "render drift in at least one archetype")]
    net_attempts = 0
    for spec in reps.values():
        dom = renderer.render(spec, workdir / "gate", spec.id + "-net")
        net_attempts += len(dom["blocked_requests"])
    gates.append(Gate("no_network", net_attempts == 0,
                      f"{net_attempts} attempted requests across {len(reps)} archetypes"))
    pg, pstats = phash_separation(pairs, root)
    gates.append(pg)
    gates.extend(mutant_suite(renderer, base, workdir))
    out = {"gates": [g.__dict__ for g in gates], "phash": pstats}
    (workdir / "validation.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out
