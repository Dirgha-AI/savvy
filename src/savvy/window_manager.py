"""Window targeting: validated window list, resolution and gated window actions.

A provider callable lists visible windows (dicts or objects with ``id``/
``window_id``, ``title``, ``app``, and ``x``/``y``/``width``/``height`` or
``bounds``); the manager assigns each window to a display using
:mod:`savvy.display_topology`. Mutating actions -- focus, move, resize,
minimize -- are dry-run by default: with no dispatcher the call returns a plan
and touches nothing. Every action is classified by the safety gate first and
receipted hash-only (window id digest, title digest, integer geometry); raw
window titles never enter a receipt.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .display_topology import DisplayTopology, TopologyError
from .approval import Approval, ApprovalAuthority
from .gate import Action, GateDecision, classify
from .perception import Rect
from .receipts import ReceiptLog

MAX_WINDOWS = 512
MAX_DIMENSION = 1_000_000
# Window mutations are classified through the gate as a focused-window write;
# the gate keeps the hard rules (credentials, traversal, domains) in force.
WINDOW_KIND = "focus"


class WindowError(ValueError):
    """Typed failure for window targeting and window actions."""

    code = "window_error"


class WindowNotFound(WindowError):
    code = "window_not_found"


class WindowAmbiguous(WindowError):
    code = "window_ambiguous"


class WindowActionDenied(WindowError):
    code = "window_action_denied"


class WindowProviderError(WindowError):
    code = "window_provider_error"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _int(value: Any, name: str, *, allow_negative: bool = True) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise WindowProviderError(f"{name} must be an integer")
    if not allow_negative and value < 0:
        raise WindowProviderError(f"{name} must not be negative")
    if abs(value) > MAX_DIMENSION:
        raise WindowProviderError(f"{name} out of range")
    return value


def _bounds_from(item: Mapping[str, Any]) -> Rect:
    raw = item.get("bounds")
    if isinstance(raw, Rect):
        bounds = raw
    elif isinstance(raw, Mapping):
        bounds = Rect(_int(raw.get("x"), "x"), _int(raw.get("y"), "y"),
                      _int(raw.get("w", raw.get("width")), "w", allow_negative=False),
                      _int(raw.get("h", raw.get("height")), "h", allow_negative=False))
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        bounds = Rect(_int(raw[0], "x"), _int(raw[1], "y"),
                      _int(raw[2], "w", allow_negative=False),
                      _int(raw[3], "h", allow_negative=False))
    else:
        bounds = Rect(_int(item.get("x"), "x"), _int(item.get("y"), "y"),
                      _int(item.get("width", item.get("w")), "width", allow_negative=False),
                      _int(item.get("height", item.get("h")), "height", allow_negative=False))
    if bounds.w <= 0 or bounds.h <= 0:
        raise WindowProviderError("window bounds must be positive")
    return bounds


@dataclass(frozen=True)
class WindowInfo:
    window_id: str
    title: str
    app: str
    bounds: Rect
    display_id: str | None = None
    visible: bool = True
    minimized: bool = False
    focused: bool = False

    @property
    def title_sha256(self) -> str:
        return _sha(self.title)

    def to_dict(self) -> dict:
        return {
            "window_id": self.window_id,
            "title": self.title,
            "app": self.app,
            "bounds": {"x": self.bounds.x, "y": self.bounds.y,
                       "w": self.bounds.w, "h": self.bounds.h},
            "display_id": self.display_id,
            "visible": self.visible,
            "minimized": self.minimized,
            "focused": self.focused,
        }


@dataclass(frozen=True)
class WindowRequest:
    """What a dispatcher receives when an action is allowed to execute."""

    action: str
    window_id: str
    bounds: Rect
    display_id: str | None


@dataclass(frozen=True)
class WindowPlan:
    action: str
    window_id: str
    title_sha256: str
    display_id: str | None
    before: dict
    after: dict
    decision: str
    status: str
    reason: str

    def to_dict(self) -> dict:
        return {
            "action": self.action, "window_id": self.window_id,
            "title_sha256": self.title_sha256, "display_id": self.display_id,
            "before": self.before, "after": self.after,
            "decision": self.decision, "status": self.status, "reason": self.reason,
        }


def _rect_dict(rect: Rect) -> dict:
    return {"x": rect.x, "y": rect.y, "w": rect.w, "h": rect.h}


def _window_from_row(item: Any, topology: DisplayTopology, here: int) -> WindowInfo:
    if not isinstance(item, Mapping):
        raw_bounds = getattr(item, "bounds", None)
        if raw_bounds is None and all(
                hasattr(item, name) for name in ("x", "y", "width", "height")):
            raw_bounds = {
                "x": getattr(item, "x"), "y": getattr(item, "y"),
                "w": getattr(item, "width"), "h": getattr(item, "height"),
            }
        item = {
            "id": getattr(item, "window_id", getattr(item, "id", None)),
            "title": getattr(item, "title", ""),
            "app": getattr(item, "app", ""),
            "bounds": raw_bounds,
            "visible": getattr(item, "visible", True),
            "minimized": getattr(item, "minimized", False),
            "focused": getattr(item, "focused", False),
        }
    window_id = item.get("id", item.get("window_id"))
    if not isinstance(window_id, str) or not window_id.strip():
        raise WindowProviderError(f"window {here} is missing a string id")
    title = item.get("title", "")
    app = item.get("app", item.get("process", item.get("app_id", "")))
    if not isinstance(title, str) or not isinstance(app, str):
        raise WindowProviderError(f"window {here} title/app must be strings")
    try:
        bounds = _bounds_from(item)
    except WindowError:
        raise
    except Exception as exc:
        raise WindowProviderError(f"window {here} bounds invalid: {type(exc).__name__}") from None
    display_id: str | None = None
    supplied_display = item.get("display_id")
    if supplied_display is not None:
        if not isinstance(supplied_display, str) or not supplied_display.strip():
            raise WindowProviderError(f"window {here} display_id must be a string or null")
        try:
            topology.get(supplied_display)
        except TopologyError:
            raise WindowProviderError(f"window {here} names an unknown display") from None
        display_id = supplied_display
    observed_display = None
    if bounds.w > 0 and bounds.h > 0:
        cx, cy = bounds.x + bounds.w // 2, bounds.y + bounds.h // 2
        hit = topology.display_for_point(cx, cy)
        if hit is None:
            try:
                hit = topology.display_for_rect(bounds)
            except TopologyError:
                hit = None
        display_id = hit.display_id if hit is not None else None
        observed_display = display_id
    if supplied_display is not None and observed_display is not None:
        if supplied_display != observed_display:
            raise WindowProviderError(f"window {here} display_id contradicts its geometry")
    if supplied_display is not None:
        display_id = supplied_display
    flags = {name: item.get(name, {"visible": True, "minimized": False, "focused": False}[name])
             for name in ("visible", "minimized", "focused")}
    if any(not isinstance(value, bool) for value in flags.values()):
        raise WindowProviderError(f"window {here} visibility/focus state must be boolean")
    return WindowInfo(
        window_id=window_id.strip(), title=title, app=app, bounds=bounds,
        display_id=display_id, visible=flags["visible"],
        minimized=flags["minimized"], focused=flags["focused"],
    )


def window_approval_action(manager: WindowManager, action: str, target: str,
                            bounds: Rect | None = None) -> Action:
    """Host helper: bind human approval to the same canonical action/geometry.

    This observes only; it never authorizes or dispatches an operation.
    """
    if not isinstance(manager, WindowManager):
        raise WindowError("a WindowManager is required")
    window = manager.resolve(target)
    after = window.bounds if bounds is None else bounds
    if not isinstance(after, Rect):
        raise WindowError("approval bounds must be a Rect")
    return Action(kind=WINDOW_KIND, target=window.window_id,
                  text=f"{action} {window.app} " + approval_geometry(
                      after, manager._display_for(after) or window.display_id))


def approval_geometry(bounds: Rect, display_id: str | None) -> str:
    return json.dumps({"bounds": _rect_dict(bounds), "display_id": display_id},
                      sort_keys=True, separators=(",", ":"))


class WindowManager:
    """List, resolve and act on windows through the gate, dry-run by default."""

    def __init__(
        self,
        topology: DisplayTopology,
        lister: Callable[[], Sequence[Any]] | None = None,
        *,
        dispatcher: Callable[[WindowRequest], Any] | None = None,
        receipts: ReceiptLog | None = None,
        live_reason: str = "no window dispatcher configured; dry-run plan only",
        env: Mapping[str, str] | None = None,
        live_runner: Callable[[Sequence[str]], Any] | None = None,
        approval_authority: ApprovalAuthority | None = None,
    ) -> None:
        if not isinstance(topology, DisplayTopology):
            raise WindowError("topology must be a DisplayTopology")
        if lister is None:
            environ = os.environ if env is None else env
            if str(environ.get("SAVVY_LIVE", "")).strip() != "1":
                raise WindowError(
                    "lister is required unless SAVVY_LIVE=1 enables the OS "
                    "window probe")
            from .live_probe import probe_windows
            lister = lambda: probe_windows(env=environ, runner=live_runner)  # noqa: E731
        if not callable(lister):
            raise WindowError("lister must be callable")
        if dispatcher is not None and not callable(dispatcher):
            raise WindowError("dispatcher must be callable")
        if approval_authority is not None and not isinstance(
                approval_authority, ApprovalAuthority):
            raise WindowError("approval_authority must be the host ApprovalAuthority")
        self.topology = topology
        self.lister = lister
        self.dispatcher = dispatcher
        self.approval_authority = approval_authority
        self.receipts = receipts
        self.live_reason = live_reason

    # -- observation ---------------------------------------------------------
    def list_windows(self, include_hidden: bool = False) -> tuple[WindowInfo, ...]:
        try:
            rows = self.lister()
        except WindowError:
            raise
        except Exception as exc:
            raise WindowProviderError(
                f"window provider failed: {type(exc).__name__}") from None
        if not isinstance(rows, (list, tuple)):
            raise WindowProviderError("window provider must return a list")
        if len(rows) > MAX_WINDOWS:
            raise WindowProviderError(f"window provider returned more than {MAX_WINDOWS} windows")
        windows: list[WindowInfo] = []
        seen: set[str] = set()
        for i, row in enumerate(rows):
            info = _window_from_row(row, self.topology, i)
            if info.window_id in seen:
                raise WindowProviderError(f"duplicate window id: {info.window_id!r}")
            seen.add(info.window_id)
            if include_hidden or info.visible:
                windows.append(info)
        windows.sort(key=lambda w: (not w.focused, w.app.lower(), w.title.lower(), w.window_id))
        return tuple(windows)

    def resolve(self, target: str) -> WindowInfo:
        """Resolve a window id, exact title, or unique title substring."""
        if not isinstance(target, str) or not target.strip():
            raise WindowError("window target must be a non-empty string")
        needle = target.strip()
        windows = self.list_windows(include_hidden=True)
        for window in windows:
            if window.window_id == needle:
                return window
        lowered = needle.lower()
        for matcher in (lambda w: w.title.lower() == lowered,
                        lambda w: lowered in w.title.lower()):
            hits = [w for w in windows if matcher(w)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                ids = ", ".join(w.window_id for w in hits[:5])
                raise WindowAmbiguous(f"window target {needle!r} matched {len(hits)} windows: {ids}")
        raise WindowNotFound(f"no window matches {needle!r}")

    # -- actions -------------------------------------------------------------
    def focus(self, target: str, *, approval_id: str | None = None,
              approval: Approval | None = None) -> WindowPlan:
        window = self.resolve(target)
        return self._run("focus", window, window.bounds, approval_id=approval_id,
                         approval=approval)

    def minimize(self, target: str, *, approval_id: str | None = None,
                 approval: Approval | None = None) -> WindowPlan:
        window = self.resolve(target)
        return self._run("minimize", window, window.bounds, approval_id=approval_id,
                         approval=approval)

    def move(self, target: str, x: int, y: int, *, display_id: str | None = None,
             clamp: bool = True, approval_id: str | None = None,
             approval: Approval | None = None) -> WindowPlan:
        window = self.resolve(target)
        _int(x, "x")
        _int(y, "y")
        try:
            display = self.topology.get(display_id) if display_id is not None else None
        except TopologyError as exc:
            raise WindowError(str(exc)) from None
        if display is not None:
            ax, ay = display.x + x, display.y + y
        else:
            ax, ay = x, y
        rect = Rect(ax, ay, window.bounds.w, window.bounds.h)
        if clamp and (
            display is not None
            or self.topology.display_for_point(rect.x + rect.w // 2, rect.y + rect.h // 2)
            is not None
        ):
            rect = self._clamp(rect, display_id)
        return self._run("move", window, rect, approval_id=approval_id, approval=approval)

    def resize(self, target: str, width: int, height: int, *,
               display_id: str | None = None, clamp: bool = True,
               approval_id: str | None = None, approval: Approval | None = None) -> WindowPlan:
        window = self.resolve(target)
        _int(width, "width", allow_negative=False)
        _int(height, "height", allow_negative=False)
        if width <= 0 or height <= 0:
            raise WindowError("resize width and height must be positive")
        rect = Rect(window.bounds.x, window.bounds.y, width, height)
        if clamp:
            target_display = display_id or window.display_id
            rect = self._clamp(rect, target_display)
        return self._run("resize", window, rect, approval_id=approval_id, approval=approval)

    def _clamp(self, rect: Rect, display_id: str | None) -> Rect:
        if display_id is not None:
            try:
                display = self.topology.get(display_id)
            except TopologyError as exc:
                raise WindowError(str(exc)) from None
        else:
            try:
                display = self.topology.display_for_rect(rect)
            except TopologyError:
                display = self.topology.primary
        w = max(1, min(rect.w, display.width))
        h = max(1, min(rect.h, display.height))
        x = max(display.x, min(rect.x, display.x + display.width - w))
        y = max(display.y, min(rect.y, display.y + display.height - h))
        return Rect(x, y, w, h)

    def _run(self, action: str, window: WindowInfo, after: Rect, *,
             approval_id: str | None, approval: Approval | None = None) -> WindowPlan:
        display_id = self._display_for(after)
        if display_id is None and action in {"focus", "minimize"}:
            display_id = window.display_id
        if approval_id is not None:
            if not isinstance(approval_id, str) or approval is not None:
                raise WindowError("pass one host-issued Approval token, not an opaque id")
        elif approval is not None and not isinstance(approval, Approval):
            raise WindowError("approval must be a host-issued Approval token")
        decision_action = Action(kind=WINDOW_KIND, target=window.window_id,
                                 text=f"{action} {window.app} "
                                      + approval_geometry(after, display_id))
        risk, decision, reason = classify(decision_action)
        before = _rect_dict(window.bounds)
        after_dict = _rect_dict(after)
        status: str
        detail = reason
        if decision is GateDecision.BLOCK:
            self._receipt(WindowPlan(
                action=action, window_id=window.window_id,
                title_sha256=window.title_sha256, display_id=window.display_id,
                before=before, after=after_dict, decision=decision.value,
                status="blocked", reason=reason))
            raise WindowActionDenied(f"gate blocked window {action}: {reason}")
        elif approval_id is not None:
            # Opaque strings are explicitly not authority. Keep the old CLI
            # spelling as a visibly unsupported input, never as a bypass.
            status = "refused"
            detail = "opaque approval ids are not accepted; a host Approval token is required"
        elif decision is GateDecision.CONFIRM and not self._approval_granted(
                decision_action, approval):
            status = "needs_approval"
            detail = f"{reason}; an action-bound host approval is required"
        elif self.dispatcher is None:
            status = "planned"
            detail = self.live_reason
        elif (action in {"move", "resize"} and display_id is None
              and getattr(self.dispatcher, "requires_readback_verification", False)):
            status = "refused"
            detail = "target display is unknown or ambiguous; no dispatch"
        else:
            status, detail = self._dispatch(WindowRequest(
                action=action, window_id=window.window_id, bounds=after,
                display_id=display_id))
        plan = WindowPlan(
            action=action, window_id=window.window_id,
            title_sha256=window.title_sha256,
            display_id=display_id,
            before=before, after=after_dict, decision=decision.value,
            status=status, reason=detail)
        self._receipt(plan)
        return plan

    def _approval_granted(self, action: Action, approval: Approval | None) -> bool:
        """Verify and consume one host-issued, action-bound Approval token."""
        if (not isinstance(self.approval_authority, ApprovalAuthority)
                or not isinstance(approval, Approval)):
            return False
        try:
            return self.approval_authority.consume(action, approval) is True
        except Exception:
            return False

    def _display_for(self, rect: Rect) -> str | None:
        if rect.w <= 0 or rect.h <= 0:
            return None
        try:
            return self.topology.display_for_point(
                rect.x + rect.w // 2, rect.y + rect.h // 2).display_id
        except AttributeError:
            return None

    def _dispatch(self, request: WindowRequest) -> tuple[str, str]:
        assert self.dispatcher is not None
        try:
            outcome = self.dispatcher(request)
        except Exception as exc:
            return "refused", f"dispatcher error: {type(exc).__name__}"
        if isinstance(outcome, Mapping):
            raw_ok = outcome.get("ok")
            if not isinstance(raw_ok, bool):
                return "refused", "dispatcher outcome ok must be a bool"
            requires_readback = getattr(
                self.dispatcher, "requires_readback_verification", False
            ) is True
            if requires_readback and outcome.get("readback") != "verified":
                return "refused", "native dispatcher did not verify post-action readback"
            ok = raw_ok
            detail = str(outcome.get("detail", ""))[:200]
        elif outcome is False or outcome is None:
            # Returning nothing is not evidence that a physical mutation ran.
            ok, detail = False, "dispatcher did not acknowledge execution"
        elif outcome is True and not getattr(
                self.dispatcher, "requires_readback_verification", False):
            # A host-injected dispatcher is an explicit trust boundary. Native
            # providers must return verified readback, not a bare ack.
            ok, detail = True, "dispatched"
        else:
            ok, detail = False, f"dispatcher returned {type(outcome).__name__}"
        return ("executed" if ok else "refused"), (detail or ("dispatched" if ok else "refused"))

    def _receipt(self, plan: WindowPlan) -> None:
        if self.receipts is None:
            return
        self.receipts.append("window.action", {
            "action": plan.action,
            "window": _sha(plan.window_id),
            "title_sha256": plan.title_sha256,
            "display_id": plan.display_id,
            "before": plan.before,
            "after": plan.after,
            "decision": plan.decision,
            "status": plan.status,
        })
