"""Savvy as a NOCA-style target: route catalog + in-process Lite requests.

A NOCA-style client speaks one contract: a version-2 tool catalog, a strict
route allowlist, request envelopes and observation-bound screen actions.
This adapter exposes a Savvy :class:`~savvy.tool_registry.ToolRegistry`
through that contract entirely in-process (no socket), so a NOCA-style client
can drive Savvy with the same semantics:

* ``tools_catalog()`` returns ``{"version": 2, "tools": [...]}`` where
  ``available`` is honest (a tool with no bound handler is unavailable);
* one running session at a time; ``session_start(force=True)`` interrupts a
  running session; an already-used session id is refused ``session_exists``;
* ``view()`` captures an observation and issues a fresh ``state_id``;
* ``send()`` resolves the route allowlist, refuses unknown routes / invalid
  paths before dispatch, requires a fresh ``state_id`` for screen actions and
  requires both ``approved=True`` and an injected approver for mutating or
  gate-CONFIRM requests;
* the gate still runs (a destructive command body is blocked) and tool-level
  errors come back as HTTP-style status codes inside the envelope (data, not
  exceptions). Typed :class:`NocaControlError` refusals happen before dispatch.
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .gate import Action, GateDecision, classify
from .noca_controllers import (
    InvalidPath,
    NocaControlError,
    RouteCatalog,
    RouteUnavailable,
    StateIdRequired,
    validate_method,
    validate_path,
)
from .noca_state import (
    InvalidSessionId,
    NoSession,
    SessionExists,
    SessionRunning,
    SessionTerminated,
    StateIdTracker,
    resolve_pattern,
)
from .tool_registry import ToolRegistry

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720


def _gate_body(method: str, path: str, body: Mapping[str, Any] | None) -> tuple[Any, str, str]:
    if isinstance(body, Mapping):
        for key in ("command", "cmd", "script", "text"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return classify(Action(kind="script", text=value))
    return classify(Action(kind="api", text=f"{method} {path}"))


@dataclass
class AdapterSession:
    session_id: str
    status: str = "running"
    seq: int = 0
    request_count: int = 0
    error_count: int = 0


@dataclass
class AdapterView:
    session_id: str
    seq: int
    state_id: str
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    media_type: str = "image/png"
    screenshot_sha256: str = ""
    screenshot_b64: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id, "seq": self.seq,
            "state_id": self.state_id, "width": self.width, "height": self.height,
            "media_type": self.media_type,
            "screenshot_sha256": self.screenshot_sha256,
            "screenshot": self.screenshot_b64,
        }


class SavvyLiteAdapter:
    """Serve a Savvy ToolRegistry to NOCA-style clients in-process."""

    def __init__(self, registry: ToolRegistry, *,
                 observer: Callable[[], Mapping[str, Any]] | None = None,
                 approver: Callable[[str, str, str, Mapping[str, Any]], bool] | None = None,
                 dry_run: bool = True) -> None:
        if not isinstance(registry, ToolRegistry):
            raise TypeError("registry must be a ToolRegistry")
        if approver is not None and not callable(approver):
            raise TypeError("approver must be callable")
        if observer is not None and not callable(observer):
            raise TypeError("observer must be callable")
        self.registry = registry
        self.observer = observer
        self.approver = approver
        self.dry_run = bool(dry_run)
        self._sessions: dict[str, AdapterSession] = {}
        self._active_id: str | None = None
        self._views = 0
        self.state_ids = StateIdTracker()

    # -- catalog -----------------------------------------------------------
    def tools_catalog(self) -> dict[str, Any]:
        return self.registry.noca_catalog()

    def _catalog(self) -> RouteCatalog:
        return RouteCatalog.from_payload(self.tools_catalog())

    # -- session lifecycle -------------------------------------------------
    @property
    def active_session(self) -> AdapterSession | None:
        if self._active_id is None:
            return None
        return self._sessions.get(self._active_id)

    def _running(self) -> AdapterSession:
        session = self.active_session
        if session is None:
            if self._sessions:
                raise SessionTerminated("no running session; start a new one")
            raise NoSession("no Lite session started")
        if session.status != "running":
            raise SessionTerminated(f"session {session.session_id!r} is {session.status}")
        return session

    def session_start(self, session_id: str | None = None, *,
                      force: bool = False) -> dict[str, Any]:
        active = self.active_session
        interrupted: str | None = None
        if active is not None and active.status == "running":
            if not force:
                raise SessionRunning(
                    f"session {active.session_id!r} is already running; pass force=True")
            active.status = "interrupted"
            self._active_id = None
            interrupted = active.session_id
        if session_id is None:
            counter = len(self._sessions) + 1
            while f"session-{counter}" in self._sessions:
                counter += 1
            sid = f"session-{counter}"
        else:
            if not isinstance(session_id, str) or not session_id.strip():
                raise InvalidSessionId("session_id must be a non-empty string")
            sid = session_id.strip()
        if sid in self._sessions and sid != interrupted:
            raise SessionExists(f"session {sid!r} already exists")
        if sid in self._sessions:
            del self._sessions[sid]
        session = AdapterSession(session_id=sid)
        self._sessions[sid] = session
        self._active_id = sid
        self.state_ids = StateIdTracker()
        return {"session_id": sid, "status": session.status}

    def session_terminate(self, status: str = "succeeded") -> dict[str, Any]:
        if status not in ("succeeded", "failed", "interrupted"):
            raise ValueError("status must be succeeded, failed or interrupted")
        session = self._running()
        session.status = status
        self._active_id = None
        return {"session_id": session.session_id, "status": session.status}

    # -- view --------------------------------------------------------------
    def view(self) -> AdapterView:
        """Capture an observation and issue a fresh state_id."""
        session = self._running()
        self._views += 1
        observed = dict(self.observer()) if self.observer is not None else {}
        state_id = f"state-{self._views}"
        self.state_ids.issue(state_id)
        session.seq += 1
        session.request_count += 1
        screenshot = observed.get("screenshot") or observed.get("screenshot_png") or b""
        if isinstance(screenshot, (bytes, bytearray)):
            raw = bytes(screenshot)
            b64 = base64.b64encode(raw).decode("ascii")
            digest = hashlib.sha256(raw).hexdigest()
        elif isinstance(screenshot, str):
            b64 = screenshot
            try:
                raw = base64.b64decode(screenshot, validate=True)
                digest = hashlib.sha256(raw).hexdigest()
            except ValueError:
                digest = hashlib.sha256(screenshot.encode("utf-8")).hexdigest()
        else:
            b64, digest = "", ""
        width = observed.get("width")
        height = observed.get("height")
        return AdapterView(
            session_id=session.session_id, seq=session.seq, state_id=state_id,
            width=width if isinstance(width, int) and not isinstance(width, bool) else DEFAULT_WIDTH,
            height=height if isinstance(height, int) and not isinstance(height, bool) else DEFAULT_HEIGHT,
            media_type=str(observed.get("media_type") or "image/png"),
            screenshot_sha256=digest, screenshot_b64=b64)

    # -- send --------------------------------------------------------------
    def send(self, service: str, method: str, path: str, *,
             json_body: Mapping[str, Any] | None = None,
             state_id: str | None = None,
             approved: bool = False) -> dict[str, Any]:
        """Handle one Lite request, returning the response envelope dict."""
        session = self._running()
        verb = validate_method(method)
        path = validate_path(path)
        route, captured = resolve_pattern(self._catalog(), service, verb, path)
        if json_body is not None and not isinstance(json_body, Mapping):
            raise TypeError("json_body must be a mapping")
        body: dict[str, Any] = dict(json_body) if json_body is not None else {}
        for name, value in captured.items():
            recorded = body.get(name)
            if recorded is not None and str(recorded) != value:
                raise InvalidPath(f"body field {name!r} conflicts with the path parameter")
            body[name] = value
        effective_state = state_id
        if effective_state is None:
            recorded = body.get("state_id")
            effective_state = recorded if isinstance(recorded, str) else None
        if effective_state is not None:
            if not isinstance(effective_state, str) or not effective_state.strip():
                raise StateIdRequired("state_id must be a non-empty string")
            body["state_id"] = effective_state
        if route.raw.get("requires_state_id") or self.registry.get(route.name).requires_state_id:
            self.state_ids.check(effective_state)
        session.seq += 1
        session.request_count += 1
        if not route.available:
            session.error_count += 1
            return self._envelope(session, service, route.name, route.mutating, 503,
                                  {"error": "route_unavailable"})
        spec = self.registry.get(route.name)
        risk, decision, gate_reason = _gate_body(verb, path, body)
        if decision is GateDecision.BLOCK:
            session.error_count += 1
            return self._envelope(session, service, route.name, route.mutating, 403,
                                  {"error": "gate_block", "reason": gate_reason})
        if route.mutating or decision is GateDecision.CONFIRM:
            allowed = approved and self.approver is not None and bool(
                self.approver(service, verb, path, body))
            if not allowed:
                session.error_count += 1
                return self._envelope(session, service, route.name, route.mutating, 403,
                                      {"error": "approval_required"})
        if not spec.usable:
            session.error_count += 1
            return self._envelope(session, service, route.name, route.mutating, 503,
                                  {"error": "unavailable"})
        if self.dry_run:
            return self._envelope(session, service, route.name, route.mutating, 200,
                                  {"dry_run": True, "tool": route.name})
        result = self.registry.call(route.name, body, approved=True, dry_run=False)
        if result.status == "executed":
            return self._envelope(session, service, route.name, route.mutating, 200,
                                  {"result": result.result})
        session.error_count += 1
        status = 403 if result.status in ("blocked", "needs_approval") else 503
        return self._envelope(session, service, route.name, route.mutating, status,
                              {"error": result.reason_code})

    def _envelope(self, session: AdapterSession, service: str, route: str,
                  mutating: bool, status_code: int,
                  body: dict[str, Any]) -> dict[str, Any]:
        return {
            "session_id": session.session_id,
            "seq": session.seq,
            "service": service,
            "route": route,
            "mutating": bool(mutating),
            "status_code": status_code,
            "headers": {},
            "body": body,
        }

    def status(self) -> dict[str, Any]:
        session = self.active_session or (list(self._sessions.values())[-1]
                                          if self._sessions else None)
        if session is None:
            return {"session_id": "", "status": "none", "request_count": 0,
                    "error_count": 0}
        return {"session_id": session.session_id, "status": session.status,
                "request_count": session.request_count,
                "error_count": session.error_count}
