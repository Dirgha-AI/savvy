"""Before-click identity gate: prove the target is the planned one, freshly.

A grounded point is not enough for a mutating action. Before a live click,
type or other write is dispatched, the recorded plan -- window identity,
element identity, observation sequence and capture time -- is compared with a
*fresh* evidence snapshot taken by an injected provider. Anything that cannot
be proven (no provider, stale or backwards evidence, wrong window, missing,
disabled, renamed, moved or ambiguous target) fails closed with a fixed
reason code.

The checks are pure functions of the records: the provider is the only seam
that touches a driver or screen, so tests and embeddings inject fakes.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from .locate import Element, iou

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from .observe import Observation

#: Reason codes returned by IdentityGate.verify (``ok`` is the only accept).
IDENTITY_REASON_CODES = (
    "ok",
    "identity_unavailable",
    "stale_evidence",
    "wrong_window",
    "target_missing",
    "target_disabled",
    "target_changed",
    "target_moved",
    "ambiguous_target",
)


@dataclass(frozen=True)
class WindowIdentity:
    """Which application window a plan and fresh evidence must agree on."""

    app_id: str
    pid: int
    window_id: str
    title_sha256: str = ""
    origin: str = ""


@dataclass(frozen=True)
class ElementKey:
    """The planned element's identity and geometry (no mutable value)."""

    role: str
    name: str
    stable_id: str = ""
    bounds: tuple[int, int, int, int] | None = None
    source: str = ""


@dataclass(frozen=True)
class TargetContext:
    """A target recorded from one observation, to be checked before clicking."""

    window: WindowIdentity
    element: ElementKey
    frame_sha256: str
    observation_seq: int
    captured_at_ms: int


@dataclass(frozen=True)
class FreshEvidence:
    """A fresh snapshot from the context provider; error fails closed."""

    window: WindowIdentity | None
    elements: tuple[Element, ...]
    frame_sha256: str
    observation_seq: int
    captured_at_ms: int
    error: str | None = None


@dataclass(frozen=True)
class IdentityVerdict:
    """Identity gate answer: accept/reject, fixed reason code and detail."""

    ok: bool
    reason_code: str
    detail: str
    element_ref: int | None = None
    confidence: float = 0.0


class ContextProvider(Protocol):
    """Injected fresh-evidence source (one observation + window probe)."""

    def snapshot(self, *, timeout_ms: int = 500) -> FreshEvidence: ...


