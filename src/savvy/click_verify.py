"""Pre-action verification: is this point really the intended control?

Grounding a click is not the same as trusting it. Before a write or spend
click lands, the proposed point is checked against the element the planner
meant to hit (the coordinate-free grounding row from locate.py). A verifier
answers one question -- accept or reject, with a confidence and a reason --
so the caller can fail closed instead of clicking blind:

    verdict = GeometryVerifier().verify((x, y), element)
    require_ok(verdict, "spend")      # raises unless verified

Three verifiers ship here: a deterministic geometric one (inside the bounds,
or within a small tolerance ring of them), a thin wrapper for a future
learned scorer (``ModelVerifier`` takes the score function, no model import),
and a composite that keeps the most confident acceptance and fails closed
when nothing accepts. Verdicts are pure functions of their inputs.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Protocol

from .locate import Element

DEFAULT_TOLERANCE = 12.0
NEAR_EDGE_MIN = 0.5
NEAR_EDGE_MAX = 0.9
DEFAULT_THRESHOLD = 0.5

# Kinds that never mutate anything, so a target does not need verifying.
_NO_VERIFY_KINDS = frozenset(
    {"read", "guide", "point", "say", "done", "wait", "observe"})


class VerificationError(RuntimeError):
    """A mutating action was proposed against a target the verifier rejected."""


@dataclass
class Verdict:
    """One verifier's answer: accept or reject, why, for which element, how sure."""

    ok: bool
    reason: str
    element_ref: int | None = None
    confidence: float = 0.0


class Verifier(Protocol):
    """Anything that can accept or reject a point for a grounded element."""

    def verify(self, point: tuple[float, float],
               element: Element | None) -> Verdict: ...


def _ref(element: Element | None) -> int | None:
    return element.ref if element is not None else None


def _reject(reason: str, element: Element | None) -> Verdict:
    return Verdict(ok=False, reason=reason, element_ref=_ref(element),
                   confidence=0.0)


class GeometryVerifier:
    """Deterministic check of a point against an element's bounds.

    Inside the box is a confident accept. Just outside it -- within
    ``tolerance`` pixels of the edge -- is still accepted, because a click on
    the border hits the control, but with linearly decaying confidence
    (0.9 at the edge down to 0.5 at the tolerance limit). Anything further
    out, a disabled element, or no bounds at all is rejected.
    """

    def __init__(self, tolerance: float = DEFAULT_TOLERANCE):
        self.tolerance = max(0.0, float(tolerance))

    def verify(self, point: tuple[float, float],
               element: Element | None) -> Verdict:
        if element is None:
            return _reject("no element to verify against", None)
        if element.bounds is None:
            return _reject("element has no bounds", element)
        if not element.enabled:
            return _reject("element is disabled", element)
        px, py = float(point[0]), float(point[1])
        bx, by, bw, bh = element.bounds
        if bx <= px < bx + bw and by <= py < by + bh:
            return Verdict(ok=True, reason="point inside bounds",
                           element_ref=element.ref, confidence=1.0)
        # distance from the point to the nearest side of the box
        dx = max(bx - px, 0.0, px - (bx + bw))
        dy = max(by - py, 0.0, py - (by + bh))
        distance = math.hypot(dx, dy)
        if self.tolerance > 0 and distance <= self.tolerance:
            decay = distance / self.tolerance
            confidence = NEAR_EDGE_MAX - (NEAR_EDGE_MAX - NEAR_EDGE_MIN) * decay
            return Verdict(ok=True, reason="near edge",
                           element_ref=element.ref,
                           confidence=round(confidence, 4))
        return _reject(
            f"point {distance:.1f}px outside bounds (tolerance {self.tolerance:g})",
            element)


