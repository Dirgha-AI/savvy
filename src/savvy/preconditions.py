"""Precondition and state checks for the native GUI loop.

Before a proposed action is dispatched, the checker compares it with the
current observation and the recent step history and blocks actions that cannot
work in the current UI state:

* ``empty_type`` — a type action with no text.
* ``disabled_target`` — a click whose point falls inside a known element that
  is disabled.
* ``type_without_focus`` — a type action when the observation exposes editable
  elements and neither the observation nor the recent history shows focus in
  an editable element.
* ``repeat_noop`` — a click within ``noop_radius_px`` of a click that already
  ran and left the screen unchanged (live mode only).
* ``repeat_action`` — the same action proposed again while the screen has not
  changed since the previous attempt (live mode only).

Checks only fire on evidence in the observation or history: an observation
with no elements (pixel-only) or a dry-run loop with a static observer passes
through to the gate.
"""
from __future__ import annotations

from dataclasses import dataclass

from .locate import Element
from .native_actions import NativeAction
from .observe import Observation

EDITABLE_ROLES = frozenset({
    "input", "textbox", "textfield", "text_field", "edit", "entry",
    "searchbox", "search_box", "combobox", "textarea", "textinput",
})
POINT_ACTIONS = frozenset({"click", "double", "right_click", "long_press"})


@dataclass(frozen=True)
class PreconditionResult:
    """Outcome of one precondition check: ok, or a kind and a model hint."""

    ok: bool
    kind: str = "ok"
    hint: str = ""


def _is_editable(element: Element) -> bool:
    role = str(getattr(element, "role", "") or "").strip().casefold().replace(" ", "_")
    return role in EDITABLE_ROLES


def _contains(element: Element, px: float, py: float) -> bool:
    bounds = getattr(element, "bounds", None)
    if not bounds:
        return False
    x, y, w, h = bounds
    return w > 0 and h > 0 and x <= px < x + w and y <= py < y + h


def element_at(point: tuple[float, float] | None,
               elements: list[Element] | None,
               width: int, height: int, *,
               include_disabled: bool = True) -> Element | None:
    """Smallest element whose bounds contain the normalized point."""
    if point is None or not elements:
        return None
    px, py = point[0] * width, point[1] * height
    best: Element | None = None
    best_area: int | None = None
    for element in elements:
        if not include_disabled and not getattr(element, "enabled", True):
            continue
        if not _contains(element, px, py):
            continue
        x, y, w, h = element.bounds
        area = w * h
        if best is None or best_area is None or area < best_area:
            best, best_area = element, area
    return best


class PreconditionChecker:
    """State checks over one observation and the recent step history."""

    def __init__(self, *, enabled: bool = True, noop_radius_px: float = 12.0,
                 repeat_window: int = 3):
        self.enabled = bool(enabled)
        self.noop_radius_px = float(noop_radius_px)
        self.repeat_window = int(repeat_window)
        self.noop_clicks: list[tuple[float, float, str]] = []
        self._pending_click: tuple[float, float, str] | None = None
        self._pending_frame_sha = ""

    def reset(self) -> None:
        """Clear run-scoped state so a reused loop starts each run clean."""
        self.noop_clicks.clear()
        self._pending_click = None
        self._pending_frame_sha = ""

    def note_observation(self, frame_sha256: str) -> None:
        """Record whether the previous click changed the screen (live only)."""
        if self._pending_click is not None and frame_sha256 and self._pending_frame_sha:
            if frame_sha256 == self._pending_frame_sha:
                self.noop_clicks.append(self._pending_click)
        self._pending_click = None
        self._pending_frame_sha = ""

    def note_action(self, native: NativeAction, frame_sha256: str, *, live: bool) -> None:
        """Remember an executed point action so the next frame can be compared."""
        if not live or native.point is None or native.name not in POINT_ACTIONS:
            return
        self._pending_click = (native.point[0], native.point[1], native.name)
        self._pending_frame_sha = frame_sha256

    def check(self, native: NativeAction, obs: Observation, history, *,
              live: bool = False) -> PreconditionResult:
        if not self.enabled:
            return PreconditionResult(True)
        if native.name == "type":
            text = (native.text or "").strip()
            if not text:
                return PreconditionResult(
                    False, "empty_type",
                    "the type action had no text; reply with the text to type.")
            editable = [e for e in obs.elements if _is_editable(e)]
            if editable and not self._focus_evidence(editable, obs, history):
                label = editable[0].name or editable[0].role or "text field"
                return PreconditionResult(
                    False, "type_without_focus",
                    f'no text field is focused. Click the text field "{label}" first, then type.')
            return PreconditionResult(True)
        if native.name in POINT_ACTIONS and native.point is not None:
            hit = element_at(native.point, obs.elements, obs.width, obs.height)
            if hit is not None and not getattr(hit, "enabled", True):
                label = hit.name or hit.role or "control"
                return PreconditionResult(
                    False, "disabled_target",
                    f'the "{label}" control is disabled. Change the state first '
                    f"(for example select an item), then click it.")
            if live:
                for nx, ny, _nlabel in self.noop_clicks:
                    if self._distance(native.point, (nx, ny), obs) <= self.noop_radius_px:
                        return PreconditionResult(
                            False, "repeat_noop",
                            "you already clicked there and the screen did not change. "
                            "Do not click it again; change the state first or pick another target.")
                if self._same_as_recent(native, history, obs):
                    return PreconditionResult(
                        False, "repeat_action",
                        "the same action was just tried and the screen has not changed. "
                        "Try a different action.")
        return PreconditionResult(True)

    def _distance(self, a: tuple[float, float], b: tuple[float, float],
                  obs: Observation) -> float:
        return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5 * max(obs.width, obs.height)

    def _focus_evidence(self, editable: list[Element], obs: Observation, history) -> bool:
        for element in editable:
            if getattr(element, "focused", False):
                return True
        for step in list(history)[-2:]:
            action = getattr(step, "action", None)
            if action is None:
                continue
            if action.name == "type" and getattr(step, "status", "") in ("executed", "dry_run"):
                return True
            if action.name in POINT_ACTIONS and action.point is not None:
                hit = element_at(action.point, obs.elements, obs.width, obs.height)
                if hit is not None and _is_editable(hit):
                    return True
        return False

    def _same_as_recent(self, native: NativeAction, history, obs: Observation) -> bool:
        for step in list(history)[-self.repeat_window:]:
            action = getattr(step, "action", None)
            if action is None or action.name != native.name:
                continue
            step_sha = getattr(step, "observation_sha256", "")
            if step_sha and obs.frame_sha256 and step_sha != obs.frame_sha256:
                continue
            if native.name in POINT_ACTIONS and action.point is not None and native.point is not None:
                if self._distance(native.point, action.point, obs) <= self.noop_radius_px:
                    return True
            elif native.name == "type" and (action.text or "") == (native.text or ""):
                return True
        return False
