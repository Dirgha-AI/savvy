"""Control arms. If a control does not produce its expected fingerprint, the
benchmark is measuring something other than what it claims.

`control_blank` and `control_ocr` read only `text_layer`: the strings a text
reader could recover from the screenshot, with no roles, boxes or state. Anything
they can answer, a text-only pipeline can answer. `control_a11y` reads only the
accessibility tree.
"""
from __future__ import annotations

STOPWORDS = {"cancel", "help", "back", "close"}


class BlankCanvas:
    """Never sees anything. Expected: 0% pair accuracy, because "unable" is never
    one of the two answers a pair can have."""

    name = "control_blank"

    def ask(self, tier, task: dict) -> dict:
        return _rec(task, self.name, "unable")


class OCROnly:
    """Text without geometry or computed style.

    Expected fingerprint: succeeds on label_swap (the answer is literally a string
    on screen) and on density_counting (it counts the visible rows the text layer
    carries), and refuses the six properties that need geometry or state. The
    density win is a text-extraction shortcut, not evidence that pixels were
    counted: the rows it counts are pre-filtered to fully visible ones.
    """

    name = "control_ocr"

    def ask(self, tier, task: dict) -> dict:
        layer = task.get("text_layer") or {}
        prop = task["property"]
        pred = "unable"

        if prop == "label_swap":
            for t in layer.get("actions", []):
                if t.strip().lower() not in STOPWORDS:
                    pred = t.strip().lower()
                    break
        elif prop == "density_counting":
            pred = str(len(layer.get("rows", [])))
        return _rec(task, self.name, pred)


def _rec(task: dict, name: str, pred: str) -> dict:
    return {"task_id": task["id"], "tier": name, "engine": name, "pred": pred,
            "raw": pred, "served_model": None, "served_provider": None,
            "usage": None, "latency_ms": 0, "finish_reason": "control", "cached": False}


class A11yOracle:
    """Answers from the accessibility tree: roles, names and states, no pixels.

    Expectation: near-perfect on state properties, and 'unable' on geometry. If a
    VLM scores lower here than the tree does, the failure is state reading, not
    perception; if the tree also fails, the task is unsound.
    """

    name = "control_a11y"

    def ask(self, tier, task: dict) -> dict:
        from .a11y import truth

        layer = task.get("aria_layer") or {}
        pred = truth(layer.get("aria", ""), layer.get("focus"), task["property"],
                     task.get("ask", ""))
        return _rec(task, self.name, pred)


def expectations() -> dict:
    return {
        "control_blank": {"max_pair_accuracy": 0.05},
        "control_ocr": {
            "collapses_on": ["affordance_state", "modal_occlusion", "focus_state",
                             "duplicate_label", "selection_state", "scroll_dependence"],
            "may_succeed_on": ["label_swap", "density_counting"],
        },
        "control_a11y": {
            "collapses_on": [],
            "may_succeed_on": ["affordance_state", "duplicate_label",
                               "selection_state", "focus_state", "label_swap"],
            "refuses": ["modal_occlusion", "scroll_dependence", "density_counting"],
        },
    }


def fingerprint_ok(name: str, cells: dict, unable: dict[str, float] | None = None
                   ) -> tuple[bool, str]:
    """Check a control against its pre-registered expectation.

    `unable[prop]` is the fraction of that property's predictions that are the
    string "unable". A refusal only counts as a refusal when the arm declines
    every item: a wrong guess is not evidence that the arm cannot see.
    """
    exp = expectations()[name]
    if "max_pair_accuracy" in exp:
        worst = max((c.pair_accuracy for c in cells.values()), default=0.0)
        return worst <= exp["max_pair_accuracy"], f"max per-property pair acc {worst:.2f}"

    problems = [f"did not collapse on {p}" for p in exp.get("collapses_on", [])
                if p in cells and cells[p].pair_accuracy > 0.35]
    if unable is not None:
        problems += [f"answered refused property {p}" for p in exp.get("refuses", [])
                     if p in cells and unable.get(p, 0.0) < 1.0]
    return not problems, "; ".join(problems) or "matched pre-registered fingerprint"
