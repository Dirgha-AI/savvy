"""GUI-Actor-style grounding verifier: does this click match the instruction?

Before dispatch, GUI-Actor checks that the chosen element corresponds to the
instruction and that the click point lies on the element it claims to hit.
The judge is a pluggable transport (the planner's ``stream(messages, model)``
protocol), so any chat model can score the pair without being imported here.
The reply must be one JSON line ``{"match": 0..1, "reason": "..."}``; anything
unparseable fails closed. No model also fails closed (only READ passes through
``NoModelVerifier``), and a failed or missing verdict never allows a
SPEND/DESTRUCTIVE click. ``guarded_click`` composes this with the gate.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Protocol

from .click_verify import Verdict
from .gate import Action, GateDecision, Risk, classify
from .locate import Element
from .planner import Transport

DEFAULT_THRESHOLD = 0.5
_HARD_RISKS = frozenset({Risk.SPEND, Risk.DESTRUCTIVE})
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

_SYSTEM_PROMPT = (
    "You are GUI-Actor, a grounding verifier for GUI clicks. Decide whether the "
    "proposed click point/element corresponds to the instruction. "
    "Reply with exactly one JSON line, no prose and no code fence: "
    '{"match": <number 0..1>, "reason": "<short reason>"}'
)


@dataclass
class ClickCandidate:
    """One proposed click: what was asked, where, and the action it encodes."""

    instruction: str
    element: Element | None
    point: tuple[int, int] | None
    action: Action


class CandidateVerifier(Protocol):
    """Anything that can judge a click candidate before dispatch."""

    def verify(self, candidate: ClickCandidate) -> Verdict: ...


def _ref(element: Element | None) -> int | None:
    return element.ref if element is not None else None


def _fail(message: str, element: Element | None, risk: Risk) -> Verdict:
    return Verdict(ok=False, reason=f"{risk.value} risk: {message}",
                   element_ref=_ref(element), confidence=0.0)


def _containment(candidate: ClickCandidate) -> str:
    """Whether the click point is inside the element's bounds, when knowable."""
    if (candidate.point is None or candidate.element is None
            or candidate.element.bounds is None):
        return "unknown"
    x, y = candidate.point
    bx, by, bw, bh = candidate.element.bounds
    return "inside" if bx <= x < bx + bw and by <= y < by + bh else "outside"


def _messages(candidate: ClickCandidate) -> list[dict]:
    action = candidate.action
    details = [f"kind={action.kind}"]
    if action.text:
        details.append(f"text={action.text!r}")
    if action.target:
        details.append(f"target={action.target!r}")
    element = candidate.element
    if element is None:
        target = "none (pixel point only)"
    else:
        bounds = "no bounds" if element.bounds is None else f"bounds={element.bounds}"
        target = (f'#{element.ref} {element.role} "{element.name}" '
                  f"{bounds} enabled={element.enabled}")
    point = "none" if candidate.point is None else f"({candidate.point[0]}, {candidate.point[1]})"
    user = "\n".join([
        f"Instruction: {candidate.instruction}",
        f"Proposed action: {' '.join(details)}",
        f"Click point: {point}",
        f"Element: {target}",
        f"Point containment: {_containment(candidate)}",
        "Judge element-instruction correspondence and point containment, "
        "then score match 0..1.",
    ])
    return [{"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user}]


def _parse_reply(text: str) -> tuple[float, str] | None:
    """Extract (match, reason) from a tolerant reply; None means fail closed."""
    text = (text or "").strip()
    if not text:
        return None
    candidates = [text]
    candidates.extend(block.strip() for block in _FENCE_RE.findall(text))
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for raw in candidates:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        score = data.get("match")
        if isinstance(score, bool):
            continue
        try:
            value = float(score)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            continue
        reason = data.get("reason")
        return value, reason.strip() if isinstance(reason, str) else ""
    return None


class GuiActorVerifier:
    """Grounding judge over an injected transport; bad replies fail closed."""

    def __init__(self, transport: Transport | None, model: str,
                 threshold: float = DEFAULT_THRESHOLD):
        self.transport = transport
        self.model = model
        self.threshold = float(threshold)

    def verify(self, candidate: ClickCandidate) -> Verdict:
        risk, decision, gate_reason = classify(candidate.action)
        if decision is GateDecision.BLOCK:
            return _fail(f"gate blocks this action ({gate_reason})",
                         candidate.element, risk)
        if self.transport is None:
            return _fail("no verifier model configured", candidate.element, risk)
        try:
            text = "".join(
                chunk for chunk in self.transport.stream(
                    _messages(candidate), self.model) if chunk)
        except Exception as exc:  # a transport failure is a failed verdict
            return _fail(f"verifier transport error: {exc}",
                         candidate.element, risk)
        parsed = _parse_reply(text)
        if parsed is None:
            return _fail('verifier reply was not a JSON line with "match" 0..1',
                         candidate.element, risk)
        score, reason = parsed
        ok = score >= self.threshold
        reason = reason or "no reason given"
        verdict = Verdict(
            ok=ok,
            reason=(f"match {score:.2f} {'>=' if ok else '<'} "
                    f"threshold {self.threshold:.2f}: {reason}"),
            element_ref=_ref(candidate.element), confidence=score)
        if not ok and risk in _HARD_RISKS:
            return _fail(verdict.reason, candidate.element, risk)
        return verdict


class NoModelVerifier:
    """Fallback with no grounding model: READ passes, everything else fails."""

    def verify(self, candidate: ClickCandidate) -> Verdict:
        risk, decision, gate_reason = classify(candidate.action)
        if decision is GateDecision.BLOCK:
            return _fail(f"gate blocks this action ({gate_reason})",
                         candidate.element, risk)
        if risk is Risk.READ:
            return Verdict(ok=True, reason="read action: no model needed",
                           element_ref=_ref(candidate.element), confidence=0.0)
        return _fail("no verifier model configured", candidate.element, risk)


@dataclass(frozen=True)
class GuardResult:
    """guarded_click's decision plus the reason it was reached."""

    decision: GateDecision
    reason: str


def guard_click(candidate: ClickCandidate,
                verifier: CandidateVerifier) -> GuardResult:
    """Classify first; a write-or-worse click needs the verifier before ALLOW."""
    risk, decision, gate_reason = classify(candidate.action)
    if decision is GateDecision.BLOCK:
        return GuardResult(GateDecision.BLOCK, gate_reason)
    if risk is Risk.READ:
        return GuardResult(decision, gate_reason)
    try:
        verdict = verifier.verify(candidate)
    except Exception as exc:  # a broken verifier is a failed verifier
        verdict = Verdict(ok=False, reason=f"verifier error: {exc}",
                          element_ref=_ref(candidate.element))
    if verdict.ok:
        return GuardResult(decision, f"{gate_reason}; verifier accepted ({verdict.reason})")
    if risk in _HARD_RISKS:
        return GuardResult(GateDecision.BLOCK,
                           f"{risk.value} action blocked: {verdict.reason}")
    if decision is GateDecision.CONFIRM:
        return GuardResult(GateDecision.BLOCK, f"verification failed: {verdict.reason}")
    return GuardResult(GateDecision.CONFIRM,
                       f"verification failed; human confirmation required: {verdict.reason}")


def guarded_click(candidate: ClickCandidate,
                  verifier: CandidateVerifier) -> GateDecision:
    """The decision alone; use guard_click when the reason matters too."""
    return guard_click(candidate, verifier).decision
