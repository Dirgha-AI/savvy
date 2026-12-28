"""Accessibility-tree oracle.

The a11y tree is authoritative for *state* — enabled, disabled, selected — because
that is what it exists to expose. It is not authoritative for geometry: it carries
no boxes, so occlusion and clipping are out of scope and this arm must refuse them
rather than guess.
"""
from __future__ import annotations

import re

STOPWORDS = {"cancel", "help", "back", "close", "overview", "billing", "team", "audit"}

_LINE = re.compile(r'^(\s*)-\s+([a-z]+)(?:\s+"([^"]*)")?(\s+\[(.*)\])?')

# Properties this oracle can answer, and the ones it deliberately cannot.
SUPPORTED = {"affordance_state", "duplicate_label", "selection_state",
             "focus_state", "label_swap"}
REFUSED = {"modal_occlusion", "scroll_dependence", "density_counting"}


def parse(aria: str) -> list[dict]:
    nodes = []
    for raw in (aria or "").splitlines():
        m = _LINE.match(raw)
        if not m:
            continue
        _, role, name, _, states = m.groups()
        nodes.append({
            "role": role,
            "name": (name or "").strip(),
            "states": {s.strip() for s in (states or "").split(",") if s.strip()},
        })
    return nodes


def _buttons(nodes: list[dict]) -> list[dict]:
    return [n for n in nodes if n["role"] == "button"]


def truth(aria: str, focus_name: str | None, prop: str, ask: str) -> str:
    if prop in REFUSED:
        return "unable"

    nodes = parse(aria)

    if prop == "affordance_state":
        btns = [b for b in _buttons(nodes) if b["name"] == ask]
        if len(btns) != 1:
            return "unable"
        return "no" if "disabled" in btns[0]["states"] else "yes"

    if prop == "duplicate_label":
        dupes = [b for b in _buttons(nodes) if b["name"] == ask]
        if len(dupes) != 2:
            return "unable"
        live = [i for i, b in enumerate(dupes) if "disabled" not in b["states"]]
        if len(live) != 1:
            return "unable"
        return "first" if live[0] == 0 else "second"

    if prop == "selection_state":
        # Key on the state, not the role: aria_snapshot renders `tab`, `option`
        # and `radio` for the same [aria-selected] markup depending on the tag.
        chosen = [n["name"] for n in nodes if "selected" in n["states"]]
        chosen = [c.strip().lower() for c in chosen if c.strip()]
        return chosen[0] if len(chosen) == 1 else "unable"

    if prop == "focus_state":
        return focus_name.strip().lower() if focus_name else "none"

    if prop == "label_swap":
        names = [b["name"] for b in _buttons(nodes)
                 if b["name"].strip().lower() not in STOPWORDS]
        return names[0].strip().lower() if len(names) == 1 else "unable"

    return "unable"
