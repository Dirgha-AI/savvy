"""Browser as a first-class Savvy device, driven at the DOM level.

Real: click/fill/snapshot through the injected BrowserDom-like driver.
Not real: OS-level browser control (windows, tabs, native dialogs).
Every action passes the safety gate first: BLOCK never reaches the DOM,
CONFIRM needs an Approval, unknown kinds and driver errors fail closed.
Modes mirror ActuationMode: DRY_RUN records the intended call, live modes
(BACKGROUND/DRIVE) perform it. Target is an element ref: "3", "#3", "ref:3".
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .devices import DeviceOutcome
from .gate import Action, ActuationMode, GateDecision, classify, mode_allows

__all__ = ["Approval", "BrowserDevice", "BrowserDom", "BrowserOutcome"]

_LIVE_MODES = frozenset({ActuationMode.BACKGROUND, ActuationMode.DRIVE})
_SNAPSHOT_KINDS = frozenset({"read", "observe"})
_CLICK_KINDS = frozenset({"click", "tap"})


class BrowserDom(Protocol):
    """The slice of ``browser_dom.DomDriver`` this device needs."""

    def click(self, ref: int) -> dict: ...
    def fill(self, ref: int, text: str) -> dict: ...
    def snapshot(self) -> list[dict]: ...


@dataclass(frozen=True)
class Approval:
    """Human approval for a CONFIRM-gated action; ``granted=False`` refuses."""

    granted: bool = True
    note: str = ""


@dataclass(frozen=True)
class BrowserOutcome:
    """One browser action's result; ``calls`` is what was invoked or planned."""

    status: str  # executed | dry_run | needs_approval | blocked | error
    kind: str
    outcome: DeviceOutcome = DeviceOutcome.DONE
    reason: str = ""
    result: Any = None
    calls: tuple[tuple[str, dict], ...] = ()


def _ref(target: str) -> int:
    """Element ref from a target string: ``3``, ``#3`` or ``ref:3``."""
    text = (target or "").strip()
    if text.startswith("ref:"):
        text = text[4:].strip()
    text = text.lstrip("#")
    if not text.isdigit():
        raise ValueError(f"target {target!r} is not an element ref")
    return int(text)


def _snapshot_text(elements: list[dict]) -> str:
    """Render a normalized element list as planner-readable lines."""
    lines = []
    for element in elements:
        line = (f"#{element.get('ref', '?')} {element.get('role', '?')} "
                f"{element.get('name', '')!r}")
        if element.get("value"):
            line += f" value={element['value']!r}"
        if element.get("enabled") is False:
            line += " (disabled)"
        lines.append(line)
    return "\n".join(lines)


class BrowserDevice:
    """Actuate one browser action through an injected DOM driver.

    ``log`` is an optional callable (or list) that receives one line per step.
    """

    def __init__(self, dom: BrowserDom,
                 log: Callable[[str], None] | list[str] | None = None,
                 mode: ActuationMode = ActuationMode.DRY_RUN) -> None:
        self.dom = dom
        self.log = log
        self.mode = ActuationMode(mode)
        self.planned: list[tuple[str, dict]] = []
        self.history: list[BrowserOutcome] = []

    def act(self, action: Action, approval: Approval | None = None) -> BrowserOutcome:
        """Gate, plan or perform one action; a dom failure is an outcome, not a raise."""
        _risk, decision, gate_reason = classify(action)
        if decision is GateDecision.BLOCK:
            return self._finish("blocked", action, reason=gate_reason,
                                outcome=DeviceOutcome.LAUNCH_REFUSED)
        approved = approval is not None and getattr(approval, "granted", True)
        if decision is GateDecision.CONFIRM and not approved:
            return self._finish("needs_approval", action,
                                reason=f"{gate_reason}; pass an Approval",
                                outcome=DeviceOutcome.NEEDS_HANDOVER)
        if not mode_allows(self.mode, action):
            return self._finish("blocked", action,
                                reason=f"mode {self.mode.value} forbids {action.kind}",
                                outcome=DeviceOutcome.UNSUPPORTED)
        try:
            method, params = self._operation(action)
        except ValueError as exc:
            return self._finish("blocked", action, reason=str(exc),
                                outcome=DeviceOutcome.UNSUPPORTED)
        if self.mode not in _LIVE_MODES:
            self.planned.append((method, params))
            return self._finish("dry_run", action,
                                reason=f"{self.mode.value}: nothing dispatched",
                                calls=((method, params),))
        return self._perform(action, method, params)

    # -- internals ---------------------------------------------------------

    def _operation(self, action: Action) -> tuple[str, dict]:
        """Action -> the exact dom call it means; unknown kinds raise."""
        if action.kind in _CLICK_KINDS:
            return "click", {"ref": _ref(action.target)}
        if action.kind == "type":
            if not action.text:
                raise ValueError("type needs text")
            return "fill", {"ref": _ref(action.target), "text": action.text}
        if action.kind in _SNAPSHOT_KINDS:
            return "snapshot", {}
        raise ValueError(f"unsupported action kind {action.kind!r}")

    def _perform(self, action: Action, method: str, params: dict) -> BrowserOutcome:
        calls = ((method, params),)
        try:
            if method == "snapshot":
                value = _snapshot_text(self.dom.snapshot() or [])
            elif method == "click":
                value = self.dom.click(params["ref"])
            else:
                value = self.dom.fill(params["ref"], params["text"])
        except Exception as exc:  # fail closed: a dom error is an outcome, not a crash
            return self._finish("error", action, reason=f"dom error: {exc}",
                                outcome=DeviceOutcome.UNSUPPORTED, calls=calls)
        return self._finish("executed", action, reason="dispatched",
                            result=value, calls=calls)

    def _finish(self, status: str, action: Action, *,
                outcome: DeviceOutcome = DeviceOutcome.DONE, reason: str = "",
                result: Any = None,
                calls: tuple[tuple[str, dict], ...] = ()) -> BrowserOutcome:
        record = BrowserOutcome(status=status, kind=action.kind, outcome=outcome,
                                reason=reason, result=result, calls=tuple(calls))
        self.history.append(record)
        self._log(f"{status} {action.kind}: {reason}")
        return record

    def _log(self, message: str) -> None:
        if self.log is None:
            return
        if callable(self.log):
            self.log(message)
        else:
            self.log.append(message)