def _norm(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _stable_id(value) -> str:
    return str(value or "").strip()


def _frame_hash(obs: "Observation") -> str:
    if getattr(obs, "frame_sha256", ""):
        return obs.frame_sha256
    frame = getattr(obs, "frame", None)
    if frame:
        return hashlib.sha256(bytes(frame)).hexdigest()
    return ""


def _reject(reason_code: str, detail: str,
            element_ref: int | None = None) -> IdentityVerdict:
    return IdentityVerdict(ok=False, reason_code=reason_code, detail=detail,
                           element_ref=element_ref, confidence=0.0)


def _centre(bounds: tuple[int, int, int, int]) -> tuple[float, float]:
    x, y, w, h = bounds
    return (x + w / 2.0, y + h / 2.0)


def _move_px(a: tuple[int, int, int, int],
             b: tuple[int, int, int, int]) -> float:
    ax, ay = _centre(a)
    bx, by = _centre(b)
    return math.hypot(ax - bx, ay - by)


class IdentityGate:
    """Compare a planned target context against fresh evidence (fail closed).

    ``max_age_ms`` bounds how old the fresh evidence may be relative to the
    plan. ``min_iou`` and ``max_move_px`` bound geometry drift for an element
    matched by role/name (a stable id match still has to stay put). A
    duplicate match within tolerance is ``ambiguous_target``.
    """

    def __init__(self, provider: ContextProvider | None, *,
                 max_age_ms: int = 750, min_iou: float = 0.85,
                 max_move_px: float = 8.0) -> None:
        self.provider = provider
        self.max_age_ms = max(0, int(max_age_ms))
        self.min_iou = max(0.0, min(1.0, float(min_iou)))
        self.max_move_px = max(0.0, float(max_move_px))

    # -- planning ----------------------------------------------------------

    def capture_planned(self, obs: "Observation",
                        element: Element) -> TargetContext:
        """Record the planned target from one observation (no probes)."""
        window = getattr(obs, "window", None)
        if not isinstance(window, WindowIdentity):
            raise ValueError("observation has no window identity")
        if element is None:
            raise ValueError("planned element is required")
        key = ElementKey(
            role=element.role,
            name=element.name,
            stable_id=_stable_id(getattr(element, "stable_id", "")),
            bounds=tuple(element.bounds) if element.bounds is not None else None,
            source=element.source,
        )
        return TargetContext(
            window=window,
            element=key,
            frame_sha256=_frame_hash(obs),
            observation_seq=int(getattr(obs, "seq", 0)),
            captured_at_ms=int(getattr(obs, "captured_at_ms", 0)),
        )

    # -- verification ------------------------------------------------------

    def verify(self, planned: TargetContext,
               fresh: FreshEvidence | None = None) -> IdentityVerdict:
        """Verify ``planned`` against ``fresh`` (or a provider snapshot)."""
        if fresh is None:
            if self.provider is None:
                return _reject("identity_unavailable", "no context provider")
            try:
                fresh = self.provider.snapshot(timeout_ms=500)
            except Exception as exc:  # a raising provider fails closed
                return _reject(
                    "identity_unavailable",
                    f"provider error: {type(exc).__name__}: {exc}")
        if fresh is None:
            return _reject("identity_unavailable", "provider returned no evidence")
        if fresh.error:
            return _reject("identity_unavailable",
                           f"fresh evidence error: {fresh.error}")

        stale = self._staleness(planned, fresh)
        if stale is not None:
            return _reject("stale_evidence", stale)

        window_problem = self._window_problem(planned.window, fresh.window)
        if window_problem is not None:
            return _reject("wrong_window", window_problem)

        return self._match_element(planned.element, fresh.elements)

    # -- internals ---------------------------------------------------------

    def _staleness(self, planned: TargetContext,
                   fresh: FreshEvidence) -> str | None:
        if planned.captured_at_ms < 0 or fresh.captured_at_ms < 0:
            return "negative capture timestamp"
        if fresh.observation_seq < planned.observation_seq:
            return (f"observation sequence regressed "
                    f"({fresh.observation_seq} < {planned.observation_seq})")
        age = fresh.captured_at_ms - planned.captured_at_ms
        if age < 0:
            return f"clock moved backwards ({age}ms)"
        if age > self.max_age_ms:
            return f"evidence age {age}ms exceeds {self.max_age_ms}ms"
        return None

    @staticmethod
    def _window_problem(planned: WindowIdentity,
                        fresh: WindowIdentity | None) -> str | None:
        if fresh is None:
            return "fresh window identity missing"
        if not planned.app_id or not planned.window_id or planned.pid <= 0:
            return "planned window identity incomplete"
        if not fresh.app_id or not fresh.window_id or fresh.pid <= 0:
            return "fresh window identity incomplete"
        if planned.pid != fresh.pid:
            return f"pid mismatch ({planned.pid} != {fresh.pid})"
        if planned.app_id != fresh.app_id:
            return "app_id mismatch"
        if planned.window_id != fresh.window_id:
            return "window_id mismatch"
        if planned.origin != fresh.origin:
            return "origin mismatch"
        return None

    def _match_element(self, key: ElementKey,
                       elements: tuple[Element, ...]) -> IdentityVerdict:
        elements = tuple(elements or ())
        p_role, p_name = _norm(key.role), _norm(key.name)
        p_sid = _stable_id(key.stable_id)
        if not p_role or not p_name:
            if not p_sid:
                return _reject("target_missing", "planned element key is empty")
        if key.bounds is None:
            return _reject("target_moved", "planned element has no bounds")

        match_kind = "role_name"
        candidates: list[Element] = []
        if p_sid:
            candidates = [e for e in elements
                          if _stable_id(getattr(e, "stable_id", "")) == p_sid]
            if candidates:
                match_kind = "stable_id"
            else:
                # Fall back only for fresh rows that carry no stable id at all;
                # a different non-empty stable id is a changed element.
                candidates = [
                    e for e in elements
                    if not _stable_id(getattr(e, "stable_id", ""))
                    and _norm(e.role) == p_role and _norm(e.name) == p_name
                ]
                if not candidates:
                    changed = any(
                        _norm(e.role) == p_role and _norm(e.name) == p_name
                        and _stable_id(getattr(e, "stable_id", "")) != p_sid
                        for e in elements)
                    if changed:
                        return _reject("target_changed",
                                       "stable_id mismatch for planned element")
                    if self._swap_at_bounds(elements, key.bounds):
                        return _reject("target_changed",
                                       "different element occupies planned bounds")
                    return _reject("target_missing",
                                   "planned element not present in fresh evidence")
        else:
            candidates = [
                e for e in elements
                if _norm(e.role) == p_role and _norm(e.name) == p_name
            ]
            if not candidates:
                if self._swap_at_bounds(elements, key.bounds):
                    return _reject("target_changed",
                                   "different element occupies planned bounds")
                return _reject("target_missing",
                               "planned element not present in fresh evidence")

        enabled = [e for e in candidates if bool(getattr(e, "enabled", True))]
        if not enabled:
            ref = candidates[0].ref if candidates else None
            return _reject("target_disabled", "matching element is disabled", ref)

        passing: list[tuple[Element, float, float]] = []
        best_problem = (0.0, float("inf"))
        for element in enabled:
            bounds = element.bounds
            if bounds is None:
                continue
            overlap = iou(key.bounds, bounds)
            move = _move_px(key.bounds, bounds)
            if overlap >= self.min_iou and move <= self.max_move_px:
                passing.append((element, overlap, move))
            elif overlap > best_problem[0] or (
                    overlap == best_problem[0] and move < best_problem[1]):
                best_problem = (overlap, move)

        if len(passing) > 1:
            return _reject("ambiguous_target",
                           f"{len(passing)} elements match the planned target")
        if not passing:
            overlap, move = best_problem
            if overlap == 0.0 and move == float("inf"):
                return _reject("target_moved",
                               "matching element has no bounds")
            return _reject(
                "target_moved",
                f"target moved (iou {overlap:.3f} < {self.min_iou:g} or "
                f"move {move:.1f}px > {self.max_move_px:g}px)")

        element, overlap, _move = passing[0]
        confidence = 1.0 if match_kind == "stable_id" else round(
            max(0.0, min(1.0, overlap)), 4)
        detail = ("stable_id match" if match_kind == "stable_id"
                  else f"role/name match (iou {overlap:.3f})")
        return IdentityVerdict(ok=True, reason_code="ok", detail=detail,
                               element_ref=element.ref, confidence=confidence)

    def _swap_at_bounds(self, elements: tuple[Element, ...],
                        planned_bounds: tuple[int, int, int, int]) -> bool:
        """True when a differently-named element sits where the target was."""
        for element in elements:
            bounds = element.bounds
            if bounds is None:
                continue
            if (iou(planned_bounds, bounds) >= self.min_iou
                    or _move_px(planned_bounds, bounds) <= self.max_move_px):
                return True
        return False


class ObservationContextProvider:
    """ContextProvider backed by an Observer and an injected window probe.

    ``window_probe`` is called with no arguments and returns a
    ``WindowIdentity`` (or ``None``); an object exposing ``snapshot()`` is also
    accepted. Observer errors and probe errors are recorded in
    ``FreshEvidence.error`` so verification fails closed.
    """

    def __init__(self, observer, window_probe=None) -> None:
        self.observer = observer
        self.window_probe = window_probe

    def snapshot(self, *, timeout_ms: int = 500) -> FreshEvidence:
        try:
            obs = self.observer.observe()
        except Exception as exc:
            return FreshEvidence(
                window=None, elements=(), frame_sha256="", observation_seq=0,
                captured_at_ms=0,
                error=f"observe failed: {type(exc).__name__}: {exc}")
        error = getattr(obs, "error", None)
        window = None
        try:
            window = self._read_window()
        except Exception as exc:
            window = None
            message = f"window: {type(exc).__name__}: {exc}"
            error = f"{error}; {message}" if error else message
        return FreshEvidence(
            window=window,
            elements=tuple(obs.elements),
            frame_sha256=getattr(obs, "frame_sha256", "") or "",
            observation_seq=int(getattr(obs, "seq", 0)),
            captured_at_ms=int(getattr(obs, "captured_at_ms", 0)),
            error=error or None,
        )

    def _read_window(self) -> WindowIdentity | None:
        probe = self.window_probe
        if probe is None:
            return None
        if callable(probe):
            raw = probe()
        else:
            raw = probe.snapshot()
        if raw is None or isinstance(raw, WindowIdentity):
            return raw
        if isinstance(raw, dict):
            return WindowIdentity(
                app_id=str(raw.get("app_id", "")),
                pid=int(raw.get("pid", 0) or 0),
                window_id=str(raw.get("window_id", "")),
                title_sha256=str(raw.get("title_sha256", "")),
                origin=str(raw.get("origin", "")),
            )
        raise TypeError(
            f"window_probe returned {type(raw).__name__}, expected WindowIdentity")
