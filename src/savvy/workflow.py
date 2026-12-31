"""Bounded workflow / block orchestration: actions, conditionals, loops and HTTP.

A workflow is a list of step dicts:

* ``{"kind": "action", "action": {"kind": "click", "target": "10,20"}}`` — a
  gate-classified Savvy action; ``BLOCK`` stops the workflow, ``CONFIRM`` needs
  an approval, and a dry run only plans it.
* ``{"kind": "if", "cond": {...}, "then": [...], "else": [...]}`` — branch on a
  condition (``eq``, ``ne``, ``gt``, ``contains``, ``truthy``, ``not``,
  ``and``, ``or`` or a bare value).
* ``{"kind": "loop", "times": N, "steps": [...]}`` or
  ``{"kind": "loop", "while": {...}, "max": N, "steps": [...]}`` — a bounded
  loop; a ``while`` loop that never turns false fails closed.
* ``{"kind": "http", "method": "GET", "url": "https://...", "save": "name"}``
  — an egress-guarded HTTP request through an injected fetcher; the runner
  never opens a socket itself.
* ``{"kind": "set", "name": "x", "value": ...}`` — bind a variable; ``$x`` or
  ``${x}`` resolves it in a condition, URL, header or body.

Nothing dispatches without injected callables and a live mode: with no
``acts``/``fetch`` (or in ``DRY_RUN``) every leaf step is planned. Loop
iterations, total steps and nesting depth are bounded; receipts are hash-only
``workflow.step`` records (step index, kind, status and SHA-256 of the step
JSON) and never carry raw text, URLs or response bodies.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .egress import EgressDecision, EgressGuard
from .gate import Action, ActuationMode, GateDecision, classify, mode_allows
from .receipts import ReceiptLog

MAX_STEPS = 200
MAX_ITERATIONS = 100
MAX_DEPTH = 8
MAX_VARS = 64
DEFAULT_WHILE_MAX = 10
MAX_BODY_CHARS = 64 * 1024

_STEP_KINDS = frozenset({"action", "if", "loop", "http", "set"})
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_VAR_RE = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")
_SUB_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONDS = frozenset({"eq", "ne", "gt", "contains", "truthy", "not", "and", "or"})


class WorkflowError(ValueError):
    """Typed failure: invalid workflow document or runner configuration."""

    code = "workflow_error"


class WorkflowStop(Exception):
    """Internal unwind carrying the terminal status of a failed workflow."""

    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _sha(obj: Any) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, default=str).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _require_int(value: Any, name: str, low: int, high: int) -> int:
    if (isinstance(value, bool) or not isinstance(value, int)
            or not low <= value <= high):
        raise WorkflowError(f"{name} must be an integer in {low}..{high}, got {value!r}")
    return value


def _validate_cond(cond: Any) -> None:
    if isinstance(cond, (bool, int, float, str)) or cond is None:
        return
    if not isinstance(cond, Mapping) or len(cond) != 1:
        raise WorkflowError("condition must be a bare value or a single-key object")
    op, arg = next(iter(cond.items()))
    if op not in _CONDS:
        raise WorkflowError(f"unknown condition operator {op!r}")
    if op in ("not",):
        _validate_cond(arg)
    elif op in ("and", "or"):
        if not isinstance(arg, list) or not arg:
            raise WorkflowError(f"condition {op!r} needs a non-empty list")
        for item in arg:
            _validate_cond(item)
    elif op == "truthy":
        _validate_cond(arg)
    else:
        if not isinstance(arg, list) or len(arg) != 2:
            raise WorkflowError(f"condition {op!r} needs a two-item list")
        _validate_cond(arg[0])


def _validate_steps(steps: Any, depth: int = 0) -> tuple[int, int]:
    """Validate a step list; return (leaf count, max depth)."""
    if depth > MAX_DEPTH:
        raise WorkflowError(f"workflow nesting exceeds {MAX_DEPTH}")
    if not isinstance(steps, list):
        raise WorkflowError("steps must be a list")
    leaves = 0
    max_depth = depth
    for step in steps:
        if not isinstance(step, Mapping):
            raise WorkflowError("each step must be an object")
        kind = step.get("kind")
        if kind not in _STEP_KINDS:
            raise WorkflowError(f"unknown step kind {kind!r}")
        if kind == "action":
            action = step.get("action")
            if not isinstance(action, Mapping) or not isinstance(action.get("kind"), str) \
                    or not action.get("kind"):
                raise WorkflowError("action step needs an 'action' object with a 'kind'")
            for key in ("text", "target"):
                if key in action and not isinstance(action[key], str):
                    raise WorkflowError(f"action {key} must be a string")
            leaves += 1
        elif kind == "set":
            name = step.get("name")
            if not isinstance(name, str) or not _NAME_RE.match(name):
                raise WorkflowError(f"set needs a valid variable name, got {name!r}")
            leaves += 1
        elif kind == "http":
            method = step.get("method", "GET")
            if not isinstance(method, str) or method.upper() not in _METHODS:
                raise WorkflowError(f"unsupported HTTP method {method!r}")
            url = step.get("url")
            if not isinstance(url, str) or not url.strip():
                raise WorkflowError("http needs a non-empty 'url' string")
            for key in ("headers",):
                if key in step and not isinstance(step[key], Mapping):
                    raise WorkflowError("http headers must be an object")
            save = step.get("save")
            if save is not None and (not isinstance(save, str) or not _NAME_RE.match(save)):
                raise WorkflowError(f"http save must be a variable name, got {save!r}")
            leaves += 1
        elif kind == "if":
            if "cond" not in step:
                raise WorkflowError("if needs a 'cond'")
            _validate_cond(step["cond"])
            then_leaves, then_depth = _validate_steps(step.get("then", []), depth + 1)
            else_leaves, else_depth = _validate_steps(step.get("else", []), depth + 1)
            leaves += then_leaves + else_leaves
            max_depth = max(max_depth, then_depth, else_depth)
        elif kind == "loop":
            has_times = "times" in step
            has_while = "while" in step
            if has_times == has_while:
                raise WorkflowError("loop needs exactly one of 'times' or 'while'")
            if has_times:
                _require_int(step["times"], "times", 0, MAX_ITERATIONS)
            else:
                _validate_cond(step["while"])
                _require_int(step.get("max", DEFAULT_WHILE_MAX), "max", 1, MAX_ITERATIONS)
            index_var = step.get("index_var")
            if index_var is not None and (not isinstance(index_var, str)
                                          or not _NAME_RE.match(index_var)):
                raise WorkflowError(f"index_var must be a variable name, got {index_var!r}")
            body_leaves, body_depth = _validate_steps(step["steps"], depth + 1)
            leaves += body_leaves
            max_depth = max(max_depth, body_depth)
    return leaves, max_depth


def validate_workflow(steps: Any) -> dict:
    """Validate a workflow and return a summary (never executes anything)."""
    leaves, depth = _validate_steps(steps)
    kinds: dict[str, int] = {}
    for step in steps:
        kinds[step["kind"]] = kinds.get(step["kind"], 0) + 1
    return {"steps": len(steps), "leaf_steps": leaves, "max_depth": depth,
            "kinds": kinds}


def _resolve(value: Any, variables: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        match = _VAR_RE.match(value)
        if match is not None:
            return variables.get(match.group(1) or match.group(2))
        if "$" in value:
            return _SUB_RE.sub(
                lambda hit: str(variables.get(hit.group(1) or hit.group(2), "")),
                value)
    return value


def _truthy(cond: Any, variables: Mapping[str, Any]) -> bool:
    if not isinstance(cond, Mapping):
        return bool(_resolve(cond, variables))
    op, arg = next(iter(cond.items()))
    if op == "and":
        return all(_truthy(item, variables) for item in arg)
    if op == "or":
        return any(_truthy(item, variables) for item in arg)
    if op == "not":
        return not _truthy(arg, variables)
    if op == "truthy":
        return bool(_resolve(arg, variables))
    left = _resolve(arg[0], variables)
    right = _resolve(arg[1], variables)
    if op == "eq":
        return left == right
    if op == "ne":
        return left != right
    if op == "gt":
        try:
            return left > right
        except TypeError:
            return False
    if op == "contains":
        try:
            return right in left
        except TypeError:
            return False
    return False


@dataclass
class WorkflowOutcome:
    index: int
    kind: str
    status: str
    detail: str = ""


@dataclass
class _State:
    steps_run: int = 0
    executed: int = 0
    planned: int = 0


class WorkflowRunner:
    """Run or plan a workflow with injected action and HTTP dispatchers.

    ``acts`` receives a gate-classified :class:`~savvy.gate.Action` and returns
    a dict (``{"ok": True}`` / ``{"status": "executed"}`` on success).
    ``fetch`` receives ``{"method", "url", "headers", "body"}`` and returns a
    dict with an int ``status`` (and optional ``body``/``headers``). With no
    callable, or in ``ActuationMode.DRY_RUN``, leaf steps are planned only.
    """

    def __init__(
        self,
        *,
        acts: Callable[[Action], Any] | None = None,
        fetch: Callable[[dict], Any] | None = None,
        approval: Any | None = None,
        mode: ActuationMode = ActuationMode.DRY_RUN,
        egress: EgressGuard | None = None,
        receipts: ReceiptLog | None = None,
        budget: int = MAX_STEPS,
        max_iterations: int = MAX_ITERATIONS,
    ) -> None:
        if not isinstance(mode, ActuationMode):
            raise WorkflowError("mode must be an ActuationMode")
        if acts is not None and not callable(acts):
            raise WorkflowError("acts must be callable")
        if fetch is not None and not callable(fetch):
            raise WorkflowError("fetch must be callable")
        self.acts = acts
        self.fetch = fetch
        self.approval = approval
        self.mode = mode
        self.egress = egress if egress is not None else EgressGuard()
        self.receipts = receipts
        self.budget = _require_int(budget, "budget", 1, MAX_STEPS)
        self.max_iterations = _require_int(max_iterations, "max_iterations", 1,
                                           MAX_ITERATIONS)
        self.variables: dict[str, Any] = {}
        self.outcomes: list[WorkflowOutcome] = []
        self._state = _State()

    @property
    def _approved(self) -> bool:
        return self.approval is not None and bool(
            getattr(self.approval, "granted", True))

    @property
    def _live(self) -> bool:
        return self.mode in (ActuationMode.BACKGROUND, ActuationMode.DRIVE)

    def _receipt(self, index: int, kind: str, status: str, step: Any) -> None:
        if self.receipts is not None:
            self.receipts.append("workflow.step", {
                "step": index,
                "kind": kind,
                "status": status,
                "input_sha256": _sha(step),
            })

    def _record(self, index: int, kind: str, status: str, detail: str = "",
                step: Any = None) -> None:
        self.outcomes.append(WorkflowOutcome(index, kind, status, detail))
        self._receipt(index, kind, status, step if step is not None else {})

    def _spend(self, index: int, kind: str) -> None:
        self._state.steps_run += 1
        if self._state.steps_run > self.budget:
            self._record(index, kind, "budget_exceeded",
                         f"step budget {self.budget} exceeded")
            raise WorkflowStop("budget_exceeded",
                               f"step budget {self.budget} exceeded")

    def run(self, steps: Any) -> dict:
        """Validate and run a workflow; returns a status summary."""
        summary = validate_workflow(steps)
        try:
            self._run_steps(steps)
            status = "ok"
        except WorkflowStop as stop:
            status = stop.status
        return {
            "status": status,
            "steps": self._state.steps_run,
            "executed": self._state.executed,
            "planned": self._state.planned,
            "leaf_steps": summary["leaf_steps"],
            "receipts": len(self.outcomes),
            "outcomes": [o.__dict__ for o in self.outcomes],
            "variables": dict(self.variables),
        }

    def _run_steps(self, steps: list) -> None:
        for step in steps:
            self._run_step(step)

    def _run_step(self, step: Mapping[str, Any]) -> None:
        kind = step["kind"]
        index = self._state.steps_run
        self._spend(index, kind)
        if kind == "action":
            self._run_action(index, step)
        elif kind == "set":
            self._run_set(index, step)
        elif kind == "http":
            self._run_http(index, step)
        elif kind == "if":
            branch = step.get("then", []) if _truthy(step["cond"], self.variables) \
                else step.get("else", [])
            self._record(index, kind, "executed", "branch taken", step)
            self._run_steps(branch)
        elif kind == "loop":
            self._run_loop(index, step)

    def _set_var(self, name: str, value: Any) -> None:
        if name not in self.variables and len(self.variables) >= MAX_VARS:
            raise WorkflowStop("error", f"variable limit {MAX_VARS} exceeded")
        self.variables[name] = value

    def _run_set(self, index: int, step: Mapping[str, Any]) -> None:
        self._set_var(step["name"], _resolve(step.get("value"), self.variables))
        self._state.executed += 1
        self._record(index, "set", "executed", "", step)

    def _run_action(self, index: int, step: Mapping[str, Any]) -> None:
        raw = step["action"]
        action = Action(kind=str(raw.get("kind", "")), text=str(raw.get("text", "")),
                        target=str(raw.get("target", "")))
        _risk, decision, reason = classify(action)
        if decision is GateDecision.BLOCK:
            self._record(index, "action", "blocked", reason, step)
            raise WorkflowStop("blocked", reason)
        if decision is GateDecision.CONFIRM and not self._approved:
            self._record(index, "action", "needs_approval", reason, step)
            raise WorkflowStop("needs_approval", reason)
        if not mode_allows(self.mode, action):
            detail = f"mode {self.mode.value} forbids {action.kind}"
            self._record(index, "action", "blocked", detail, step)
            raise WorkflowStop("blocked", detail)
        if not self._live or self.acts is None:
            self._state.planned += 1
            self._record(index, "action", "planned", "", step)
            return
        try:
            result = self.acts(action)
        except Exception as exc:  # fail closed: a raising dispatcher is an error
            detail = f"dispatch failed: {type(exc).__name__}"
            self._record(index, "action", "error", detail, step)
            raise WorkflowStop("error", detail) from exc
        if not isinstance(result, Mapping):
            result = {"ok": True}
        ok = result.get("ok", result.get("status") in ("executed", "ok", "done"))
        if not ok:
            detail = str(result.get("reason") or result.get("status") or "dispatch failed")
            self._record(index, "action", "error", detail, step)
            raise WorkflowStop("error", detail)
        self._state.executed += 1
        self._record(index, "action", "executed", "", step)

    def _run_http(self, index: int, step: Mapping[str, Any]) -> None:
        method = str(step.get("method", "GET")).upper()
        url = _resolve(str(step["url"]).strip(), self.variables)
        if not isinstance(url, str) or not url:
            detail = "http url did not resolve to a string"
            self._record(index, "http", "blocked", detail, step)
            raise WorkflowStop("blocked", detail)
        verdict = self.egress.check_url(url)
        if verdict.decision is EgressDecision.BLOCKED:
            self._record(index, "http", "blocked", verdict.block_reason(), step)
            raise WorkflowStop("blocked", verdict.block_reason())
        if verdict.decision is EgressDecision.APPROVAL_REQUIRED and not self._approved:
            self._record(index, "http", "needs_approval", verdict.approval_reason(), step)
            raise WorkflowStop("needs_approval", verdict.approval_reason())
        headers = {str(k): str(_resolve(v, self.variables))
                   for k, v in (step.get("headers") or {}).items()}
        body = _resolve(step.get("body"), self.variables)
        request = {"method": method, "url": url, "headers": headers, "body": body}
        if not self._live or self.fetch is None:
            self._state.planned += 1
            self._record(index, "http", "planned", "", step)
            return
        try:
            response = self.fetch(request)
        except Exception as exc:
            detail = f"fetch failed: {type(exc).__name__}"
            self._record(index, "http", "error", detail, step)
            raise WorkflowStop("error", detail) from exc
        if not isinstance(response, Mapping) or not isinstance(response.get("status"), int):
            detail = "fetch returned no integer status"
            self._record(index, "http", "error", detail, step)
            raise WorkflowStop("error", detail)
        status_code = int(response["status"])
        if not 200 <= status_code < 300:
            detail = f"http status {status_code}"
            self._record(index, "http", "error", detail, step)
            raise WorkflowStop("error", detail)
        saved = step.get("save")
        if saved is not None:
            body_text = response.get("body", "")
            if not isinstance(body_text, str):
                body_text = ""
            self._set_var(saved, body_text[:MAX_BODY_CHARS])
        self._state.executed += 1
        self._record(index, "http", "executed", "", step)

    def _run_loop(self, index: int, step: Mapping[str, Any]) -> None:
        body = step["steps"]
        if "times" in step:
            count = _require_int(step["times"], "times", 0, self.max_iterations)
            for iteration in range(count):
                if step.get("index_var"):
                    self._set_var(step["index_var"], iteration)
                self._run_steps(body)
            self._record(index, "loop", "executed", f"times={count}", step)
            return
        limit = min(_require_int(step.get("max", DEFAULT_WHILE_MAX), "max",
                                 1, MAX_ITERATIONS), self.max_iterations)
        for iteration in range(limit):
            if not _truthy(step["while"], self.variables):
                self._record(index, "loop", "executed", f"iterations={iteration}", step)
                return
            if step.get("index_var"):
                self._set_var(step["index_var"], iteration)
            self._run_steps(body)
        if _truthy(step["while"], self.variables):
            detail = f"while loop hit max {limit} without turning false"
            self._record(index, "loop", "error", detail, step)
            raise WorkflowStop("error", detail)
        self._record(index, "loop", "executed", f"iterations={limit}", step)


__all__ = [
    "DEFAULT_WHILE_MAX", "MAX_BODY_CHARS", "MAX_DEPTH", "MAX_ITERATIONS",
    "MAX_STEPS", "MAX_VARS", "WorkflowError", "WorkflowOutcome", "WorkflowRunner",
    "validate_workflow",
]
