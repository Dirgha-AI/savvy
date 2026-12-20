"""NOCA Lite session client: one session at a time, fresh state_id binding.

Clean-room implementation of the studied NOCA Lite contract (Apache-2.0
interface, no NOCA code copied):

* one running session per target -- a second start fails ``session_running``,
  ``force=True`` ends the running session as ``interrupted`` first, and an
  already-used session id fails ``session_exists``;
* ``view()`` captures a screenshot state (``state_id``, ``seq``, dimensions,
  PNG artifact) and issues a new state epoch;
* ``send()`` resolves the route allowlist -- including ``{param}`` path
  templates whose captures are 1-128 of ``[A-Za-z0-9_.:-]`` -- requires a
  running session, requires approval for mutating routes and requires a
  *fresh* ``state_id`` for computer screen actions: a state_id superseded by
  a newer view (or never issued) is refused as ``stale_state_id``;
* ``status()`` reports ``request_count``, ``error_count`` and recent requests
  with request bodies redacted and truncated and response bodies never stored.

Fail closed: every refusal is a typed :class:`NocaControlError` raised before
the injected transport is called. HTTP error statuses returned by the
transport stay data on the :class:`NocaResult`.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from .noca_controllers import (
    Artifact,
    ArtifactStore,
    InvalidPath,
    MutatingRouteDenied,
    NocaResult,
    Route,
    RouteCatalog,
    RouteUnavailable,
    StateIdRequired,
    UnknownRoute,
    extract_image,
    validate_method,
    validate_path,
)
from .noca_state import (
    InvalidSessionId,
    LiteError,
    NoSession,
    SessionExists,
    SessionRunning,
    SessionTerminated,
    StateIdTracker,
    StaleStateId,
    resolve_pattern,
)
from .noca_trace import redact_value
from .noca_transport import NocaResponse, NocaTransport

VIEW_ROUTE_NAMES = ("computer.view", "computer.state")
VIEW_ROUTE_PATHS = ("/v1/computer/view", "/v1/computer/state")
TERMINAL_STATUSES = ("succeeded", "failed", "interrupted")
MAX_STORED_REQUESTS = 1000
MAX_BODY_CHARS = 1024

# -- session state ---------------------------------------------------------

@dataclass
class ViewState:
    """One view() result: identity, dimensions, screenshot artifact."""

    session_id: str
    seq: int
    state_id: str
    width: int | None = None
    height: int | None = None
    media_type: str = "image/png"
    screenshot: Artifact | None = None
    screenshot_sha256: str = ""


@dataclass
class LiteSession:
    session_id: str
    status: str = "running"
    seq: int = 0
    request_count: int = 0
    error_count: int = 0
    requests: list[dict[str, Any]] = field(default_factory=list)


def _redacted_body(body: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Request body summary: secrets redacted, text truncated, never stored raw."""
    if body is None:
        return None
    cleaned, _ = redact_value(dict(body))
    return _truncate(cleaned)