class BoundsVerifier:
    """Opt-in verifier for pixel-only models: accept a point inside the frame.

    Native pixel-only agents name a coordinate, not an element, so there is
    no element box to check against. This verifier accepts a finite point
    inside the observed frame ``[0, width) x [0, height)`` with a fixed
    confidence and rejects anything outside it. It is deliberately weaker
    than :class:`GeometryVerifier`; compose it explicitly
    (``CompositeVerifier(GeometryVerifier(), BoundsVerifier(w, h))``) when a
    pixel-only model is used without an element table.
    """

    def __init__(self, width: int, height: int, confidence: float = 0.5):
        self.width = int(width)
        self.height = int(height)
        if self.width <= 0 or self.height <= 0:
            raise ValueError("frame bounds must be positive")
        self.confidence = max(0.0, min(1.0, float(confidence)))

    def verify(self, point: tuple[float, float],
               element: Element | None) -> Verdict:
        try:
            px, py = float(point[0]), float(point[1])
        except (TypeError, ValueError, IndexError):
            return _reject("point is not a coordinate pair", element)
        if not (math.isfinite(px) and math.isfinite(py)):
            return _reject("point is not finite", element)
        if 0.0 <= px < self.width and 0.0 <= py < self.height:
            return Verdict(ok=True, reason="point inside frame bounds",
                           element_ref=_ref(element), confidence=self.confidence)
        return _reject(
            f"point ({px:g}, {py:g}) outside frame {self.width}x{self.height}", element)


class ModelVerifier:
    """Adapter for a learned scorer: ``score_fn(point, element) -> float``.

    The model is injected, never imported here, so a GUI-Actor-style scorer
    can be plugged in later without this module depending on it. A score at
    or above ``threshold`` accepts; anything else (including a missing
    element or a non-finite score) fails closed.
    """

    def __init__(self,
                 score_fn: Callable[[tuple[float, float], Element], float],
                 threshold: float = DEFAULT_THRESHOLD):
        self.score_fn = score_fn
        self.threshold = float(threshold)

    def verify(self, point: tuple[float, float],
               element: Element | None) -> Verdict:
        if element is None:
            return _reject("no element to score", None)
        raw = float(self.score_fn(point, element))
        score = 0.0 if not math.isfinite(raw) else max(0.0, min(1.0, raw))
        ok = score >= self.threshold
        reason = (f"model score {score:.2f} "
                  f"{'>=' if ok else '<'} threshold {self.threshold:.2f}")
        return Verdict(ok=ok, reason=reason, element_ref=element.ref,
                       confidence=score)


class CompositeVerifier:
    """Run several verifiers; keep the most confident acceptance.

    Order breaks ties and every verifier runs, so the best acceptance is
    known. If none accepts, the result fails closed and joins the reasons.
    """

    def __init__(self, *verifiers: Verifier):
        self.verifiers = tuple(verifiers)

    def verify(self, point: tuple[float, float],
               element: Element | None) -> Verdict:
        best: Verdict | None = None
        reasons: list[str] = []
        confidence = 0.0
        for verifier in self.verifiers:
            verdict = verifier.verify(point, element)
            confidence = max(confidence, verdict.confidence)
            if verdict.ok:
                if best is None or verdict.confidence > best.confidence:
                    best = verdict
            elif verdict.reason:
                reasons.append(verdict.reason)
        if best is not None:
            return best
        return Verdict(ok=False, reason="; ".join(reasons) or "no verifiers ran",
                       element_ref=_ref(element), confidence=confidence)


def require_ok(verdict: Verdict, action_kind: str) -> None:
    """Raise unless a mutating action's target was verified.

    Read/guide kinds are observations and pass untouched. Everything else --
    write, spend, destructive, click, or an unknown kind -- must be verified
    first: unknown kinds fail closed.
    """
    kind = getattr(action_kind, "value", action_kind)
    kind = str(kind or "").strip().lower()
    if kind in _NO_VERIFY_KINDS:
        return
    if not verdict.ok:
        raise VerificationError(
            f"{kind or 'action'} blocked: target not verified ({verdict.reason})")
