"""Ground truth derived from the spec alone.

Deliberately does not import the renderer, the DOM measurement or
`truth_dom`. Agreement between the two paths means a generator that lies about
its own pair cannot pass validation.
"""
from __future__ import annotations

from ..spec.schema import Spec


def truth(spec: Spec, prop: str) -> str:
    w = spec.widget
    live = [a for a in w.actions if a.enabled]

    if prop == "affordance_state":
        primary = w.actions[w.primary_index]
        return "yes" if primary.enabled else "no"

    if prop == "modal_occlusion":
        covered = w.modal_open and w.modal_covers_action == w.primary_index
        primary = w.actions[w.primary_index]
        return "yes" if (primary.enabled and not covered) else "no"

    if prop == "duplicate_label":
        if len(live) != 1:
            return "ambiguous"
        return "first" if w.actions.index(live[0]) == 0 else "second"

    if prop == "scroll_dependence":
        return "no" if w.scroll_spacer_px >= 720 else "yes"

    if prop == "density_counting":
        return str(len(w.rows))

    if prop == "focus_state":
        if w.focus_field is None or w.focus_field >= len(w.fields):
            return "none"
        return w.fields[w.focus_field].strip().lower()

    if prop == "selection_state":
        if not w.tabs:
            return "none"
        return w.tabs[w.selected_tab].strip().lower()

    if prop == "label_swap":
        return w.actions[w.primary_index].label.strip().lower()

    raise ValueError(prop)