def _truncate(value: Any) -> Any:
    if isinstance(value, str):
        if len(value) <= MAX_BODY_CHARS:
            return value
        return value[:MAX_BODY_CHARS] + f"...[truncated {len(value) - MAX_BODY_CHARS}]"
    if isinstance(value, Mapping):
        return {key: _truncate(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_truncate(item) for item in value]
    return value


def _inner_body(response: NocaResponse) -> dict[str, Any]:
    """The tool body inside a NOCA envelope (or the raw JSON object)."""
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("body")
    if isinstance(nested, dict) and (
            "session_id" in payload or "status_code" in payload or "seq" in payload):
        return nested
    return payload


def _tool_status(response: NocaResponse) -> int:
    """HTTP status of the service call: envelope status_code when present."""
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return response.status_code
    if isinstance(payload, dict):
        inner = payload.get("status_code")
        if isinstance(inner, int) and not isinstance(inner, bool):
            return inner
    return response.status_code


def _envelope_meta(response: NocaResponse) -> tuple[str, int | None]:
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "", None
    if not isinstance(payload, dict):
        return "", None
    session_id = payload.get("session_id")
    seq = payload.get("seq")
    return (
        session_id if isinstance(session_id, str) else "",
        seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
    )


def _requires_state(service: str, route: Route) -> bool:
    flag = route.raw.get("requires_state_id")
    if isinstance(flag, bool):
        return flag
    return service == "computer" and route.mutating


class LiteClient:
    """Drive one NOCA target through the Lite session semantics."""

    def __init__(self, transport: NocaTransport, catalog: RouteCatalog, *,
                 artifacts: ArtifactStore | None = None,
                 max_requests: int = MAX_STORED_REQUESTS) -> None:
        if not isinstance(catalog, RouteCatalog):
            raise TypeError("catalog must be a RouteCatalog")
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        self.transport = transport
        self.catalog = catalog
        self.artifacts = artifacts
        self.max_requests = int(max_requests)
        self._sessions: dict[str, LiteSession] = {}
        self._active_id: str | None = None
        self.state_ids = StateIdTracker()

    # -- session lifecycle -------------------------------------------------
    @property
    def active_session(self) -> LiteSession | None:
        if self._active_id is None:
            return None
        return self._sessions.get(self._active_id)

    def _running(self) -> LiteSession:
        session = self.active_session
        if session is None:
            if self._sessions:
                raise SessionTerminated("no running session; start a new one")
            raise NoSession("no Lite session started")
        if session.status != "running":
            raise SessionTerminated(
                f"session {session.session_id!r} is {session.status}; start a new one")
        return session

    def session_start(self, session_id: str | None = None, *,
                      force: bool = False) -> dict[str, Any]:
        """Start a Lite session; one runs at a time (fail closed)."""
        active = self.active_session
        interrupted: str | None = None
        if active is not None and active.status == "running":
            if not force:
                raise SessionRunning(
                    f"session {active.session_id!r} is already running; pass force=True")
            self._terminate(active, "interrupted")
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
        if sid in self._sessions:  # force-restart of the just-interrupted id
            del self._sessions[sid]
        session = LiteSession(session_id=sid)
        self._sessions[sid] = session
        self._active_id = sid
        self.state_ids = StateIdTracker()
        return {"session_id": sid, "status": session.status}

    def session_terminate(self, status: str = "succeeded") -> dict[str, Any]:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"status must be one of {TERMINAL_STATUSES}, got {status!r}")
        session = self._running()
        self._terminate(session, status)
        return {"session_id": session.session_id, "status": session.status}

    def _terminate(self, session: LiteSession, status: str) -> None:
        session.status = status
        if self._active_id == session.session_id:
            self._active_id = None

    def status(self, session_id: str | None = None, *, limit: int = 20) -> dict[str, Any]:
        """Running session (or the given / most recent one) with recent requests."""
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be in 1..1000")
        session: LiteSession | None = None
        if session_id is not None:
            session = self._sessions.get(session_id)
            if session is None:
                raise NoSession(f"no session {session_id!r}")
        elif self.active_session is not None:
            session = self.active_session
        elif self._sessions:
            session = list(self._sessions.values())[-1]
        if session is None:
            return {"session": None, "session_id": "", "status": "none",
                    "request_count": 0, "error_count": 0, "requests": []}
        return {
            "session_id": session.session_id,
            "status": session.status,
            "request_count": session.request_count,
            "error_count": session.error_count,
            "requests": list(session.requests[-limit:]),
        }

    # -- view --------------------------------------------------------------
    def _view_route(self) -> Route:
        for route in self.catalog.for_service("computer"):
            if route.name in VIEW_ROUTE_NAMES or route.path in VIEW_ROUTE_PATHS:
                if route.method == "GET" and route.available:
                    return route
        raise UnknownRoute("catalog has no available computer view route")

    def view(self) -> ViewState:
        """Capture a screenshot state and issue a fresh state_id."""
        session = self._running()
        route = self._view_route()
        response = self.transport.request("GET", route.path)
        tool_status = _tool_status(response)
        session.request_count += 1
        if not 200 <= tool_status < 300:
            session.error_count += 1
        session.seq = self._next_seq(session, response)
        self._record(session, "computer", "GET", route.path, route.name,
                     route.mutating, tool_status, None)
        body = _inner_body(response)
        state_id = body.get("state_id")
        if not isinstance(state_id, str) or not state_id.strip():
            raise LiteError("view response carried no state_id")
        image = extract_image(response)
        artifact = None
        if image is not None and self.artifacts is not None:
            artifact = self.artifacts.put(image, "image/png")
        self.state_ids.issue(state_id)
        width = body.get("width")
        height = body.get("height")
        return ViewState(
            session_id=session.session_id,
            seq=session.seq,
            state_id=state_id,
            width=width if isinstance(width, int) and not isinstance(width, bool) else None,
            height=height if isinstance(height, int) and not isinstance(height, bool) else None,
            media_type=str(body.get("media_type") or "image/png"),
            screenshot=artifact,
            screenshot_sha256=_sha256(image) if image is not None else "",
        )

    # -- send --------------------------------------------------------------
    def send(self, service: str, method: str, path: str, *,
             json_body: Mapping[str, Any] | None = None,
             params: Mapping[str, str] | None = None,
             state_id: str | None = None,
             approved: bool = False) -> NocaResult:
        """Dispatch one allowlisted Lite request inside the running session."""
        session = self._running()
        verb = validate_method(method)
        path = validate_path(path)
        route, captured = resolve_pattern(self.catalog, service, verb, path)
        if not route.available:
            raise RouteUnavailable(f"route {route.name!r} is marked unavailable")
        if route.mutating and not approved:
            raise MutatingRouteDenied(
                f"route {route.name!r} mutates state; pass approved=True after the gate")
        if json_body is not None and not isinstance(json_body, Mapping):
            raise TypeError("json_body must be a mapping")
        if params is not None and not isinstance(params, Mapping):
            raise TypeError("params must be a mapping of strings")
        body: dict[str, Any] | None = dict(json_body) if json_body is not None else None
        if body is not None and captured:
            for name, value in captured.items():
                recorded = body.get(name)
                if recorded is not None and str(recorded) != value:
                    raise InvalidPath(
                        f"body field {name!r} conflicts with the path parameter")
                body[name] = value
        if state_id is not None:
            if not isinstance(state_id, str) or not state_id.strip():
                raise StateIdRequired("state_id must be a non-empty string")
            recorded = (body or {}).get("state_id")
            if recorded is not None and recorded != state_id:
                raise StateIdRequired("state_id argument conflicts with the body")
        effective_state = state_id
        if effective_state is None and body is not None:
            recorded = body.get("state_id")
            effective_state = recorded if isinstance(recorded, str) else None
        if _requires_state(service, route):
            self.state_ids.check(effective_state)
        if effective_state is not None:
            body = {**(body or {}), "state_id": effective_state}
        response = self.transport.request(
            verb, path, json_body=body,
            params={str(k): str(v) for k, v in params.items()} if params else None)
        tool_status = _tool_status(response)
        session.request_count += 1
        if not 200 <= tool_status < 300:
            session.error_count += 1
        session.seq = self._next_seq(session, response)
        self._record(session, service, verb, path, route.name,
                     route.mutating, tool_status, body)
        response_artifact = screen_artifact = None
        if self.artifacts is not None:
            if response.body:
                response_artifact = self.artifacts.put(response.body, "application/json")
            image = extract_image(response)
            if image is not None:
                screen_artifact = self.artifacts.put(image, "image/png")
        env_session, seq = _envelope_meta(response)
        return NocaResult(
            service=service, method=verb, path=path, route=route.name,
            mutating=route.mutating, status_code=response.status_code,
            headers=dict(response.headers), body=response.body,
            body_sha256=response.sha256, session_id=env_session or session.session_id,
            seq=seq if seq is not None else session.seq,
            response_artifact=response_artifact, screen_artifact=screen_artifact)

    # -- internals ---------------------------------------------------------
    def _next_seq(self, session: LiteSession, response: NocaResponse) -> int:
        _, seq = _envelope_meta(response)
        if seq is not None:
            return seq
        return session.seq + 1

    def _record(self, session: LiteSession, service: str, method: str, path: str,
                route: str, mutating: bool, status_code: int,
                body: Mapping[str, Any] | None) -> None:
        session.requests.append({
            "seq": session.seq,
            "service": service,
            "method": method,
            "path": path,
            "route": route,
            "mutating": bool(mutating),
            "status_code": status_code,
            "request_body": _redacted_body(body),
        })
        if len(session.requests) > self.max_requests:
            del session.requests[: len(session.requests) - self.max_requests]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
