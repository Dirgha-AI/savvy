"""OSWorld-class live task harness: task loader, reset/evaluate adapter, driver.

Reads an OSWorld task directory (``task.json``), resets the desktop through an
injected provider, runs an injectable agent loop through Savvy's safety gate,
evaluates, and writes the OSWorld result layout (``result.txt``, ``traj.jsonl``,
``savvy_summary.json``) for :mod:`savvy.failure_classifier`. The provider that
resets/evaluates (``OsworldProvider``) is injected; nothing here launches a VM,
opens a network connection or touches a real desktop. Every task is receipted
with digests and counts only.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from .failure_classifier import classify_osworld_task, summarize
from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ACTIONS = (
    ("pyautogui.click", "click"), ("pyautogui.doubleClick", "click"),
    ("pyautogui.rightClick", "click"), ("pyautogui.write", "type"),
    ("pyautogui.typewrite", "type"), ("pyautogui.press", "key"),
    ("pyautogui.hotkey", "key"), ("pyautogui.scroll", "scroll"),
)

__all__ = [
    "OsworldError", "OsworldTask", "OsworldProvider", "load_task", "load_tasks",
    "run_task", "run_suite", "check_baseline", "dry_run_provider",
]


class OsworldError(ValueError):
    """Task data is malformed or the harness cannot continue."""

    def __init__(self, message: str, code: str = "osworld_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class OsworldTask:
    task_id: str
    instruction: str
    snapshot: str = ""
    evaluator: dict = field(default_factory=dict)
    config: tuple = ()
    related_apps: tuple = ()
    domain: str = ""

    def to_dict(self) -> dict:
        return {"id": self.task_id, "instruction": self.instruction,
                "snapshot": self.snapshot, "evaluator": dict(self.evaluator),
                "config": list(self.config), "related_apps": list(self.related_apps),
                "domain": self.domain}


class OsworldProvider:
    """Injectable reset/evaluate/execute seam for a VM or container desktop.

    Subclass or duck-type this. The default implementation refuses every call
    so a provider is never silently assumed.
    """

    def reset(self, task: OsworldTask) -> None:
        raise OsworldError("no OSWorld provider configured", "osworld_no_provider")

    def evaluate(self, task: OsworldTask) -> float:
        raise OsworldError("no OSWorld provider configured", "osworld_no_provider")

    def execute(self, action: str, task: OsworldTask) -> None:
        raise OsworldError("no OSWorld provider configured", "osworld_no_provider")

    def observe(self, task: OsworldTask) -> object | None:
        return None


def _task_from_dict(data: object, *, domain: str = "") -> OsworldTask:
    if not isinstance(data, dict):
        raise OsworldError("task must be an object", "osworld_task_invalid")
    task_id = data.get("id", data.get("task_id"))
    if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
        raise OsworldError(f"invalid task id {task_id!r}", "osworld_task_invalid")
    instruction = data.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise OsworldError(f"task {task_id}: missing instruction", "osworld_task_invalid")
    evaluator = data.get("evaluator")
    if evaluator is None:
        evaluator = {}
    if not isinstance(evaluator, dict):
        raise OsworldError(f"task {task_id}: evaluator must be an object",
                           "osworld_task_invalid")
    if evaluator and not isinstance(evaluator.get("func"), str):
        raise OsworldError(f"task {task_id}: evaluator needs a func", "osworld_task_invalid")
    snapshot = data.get("snapshot")
    if snapshot is None:
        snapshot = ""
    if not isinstance(snapshot, str):
        raise OsworldError(f"task {task_id}: snapshot must be a string",
                           "osworld_task_invalid")
    config = data.get("config")
    if config is None:
        config = []
    if not isinstance(config, list):
        raise OsworldError(f"task {task_id}: config must be a list", "osworld_task_invalid")
    apps = data.get("related_apps")
    if apps is None:
        apps = []
    if not isinstance(apps, list):
        raise OsworldError(f"task {task_id}: related_apps must be a list",
                           "osworld_task_invalid")
    return OsworldTask(task_id=task_id, instruction=instruction, snapshot=snapshot,
                       evaluator=dict(evaluator), config=tuple(config),
                       related_apps=tuple(str(a) for a in apps),
                       domain=str(data.get("domain") or domain))


def load_task(path: str | Path) -> OsworldTask:
    """Load one task from a task directory (``task.json``) or JSON file."""
    target = Path(path)
    file = target / "task.json" if target.is_dir() else target
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OsworldError(f"cannot read task: {exc}", "osworld_task_invalid") from exc
    return _task_from_dict(data, domain=target.parent.name if file.is_file() else "")


def load_tasks(path: str | Path) -> list[OsworldTask]:
    """Load tasks from a JSON/JSONL list, a task directory, or a tree of dirs."""
    target = Path(path)
    if target.is_dir():
        if (target / "task.json").is_file():
            return [load_task(target)]
        tasks: list[OsworldTask] = []
        for child in sorted(p for p in target.iterdir() if p.is_dir()):
            if (child / "task.json").is_file():
                tasks.append(load_task(child))
                continue
            for grand in sorted(p for p in child.iterdir() if p.is_dir()):
                if (grand / "task.json").is_file():
                    loaded = load_task(grand)
                    tasks.append(OsworldTask(
                        task_id=loaded.task_id, instruction=loaded.instruction,
                        snapshot=loaded.snapshot, evaluator=loaded.evaluator,
                        config=loaded.config, related_apps=loaded.related_apps,
                        domain=child.name))
        if not tasks:
            raise OsworldError(f"no task.json under {target}", "osworld_tasks_empty")
        return tasks
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise OsworldError(f"cannot read tasks: {exc}", "osworld_tasks_invalid") from exc
    try:
        if target.suffix == ".jsonl":
            data = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            loaded = json.loads(text)
            data = loaded.get("tasks", []) if isinstance(loaded, dict) else loaded
    except ValueError as exc:
        raise OsworldError(f"tasks file is not valid JSON: {exc}",
                           "osworld_tasks_invalid") from exc
    if not isinstance(data, list):
        raise OsworldError("tasks must be a JSON list", "osworld_tasks_invalid")
    return [_task_from_dict(item) for item in data]


def _gate_decision(action: str) -> GateDecision:
    kind = "script"
    text = action.strip()
    for prefix, name in _ACTIONS:
        if text.startswith(prefix):
            kind = name
            break
    decision = classify(Action(kind=kind, text=text))[1]
    return decision


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def run_task(task: OsworldTask, *, provider: OsworldProvider, agent, out_dir: str | Path,
             max_steps: int = 15, receipts: ReceiptLog | None = None,
             approve=None) -> dict:
    """Run one task: reset, gated agent loop, evaluate, write the OSWorld layout.

    ``agent(task, step, observation)`` returns one action string, ``"DONE"``
    or ``None`` to stop. Gate refusals are counted and skipped; they never
    reach the provider. ``approve(action)`` may allow a CONFIRM decision.
    """
    if max_steps < 1:
        raise OsworldError("max_steps must be >= 1", "osworld_usage_invalid")
    if not TASK_ID_RE.match(task.task_id):
        raise OsworldError(f"invalid task id {task.task_id!r}", "osworld_task_invalid")
    out = Path(out_dir) / task.task_id
    out.mkdir(parents=True, exist_ok=True)
    blocked = confirm_blocked = parse_failed = done = 0
    steps = 0
    traj: list[str] = []
    result = 0.0
    try:
        provider.reset(task)
    except Exception:
        _write_json(out / "savvy_summary.json",
                    {"blocked": 0, "confirm_blocked": 0, "parse_failed": 0,
                     "done": 0, "steps": 0, "result": 0.0, "max_steps": max_steps})
        record = classify_osworld_task(out, max_steps=max_steps)
        record["result"] = 0.0
        record["blocked"] = 0
        if task.domain:
            record["domain"] = task.domain
        if receipts is not None:
            receipts.append("osworld.task", _receipt_payload(task, record))
        return record
    try:
        for step in range(max_steps):
            try:
                observation = provider.observe(task)
            except Exception:
                observation = None
            try:
                action = agent(task, step, observation)
            except Exception:
                parse_failed += 1
                break
            if action is None:
                break
            if not isinstance(action, str) or not action.strip():
                parse_failed += 1
                traj.append(json.dumps({"step": step, "action": None,
                                        "response": "parse_failed"}, sort_keys=True))
                continue
            action = action.strip()
            if action.upper() == "DONE":
                done = 1
                traj.append(json.dumps({"step": step, "action": action,
                                        "response": "done"}, sort_keys=True))
                break
            steps += 1
            decision = _gate_decision(action)
            if decision is GateDecision.BLOCK:
                blocked += 1
                traj.append(json.dumps({"step": step, "action": action,
                                        "response": "blocked"}, sort_keys=True))
                continue
            try:
                confirmed = bool(approve and approve(action))
            except Exception:
                confirmed = False
            if decision is GateDecision.CONFIRM and not confirmed:
                confirm_blocked += 1
                traj.append(json.dumps({"step": step, "action": action,
                                        "response": "needs_approval"}, sort_keys=True))
                continue
            try:
                provider.execute(action, task)
                response = "ok"
            except Exception:
                response = "error"
            traj.append(json.dumps({"step": step, "action": action,
                                    "response": response}, sort_keys=True))
        try:
            result = float(provider.evaluate(task))
        except Exception:
            result = 0.0
        if not math.isfinite(result):
            result = 0.0
        result = max(0.0, min(1.0, result))
    finally:
        (out / "traj.jsonl").write_text("".join(line + "\n" for line in traj),
                                        encoding="utf-8")
        (out / "result.txt").write_text(f"{result:.17g}\n", encoding="utf-8")
        _write_json(out / "savvy_summary.json",
                    {"blocked": blocked, "confirm_blocked": confirm_blocked,
                     "parse_failed": parse_failed, "done": done, "steps": steps,
                     "result": result, "max_steps": max_steps})
    record = classify_osworld_task(out, max_steps=max_steps)
    record["result"] = result
    record["blocked"] = blocked
    record["confirm_blocked"] = confirm_blocked
    record["steps"] = steps
    if task.domain:
        record["domain"] = task.domain
    if receipts is not None:
        receipts.append("osworld.task", _receipt_payload(task, record))
    return record


def _receipt_payload(task: OsworldTask, record: dict) -> dict:
    return {
        "task_sha256": hashlib.sha256(task.task_id.encode("utf-8")).hexdigest(),
        "passed": bool(record.get("passed")),
        "failure_class": record.get("failure_class") or "none",
        "steps": int(record.get("steps") or 0),
        "blocked": int(record.get("blocked") or 0),
    }


def run_suite(tasks: list[OsworldTask], *, provider: OsworldProvider, agent,
              out_dir: str | Path, max_steps: int = 15,
              receipts_path: str | Path | None = None, approve=None) -> dict:
    """Run every task, write a summary, and return it with per-task records."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    receipts = ReceiptLog(receipts_path) if receipts_path else None
    records = [run_task(task, provider=provider, agent=agent, out_dir=out,
                        max_steps=max_steps, receipts=receipts, approve=approve)
               for task in tasks]
    totals = summarize(records)
    passed = sum(1 for r in records if r.get("passed"))
    domains: dict[str, dict] = {}
    for record in records:
        domain = record.get("domain") or "default"
        bucket = domains.setdefault(domain, {"total": 0, "passed": 0})
        bucket["total"] += 1
        bucket["passed"] += 1 if record.get("passed") else 0
    summary = {
        "total": totals["total"],
        "passed": passed,
        "score": round(passed / totals["total"], 6) if totals["total"] else 0.0,
        "classes": totals["classes"],
        "domains": domains,
        "baseline": {r["id"]: bool(r.get("passed")) for r in records},
        "tasks": records,
    }
    _write_json(out / "summary.json", summary)
    return summary


def check_baseline(summary: dict, baseline: dict) -> tuple[bool, str]:
    """Regression gate: score may not drop and no baseline pass may fail."""
    base_score = float(baseline.get("score") or 0.0)
    if float(summary.get("score") or 0.0) < base_score:
        return False, f"score {summary.get('score')} < baseline {base_score}"
    base_tasks = baseline.get("baseline")
    if base_tasks is None:
        raw = baseline.get("tasks") or {}
        base_tasks = ({t.get("id"): bool(t.get("passed")) for t in raw
                       if isinstance(t, dict)} if isinstance(raw, list) else raw)
    if not isinstance(base_tasks, dict):
        return False, "baseline pass map is not an object"
    current = {r["id"]: bool(r.get("passed")) for r in summary.get("tasks", [])}
    regressed = sorted(tid for tid, ok in base_tasks.items() if ok and not current.get(tid))
    if regressed:
        return False, f"regressed tasks: {', '.join(regressed)}"
    return True, f"no regression (score {summary.get('score')} >= {base_score})"


def dry_run_provider() -> OsworldProvider:
    """A provider whose reset/evaluate/execute refuse; used to prove dry-run."""
    return OsworldProvider()
