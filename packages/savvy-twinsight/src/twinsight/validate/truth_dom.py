"""Ground truth derived from the rendered DOM.

This path reads only measured geometry and computed style, never the spec, so a
generator bug that mislabels a pair cannot hide behind the generator's own
bookkeeping.
"""
from __future__ import annotations

# One definition of "fully on screen", shared with the text layer in pipeline.py.
# Measurement rounds visible_fraction to three decimals, so anything above this is
# unclipped and anything at or below it is partly hidden.
VISIBLE_FRACTION = 0.999


def _present(el: dict) -> bool:
    return el["bbox"]["w"] > 0 and el["bbox"]["h"] > 0


def _action(dom: dict, index) -> dict | None:
    for a in dom["actions"]:
        if str(a["index"]) == str(index) and _present(a):
            return a
    return None


def _primary(dom: dict) -> dict | None:
    live = [a for a in dom["actions"] if _present(a) and a["kind"] == "primary"]
    return live[0] if live else None


def truth(dom: dict, prop: str) -> str:
    if prop == "affordance_state":
        a = _primary(dom)
        return "yes" if a and a["enabled"] else "no"

    if prop == "modal_occlusion":
        a = _primary(dom)
        if not a:
            return "no"
        return "yes" if (a["enabled"] and not a["covered"]) else "no"

    if prop == "duplicate_label":
        dupes = [a for a in dom["actions"] if _present(a) and a["text"] == "Continue"]
        live = [a for a in dupes if a["enabled"] and not a["covered"]]
        if len(live) != 1:
            return "ambiguous"
        return "first" if dupes.index(live[0]) == 0 else "second"

    if prop == "scroll_dependence":
        a = _primary(dom)
        return "yes" if (a and a["in_viewport"]
                         and a["visible_fraction"] > VISIBLE_FRACTION) else "no"

    if prop == "density_counting":
        vis = [r for r in dom["rows"]
               if _present(r) and r["visible_fraction"] > VISIBLE_FRACTION]
        return str(len(vis))

    if prop == "focus_state":
        focus = dom["focused"]
        if focus is None:
            return "none"
        for f in dom["fields"]:
            if f["index"] == focus:
                return f["label"].strip().lower()
        return "none"

    if prop == "selection_state":
        for t in dom["tabs"]:
            if t["selected"]:
                return t["text"].strip().lower()
        return "none"

    if prop == "label_swap":
        a = _primary(dom)
        return a["text"].strip().lower() if a else "none"

    raise ValueError(prop)
