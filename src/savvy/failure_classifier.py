"""Classify live-GUI task failures: UI state/precondition vs grounding.

Two input shapes are supported:

* Savvy's local GUI benchmark result records (``benchmarks/gui_tasks``):
  ``success``, ``actions`` (each with ``action``, ``x``, ``y``, ``text``,
  ``precondition``, ``noop``, ``screen_changed``, ``allowed``, ``result``),
  ``refusals``, ``parse_errors``, ``done_emitted``, ``steps``, ``max_steps``.
* OSWorld task directories: ``result.txt``, ``traj.jsonl`` (``action``,
  ``response``), ``savvy_summary.json`` (``blocked``, ``parse_failed``,
  ``done``, ``steps``, ``result``).

A failed task gets exactly one class, in this priority order:

1. ``setup_error`` — no result, or the loop never ran.
2. ``gate_refusal`` — the gate blocked a policy action and the task failed.
   Unparseable replies refused by the gate count as parse failures, not
   policy refusals.
3. ``ui_state_precondition`` — a blocking precondition check fired, a no-op
   click was recorded, a type action had no preceding click, the same text was
   typed consecutively, or the same click point was clicked consecutively (UI
   state / affordance failure).
4. ``parse_failure`` — the model reply could not be parsed.
5. ``premature_done`` — the model emitted done/finished but the task failed.
6. ``max_steps`` — the step budget ran out without a done.
7. ``grounding`` — the residual: a failed task with no state/precondition
   signal (wrong target or wrong plan).

The repeated-click, duplicate-type and type-without-focus signals are
heuristics over the recorded actions; they are reported in ``signals`` so a
reader can audit the classification. Repair precondition kinds
(``focus_repair``, ``advance_field``, ``replace_field``) are recorded in
``signals["repair_kinds"]`` but do not by themselves mark a failure as
UI-state: the repair succeeded and the task failed later.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

SETUP_ERROR = "setup_error"
GATE_REFUSAL = "gate_refusal"
UI_STATE_PRECONDITION = "ui_state_precondition"
PARSE_FAILURE = "parse_failure"
PREMATURE_DONE = "premature_done"
MAX_STEPS = "max_steps"
GROUNDING = "grounding"

FAILURE_CLASSES = (
    SETUP_ERROR, GATE_REFUSAL, UI_STATE_PRECONDITION, PARSE_FAILURE,
    PREMATURE_DONE, MAX_STEPS, GROUNDING,
)

BLOCKING_PRECONDITION_KINDS = frozenset({
    "empty_type", "disabled_target", "type_without_focus", "repeat_noop",
    "repeat_action", "duplicate_type", "no_editable", "focus_failed", "bad_click",
})
REPAIR_PRECONDITION_KINDS = frozenset({
    "focus_repair", "advance_field", "replace_field",
})
PRECONDITION_KINDS = BLOCKING_PRECONDITION_KINDS | REPAIR_PRECONDITION_KINDS

CLICK_ACTIONS = frozenset({"click", "double", "right_click", "long_press", "doubleClick"})
TYPE_ACTIONS = frozenset({"type", "write"})

_CLICK_RE = re.compile(r"pyautogui\.(?:click|doubleClick|rightClick)\(\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)")
_WRITE_RE = re.compile(r"pyautogui\.(?:write|typewrite)\(\s*(['\"])(.*?)\1")
_IGNORE_RE = re.compile(r"^(?:time\.sleep|pyautogui\.moveTo|WAIT\b)")


def _tokens_from_local(actions: list[dict]) -> list[tuple]:
    tokens: list[tuple] = []
    for action in actions:
        name = action.get("action")
        if (name in CLICK_ACTIONS and action.get("x") is not None
                and action.get("y") is not None):
            tokens.append(("click", float(action["x"]), float(action["y"])))
        elif name in TYPE_ACTIONS:
            tokens.append(("type", str(action.get("text") or ""),
                           str(action.get("precondition") or "")))
        else:
            tokens.append(("other",))
    return tokens


def _tokens_from_osworld(actions: list[str]) -> list[tuple]:
    tokens: list[tuple] = []
    for raw in actions:
        for line in str(raw).splitlines():
            line = line.strip()
            if not line or _IGNORE_RE.match(line):
                continue
            match = _CLICK_RE.search(line)
            if match:
                tokens.append(("click", float(match.group(1)), float(match.group(2))))
                continue
            write = _WRITE_RE.search(line)
            if write:
                tokens.append(("type", write.group(2)))
                continue
            tokens.append(("other",))
    return tokens


def _repeated_clicks(tokens: list[tuple], radius_px: float = 12.0) -> int:
    """Consecutive click actions at the same point (no intervening UI action)."""
    repeats = 0
    for index in range(1, len(tokens)):
        previous, current = tokens[index - 1], tokens[index]
        if previous[0] != "click" or current[0] != "click":
            continue
        distance = ((current[1] - previous[1]) ** 2
                    + (current[2] - previous[2]) ** 2) ** 0.5
        if distance <= radius_px:
            repeats += 1
    return repeats


def _duplicate_types(tokens: list[tuple]) -> int:
    """Consecutive type actions with the same text (text went nowhere)."""
    duplicates = 0
    for index in range(1, len(tokens)):
        previous, current = tokens[index - 1], tokens[index]
        if previous[0] != "type" or current[0] != "type":
            continue
        text = current[1].strip()
        if text and text == previous[1].strip():
            duplicates += 1
    return duplicates


def _type_without_focus(tokens: list[tuple]) -> int:
    """Type actions with no click action among the previous two actions.

    Types recorded as a successful repair (``focus_repair``, ``advance_field``,
    ``replace_field``) are excluded: the repair click is recorded on the
    action's ``repairs`` list, not as a separate action, so the token stream
    alone would read them as focus-less.
    """
    count = 0
    for index, token in enumerate(tokens):
        if token[0] != "type":
            continue
        if len(token) > 2 and token[2] in REPAIR_PRECONDITION_KINDS:
            continue
        window = tokens[max(0, index - 2):index]
        if not any(previous[0] == "click" for previous in window):
            count += 1
    return count


def _classify(passed: bool, signals: dict) -> str | None:
    if passed:
        return None
    if signals.get("setup_error"):
        return SETUP_ERROR
    if signals.get("refusals", 0) > 0:
        return GATE_REFUSAL
    if (signals.get("precondition_kinds") or signals.get("noop_clicks", 0) > 0
            or signals.get("repeat_clicks", 0) > 0
            or signals.get("type_without_focus", 0) > 0
            or signals.get("duplicate_type", 0) > 0):
        return UI_STATE_PRECONDITION
    if signals.get("parse_errors", 0) > 0:
        return PARSE_FAILURE
    if signals.get("done_emitted"):
        return PREMATURE_DONE
    if signals.get("max_steps_reached"):
        return MAX_STEPS
    return GROUNDING


def classify_local_record(record: dict, *, radius_px: float = 12.0) -> dict:
    """Classify one local GUI benchmark result record."""
    task_id = str(record.get("id") or record.get("task_id") or "")
    passed = bool(record.get("success"))
    actions = record.get("actions") or []
    policy_refusals = 0
    unparseable_refusals = 0
    for action in actions:
        if action.get("allowed") is not False:
            continue
        reasons = [str(reason) for reason in (action.get("reasons") or [])]
        if any("unparseable" in reason for reason in reasons):
            unparseable_refusals += 1
        else:
            policy_refusals += 1
    refusals = max(policy_refusals,
                   int(record.get("refusals") or 0) - unparseable_refusals)
    kinds = sorted({
        str(action.get("precondition"))
        for action in actions
        if action.get("precondition") in BLOCKING_PRECONDITION_KINDS
    })
    repair_kinds = sorted({
        str(action.get("precondition"))
        for action in actions
        if action.get("precondition") in REPAIR_PRECONDITION_KINDS
    })
    noop = max(int(record.get("noop_clicks") or 0),
               sum(1 for action in actions if action.get("noop")))
    tokens = _tokens_from_local(actions)
    parse_errors = int(record.get("parse_errors") or 0)
    done_emitted = bool(record.get("done_emitted"))
    steps = int(record.get("steps") or len(actions))
    max_steps = int(record.get("max_steps") or 0)
    signals = {
        "refusals": refusals,
        "unparseable_refusals": unparseable_refusals,
        "precondition_kinds": kinds,
        "repair_kinds": repair_kinds,
        "noop_clicks": noop,
        "repeat_clicks": _repeated_clicks(tokens, radius_px),
        "duplicate_type": _duplicate_types(tokens),
        "type_without_focus": _type_without_focus(tokens),
        "parse_errors": parse_errors,
        "done_emitted": done_emitted,
        "max_steps_reached": bool(max_steps and steps >= max_steps),
        "steps": steps,
    }
    return {
        "id": task_id,
        "passed": passed,
        "failure_class": _classify(passed, signals),
        "signals": signals,
    }


def _traj_actions(path: Path) -> list[str]:
    actions: list[str] = []
    if not path.exists():
        return actions
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        action = record.get("action")
        if isinstance(action, str):
            actions.append(action)
    return actions


def classify_osworld_task(task_dir: str | Path, *, max_steps: int = 15,
                          radius_px: float = 12.0) -> dict:
    """Classify one OSWorld task directory (result.txt + traj + summary)."""
    root = Path(task_dir)
    task_id = root.name
    result_path = root / "result.txt"
    if not result_path.exists():
        return {
            "id": task_id,
            "passed": False,
            "failure_class": SETUP_ERROR,
            "signals": {"setup_error": True},
        }
    try:
        result = float(result_path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        result = 0.0
    passed = result >= 1.0
    summary: dict = {}
    summary_path = root / "savvy_summary.json"
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except ValueError:
            summary = {}
    actions = _traj_actions(root / "traj.jsonl")
    tokens = _tokens_from_osworld(actions)
    blocked = (int(summary.get("blocked") or 0)
               + int(summary.get("confirm_blocked") or 0)
               + int(summary.get("zoom_blocked") or 0))
    steps = int(summary.get("steps") or len(actions))
    signals = {
        "refusals": blocked,
        "parse_errors": int(summary.get("parse_failed") or 0),
        "done_emitted": bool(int(summary.get("done") or 0) > 0),
        "max_steps_reached": bool(steps >= max_steps),
        "repeat_clicks": _repeated_clicks(tokens, radius_px),
        "duplicate_type": _duplicate_types(tokens),
        "type_without_focus": _type_without_focus(tokens),
        "steps": steps,
        "actions": len(actions),
    }
    return {
        "id": task_id,
        "passed": passed,
        "failure_class": _classify(passed, signals),
        "signals": signals,
    }


def summarize(records: list[dict]) -> dict:
    """Count passed and failed tasks per failure class."""
    classes = {name: 0 for name in FAILURE_CLASSES}
    passed = 0
    for record in records:
        if record.get("passed"):
            passed += 1
        elif record.get("failure_class") in classes:
            classes[record["failure_class"]] += 1
    failed = sum(classes.values())
    return {"total": len(records), "passed": passed, "failed": failed, "classes": classes}


def classify_osworld_results(results_dir: str | Path, *, max_steps: int = 15,
                             radius_px: float = 12.0) -> dict:
    """Classify every task under gate-on/ and gate-off/ (or one condition dir)."""
    root = Path(results_dir)
    conditions: dict[str, list[dict]] = {}
    for name in ("gate-on", "gate-off"):
        condition_dir = root / name
        if not condition_dir.is_dir():
            continue
        records: list[dict] = []
        for domain_dir in sorted(p for p in condition_dir.iterdir() if p.is_dir()):
            for task_dir in sorted(p for p in domain_dir.iterdir() if p.is_dir()):
                record = classify_osworld_task(task_dir, max_steps=max_steps,
                                               radius_px=radius_px)
                record["domain"] = domain_dir.name
                record["condition"] = name
                records.append(record)
        conditions[name] = records
    if not conditions:
        records = [classify_osworld_task(p, max_steps=max_steps, radius_px=radius_px)
                   for p in sorted(root.iterdir()) if p.is_dir()]
        conditions["all"] = records
    return {
        "conditions": {name: summarize(records) for name, records in conditions.items()},
        "tasks": [record for records in conditions.values() for record in records],
    }
