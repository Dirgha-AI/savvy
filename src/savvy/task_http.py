"""Loopback-only HTTP API for the task surface (stdlib only).

Binding is restricted to ``127.0.0.1`` (``localhost`` is normalized to it);
non-loopback hosts are rejected before a socket is opened. Every request must
carry bearer-token authentication read from a ``0600`` token file and compared
with :func:`hmac.compare_digest`. The token file is re-validated on each
request, so a deleted, replaced or loosened file fails closed.

Endpoints (also available under ``/v1/task/...``)::

    POST /task/start          POST /task/status (GET also)
    POST /task/pause          POST /task/resume
    POST /task/stop           POST /task/inject
    POST /task/respond        GET|POST /task/events
    GET  /task/screenshots    POST /task/screenshots   (capture)
    POST /task/action         POST /task/approval
    POST /task/request-input  GET  /task/events/stream  (SSE)

Operator view (mounted :class:`~savvy.operator_view.OperatorView`)::

    GET  /task/operator/status     GET  /task/operator/events
    GET  /task/operator/stream     (SSE ``operator.frame``)
    POST /task/operator/frame      POST /task/operator/acquire
    POST /task/operator/heartbeat  POST /task/operator/release
    POST /task/operator/inject     (gate + ApprovalAuthority-checked)

Request bodies are JSON objects bounded by ``MAX_REQUEST_BYTES``; no shell,
subprocess or arbitrary file read exists anywhere in this module. Errors are
JSON ``{"error": ..., "code": ...}`` with a stable machine code. Unsupported
capabilities (for example screenshot capture with the core adapter) return
``501`` with ``screenshot_unsupported``.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping

from .gate import GateDecision, classify
from .operator_view import (
    DEFAULT_TTL_S,
    CursorExpired,
    OperatorError,
    OperatorView,
    parse_action,
)
from .task_service import TaskError, TaskService

MAX_REQUEST_BYTES = 64 * 1024
MAX_URL_LENGTH = 8192
MAX_TOKEN_BYTES = 4096
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class TokenFileError(TaskError):
    """The token file is missing, unsafe, or malformed (fail closed)."""

    code = "invalid_token_file"
    http_status = 500


class AuthError(TaskError):
    """Missing or invalid bearer token (HTTP 401 / CLI auth failure)."""

    code = "unauthorized"
    http_status = 401


class TransportError(TaskError):
    """The local task server is unreachable or replied with malformed data."""

    code = "transport_error"
    http_status = 503


class TaskHttpError(TaskError):
    """Server returned a structured task error over HTTP."""

    def __init__(self, message: str, *, code: str = "http_error",
                 http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = int(http_status)


def load_token_file(path: str | Path) -> str:
    """Read a bearer token from a regular, non-symlink, 0600 file.

    Fails closed on any permission, type, size or content problem. On POSIX
    the check is done on the open file descriptor so the validated inode is
    the one read.
    """
    target = Path(path)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        raise TokenFileError(
            f"token file unavailable: {type(exc).__name__}"
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise TokenFileError("token file must be a regular file")
        if os.name != "nt":
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o077:
                raise TokenFileError(
                    f"token file permissions must be 0600 (got {mode:04o})"
                )
            if not (mode & stat.S_IRUSR):
                raise TokenFileError("token file is not readable by its owner")
        if info.st_size <= 0 or info.st_size > MAX_TOKEN_BYTES:
            raise TokenFileError("token file size is invalid")
        raw = os.read(fd, MAX_TOKEN_BYTES + 1)
    except OSError as exc:
        raise TokenFileError(f"token file read failed: {type(exc).__name__}") from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(raw) > MAX_TOKEN_BYTES:
        raise TokenFileError("token file size is invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TokenFileError("token file must be UTF-8") from None
    token = text.strip()
    if not token:
        raise TokenFileError("token file is empty")
    if any(ch.isspace() for ch in token):
        raise TokenFileError("token must not contain whitespace")
    return token


def write_token_file(path: str | Path, token: str | None = None) -> str:
    """Create/replace a 0600 token file (explicit host setup helper)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    value = token if token is not None else secrets.token_hex(32)
    if not isinstance(value, str) or not value.strip() or any(ch.isspace() for ch in value.strip()):
        raise ValueError("token must be a non-empty string without whitespace")
    value = value.strip()
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(target), flags, 0o600)
    try:
        os.write(fd, (value + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return value


def _header_token(headers: Mapping[str, str]) -> str | None:
    auth = headers.get("Authorization") if hasattr(headers, "get") else None
    if isinstance(auth, str):
        parts = auth.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip() or None
        if len(parts) == 1 and parts[0]:
            return None  # malformed scheme
    alt = headers.get("X-Savvy-Token") if hasattr(headers, "get") else None
    if isinstance(alt, str) and alt.strip():
        return alt.strip()
    return None


class TokenAuth:
    """Loads the token from a 0600 file and verifies headers in constant time."""

    def __init__(self, token_file: str | Path) -> None:
        self.path = Path(token_file)
        # Validate at construction: a missing/unsafe token file fails closed
        # before a socket is bound.
        load_token_file(self.path)

    def verify_headers(self, headers: Mapping[str, str]) -> bool:
        try:
            expected = load_token_file(self.path).encode("utf-8")
        except TokenFileError:
            return False
        provided = _header_token(headers)
        provided_bytes = (provided or "").encode("utf-8")
        matched = hmac.compare_digest(provided_bytes, expected)
        return bool(provided) and matched


def validate_listen_host(host: str) -> str:
    """Only literal loopback ``127.0.0.1`` (or ``localhost``) may bind."""
    if not isinstance(host, str) or not host.strip():
        raise ValueError("task server host must be 127.0.0.1")
    normalized = host.strip().lower()
    if normalized == "localhost":
        return "127.0.0.1"
    if normalized != "127.0.0.1":
        raise ValueError(
            f"task server binds loopback only (127.0.0.1), got {host!r}"
        )
    return "127.0.0.1"


class _BadRequest(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


_OUTCOME_HTTP = {
    "executed": 200,
    "dry_run": 200,
    "needs_approval": 409,
    "approval_denied": 403,
    "blocked": 403,
    "unsupported": 501,
    "failed": 409,
    "cancelled": 409,
    "error": 500,
}

_OPERATOR_HTTP = {
    "frame_capture_failed": 501,
    "cursor_expired": 410,
    "takeover_required": 409,
    "takeover_conflict": 409,
    "lease_expired": 409,
    "takeover_denied": 403,
}


class TaskRequestHandler(BaseHTTPRequestHandler):
    server_version = "SavvyTask/1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    # -- response helpers ---------------------------------------------------
    def _send(self, status: int, data: bytes, content_type: str,
              extra: Mapping[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status: int, payload: Mapping[str, Any],
              extra: Mapping[str, str] | None = None) -> None:
        data = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
        self._send(status, data, "application/json; charset=utf-8", extra)

    def _error(self, status: int, code: str, message: str,
               extra: Mapping[str, str] | None = None) -> None:
        self._json(status, {"error": message, "code": code}, extra)

    # -- request helpers ----------------------------------------------------
    def _authorize(self) -> bool:
        auth: TokenAuth = self.server.auth  # type: ignore[attr-defined]
        if auth.verify_headers(self.headers):
            return True
        self._error(401, "unauthorized", "missing or invalid bearer token",
                    {"WWW-Authenticate": "Bearer"})
        return False

    def _split_target(self) -> tuple[str, dict[str, list[str]]]:
        if len(self.path) > MAX_URL_LENGTH:
            raise _BadRequest(414, "uri_too_long", "request target too long")
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path.startswith("/v1/task/"):
            path = path[3:]
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        return path, query

    def _read_json_object(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            raise _BadRequest(400, "unsupported_transfer_encoding",
                              "chunked request bodies are not supported")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise _BadRequest(411, "length_required", "Content-Length is required")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise _BadRequest(400, "invalid_content_length",
                              "Content-Length must be an integer") from None
        if length < 0:
            raise _BadRequest(400, "invalid_content_length",
                              "Content-Length must be non-negative")
        if length > MAX_REQUEST_BYTES:
            self.close_connection = True
            raise _BadRequest(413, "payload_too_large",
                              f"request body exceeds {MAX_REQUEST_BYTES} bytes")
        if length == 0:
            raise _BadRequest(400, "invalid_json", "request body is empty")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise _BadRequest(400, "truncated_body", "request body was truncated")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _BadRequest(400, "invalid_json", "request body must be valid JSON") from None
        if not isinstance(body, dict):
            raise _BadRequest(400, "invalid_body", "request body must be a JSON object")
        return body

    def _param(self, body: Mapping[str, Any], query: Mapping[str, list[str]],
               name: str) -> Any:
        if name in body:
            return body[name]
        values = query.get(name)
        if values:
            return values[0]
        return None

    def _required_str(self, body: Mapping[str, Any],
                      query: Mapping[str, list[str]], name: str) -> str:
        value = self._param(body, query, name)
        if not isinstance(value, str) or not value.strip():
            raise _BadRequest(400, "invalid_request", f"{name} is required")
        return value

    def _optional_int(self, value: Any, name: str) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise _BadRequest(400, "invalid_request", f"{name} must be an integer")
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            raise _BadRequest(400, "invalid_request", f"{name} must be an integer") from None
        return parsed

    def _bool_flag(self, value: Any, name: str) -> bool:
        if value is None or value == "":
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("1", "true", "yes", "on"):
                return True
            if lowered in ("0", "false", "no", "off"):
                return False
        raise _BadRequest(400, "invalid_request", f"{name} must be a boolean")

    def _operator(self) -> OperatorView:
        return self.server.operator_view  # type: ignore[attr-defined]

    # -- verbs --------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def _dispatch(self, method: str) -> None:
        if not self._authorize():
            self.close_connection = True
            return
        try:
            path, query = self._split_target()
        except _BadRequest as exc:
            self._error(exc.status, exc.code, str(exc))
            return
        try:
            if method == "GET":
                self._route_get(path, query)
            elif method == "POST":
                self._route_post(path, query)
            else:
                self._error(405, "method_not_allowed", "method not allowed",
                            {"Allow": "GET, POST"})
        except _BadRequest as exc:
            self._error(exc.status, exc.code, str(exc))
        except OperatorError as exc:
            code = getattr(exc, "code", "operator_error")
            self._error(_OPERATOR_HTTP.get(code, 400), code, str(exc))
        except TaskError as exc:
            status = int(getattr(exc, "http_status", 400) or 400)
            self._error(status, getattr(exc, "code", "task_error"), str(exc))
        except Exception:
            # Fail closed: never leak internals or a traceback to the client.
            self._error(500, "internal_error", "internal error")

    def _route_get(self, path: str, query: Mapping[str, list[str]]) -> None:
        service: TaskService = self.server.service  # type: ignore[attr-defined]
        if path == "/task/status":
            task_id = self._param({}, query, "task_id")
            self._json(200, service.status(task_id))
            return
        if path == "/task/events":
            task_id = self._param({}, query, "task_id")
            after = self._optional_int(self._param({}, query, "after"), "after")
            limit = self._optional_int(self._param({}, query, "limit"), "limit")
            self._json(200, service.events(task_id, after=after, limit=limit))
            return
        if path in ("/task/events/stream", "/task/stream"):
            self._stream_events(query)
            return
        if path == "/task/screenshots":
            task_id = self._param({}, query, "task_id")
            self._json(200, service.screenshots(task_id))
            return
        if path == "/task/operator/status":
            self._json(200, self._operator().status())
            return
        if path == "/task/operator/events":
            after = self._optional_int(self._param({}, query, "after"), "after")
            limit = self._optional_int(self._param({}, query, "limit"), "limit")
            include = self._bool_flag(
                self._param({}, query, "include_bytes"), "include_bytes")
            view = self._operator()
            kwargs: dict[str, Any] = {"include_bytes": include}
            if after is not None:
                kwargs["after"] = after
            if limit is not None:
                kwargs["limit"] = limit
            self._json(200, {
                "events": view.events(**kwargs),
                "latest_seq": view.latest_seq,
            })
            return
        if path == "/task/operator/stream":
            self._stream_operator(query)
            return
        if path in ("/task/start", "/task/pause", "/task/resume", "/task/stop",
                    "/task/inject", "/task/respond", "/task/action",
                    "/task/approval", "/task/request-input",
                    "/task/operator/frame", "/task/operator/acquire",
                    "/task/operator/heartbeat", "/task/operator/release",
                    "/task/operator/inject"):
            self._error(405, "method_not_allowed",
                        "use POST for this endpoint", {"Allow": "POST"})
            return
        self._error(404, "not_found", "not found")

    def _route_post(self, path: str, query: Mapping[str, list[str]]) -> None:
        service: TaskService = self.server.service  # type: ignore[attr-defined]
        body = self._read_json_object()
        if path == "/task/start":
            goal = body.get("goal", "")
            if not isinstance(goal, str):
                raise _BadRequest(400, "invalid_request", "goal must be a string")
            task_id = body.get("task_id")
            steps = body.get("steps") if "steps" in body else None
            result = service.start_task(
                goal, task_id=task_id, steps=steps, wait=False
            )
            self._json(200, result)
            return
        if path == "/task/status":
            task_id = self._param(body, query, "task_id")
            self._json(200, service.status(task_id))
            return
        if path == "/task/pause":
            self._json(200, service.pause(self._param(body, query, "task_id")))
            return
        if path == "/task/resume":
            self._json(200, service.resume(self._param(body, query, "task_id")))
            return
        if path == "/task/stop":
            self._json(200, service.stop(self._param(body, query, "task_id")))
            return
        if path == "/task/inject":
            task_id = self._param(body, query, "task_id")
            message = self._required_str(body, {}, "message")
            self._json(200, service.inject(task_id, message))
            return
        if path == "/task/respond":
            task_id = self._param(body, query, "task_id")
            request_id = self._param(body, query, "request_id")
            message = self._required_str(body, {}, "message")
            self._json(200, service.respond(task_id, request_id, message))
            return
        if path == "/task/request-input":
            task_id = self._param(body, query, "task_id")
            prompt = self._required_str(body, {}, "prompt")
            request_id = service.request_input(task_id, prompt)
            status = service.status(task_id)
            self._json(200, {
                "task_id": status["task_id"],
                "request_id": request_id,
                "state": status["state"],
                "status": status["status"],
            })
            return
        if path == "/task/events":
            task_id = self._param(body, query, "task_id")
            after = self._optional_int(self._param(body, query, "after"), "after")
            limit = self._optional_int(self._param(body, query, "limit"), "limit")
            self._json(200, service.events(task_id, after=after, limit=limit))
            return
        if path == "/task/screenshots":
            task_id = self._param(body, query, "task_id")
            name = body.get("name", "screenshot")
            if not isinstance(name, str):
                raise _BadRequest(400, "invalid_request", "name must be a string")
            self._json(200, service.capture_screenshot(task_id, name=name))
            return
        if path == "/task/action":
            task_id = self._param(body, query, "task_id")
            if isinstance(body.get("action"), Mapping):
                action_payload: Any = body["action"]
            else:
                action_payload = {
                    key: body[key] for key in ("kind", "text", "target")
                    if key in body
                }
            approval_id = body.get("approval_id")
            outcome = service.submit_action(
                task_id, action_payload, approval_id=approval_id
            )
            status = _OUTCOME_HTTP.get(outcome.get("status", ""), 409)
            self._json(status, outcome)
            return
        if path == "/task/approval":
            task_id = self._param(body, query, "task_id")
            has_action = isinstance(body.get("action"), Mapping) or any(
                key in body for key in ("kind", "text", "target")
            )
            if isinstance(body.get("action"), Mapping):
                action_payload: Any = body["action"]
            elif has_action:
                action_payload = {
                    key: body[key] for key in ("kind", "text", "target")
                    if key in body
                }
            else:
                action_payload = None
            source = body.get("source", "human")
            if not isinstance(source, str):
                raise _BadRequest(400, "invalid_request", "source must be a string")
            approval_id = body.get("approval_id")
            decision = body.get("decision")
            actor = body.get("actor", source)
            if approval_id is not None or decision is not None:
                if not isinstance(actor, str):
                    raise _BadRequest(400, "invalid_request", "actor must be a string")
                self._json(200, service.decide_approval(
                    approval_id,
                    decision if decision is not None else "approved",
                    action_payload=action_payload,
                    actor=actor,
                    task_id=task_id,
                ))
                return
            self._json(200, service.issue_approval(
                action_payload if action_payload is not None else {},
                task_id=task_id,
                source=source,
            ))
            return
        if path.startswith("/task/operator/"):
            self._route_operator_post(path, body, query)
            return
        self._error(404, "not_found", "not found")

    def _route_operator_post(self, path: str, body: Mapping[str, Any],
                             query: Mapping[str, list[str]]) -> None:
        service: TaskService = self.server.service  # type: ignore[attr-defined]
        view = self._operator()
        if path == "/task/operator/frame":
            width = self._optional_int(self._param(body, query, "width"), "width")
            height = self._optional_int(self._param(body, query, "height"), "height")
            record = view.grab(960 if width is None else width,
                               540 if height is None else height)
            self._json(200, {"frame": record.to_event(), "latest_seq": view.latest_seq})
            return
        if path == "/task/operator/acquire":
            operator = body.get("operator")
            if not isinstance(operator, str) or not operator.strip():
                raise _BadRequest(400, "invalid_request", "operator is required")
            ttl_s = self._optional_int(body.get("ttl_s"), "ttl_s")
            lease = view.acquire(operator, DEFAULT_TTL_S if ttl_s is None else ttl_s)
            self._json(200, {"lease_id": lease.lease_id, "status": view.status()})
            return
        if path == "/task/operator/heartbeat":
            lease_id = self._required_str(body, query, "lease_id")
            extend_s = self._optional_int(body.get("extend_s"), "extend_s")
            view.heartbeat(lease_id, extend_s=extend_s)
            self._json(200, view.status())
            return
        if path == "/task/operator/release":
            lease_id = self._required_str(body, query, "lease_id")
            view.release(lease_id)
            self._json(200, view.status())
            return
        if path == "/task/operator/inject":
            lease_id = self._required_str(body, query, "lease_id")
            if isinstance(body.get("action"), Mapping):
                action_payload: Any = body["action"]
            else:
                action_payload = {
                    key: body[key] for key in ("kind", "text", "target")
                    if key in body
                }
            action = parse_action(action_payload)
            approval_id = body.get("approval_id")
            if approval_id is not None and (
                    not isinstance(approval_id, str) or not approval_id.strip()):
                raise _BadRequest(400, "invalid_request",
                                  "approval_id must be a non-empty string")
            _risk, decision, _reason = classify(action)
            if decision is GateDecision.CONFIRM and approval_id:
                # Validate the lease before burning a single-use approval.
                view.heartbeat(lease_id)
                denial = service.consume_approval(action, approval_id)
                if denial:
                    self._error(403, "approval_denied",
                                f"approval rejected: {denial}")
                    return
            plan = view.inject(lease_id, action, approval_id=approval_id)
            self._json(200, plan.to_dict())
            return
        self._error(404, "not_found", "not found")

    # -- SSE ----------------------------------------------------------------
    def _stream_events(self, query: Mapping[str, list[str]]) -> None:
        service: TaskService = self.server.service  # type: ignore[attr-defined]
        task_id = self._param({}, query, "task_id")
        status = service.status(task_id)
        resolved_id = status["task_id"]
        after_value = self._param({}, query, "after")
        if after_value is None:
            after_value = self.headers.get("Last-Event-ID")
        after = self._optional_int(after_value, "after")
        if after is None:
            after = -1
        if after < -1:
            raise _BadRequest(400, "invalid_request", "after must be >= -1")
        # Validate before headers so errors stay JSON.
        service.events(resolved_id, after=after, limit=0)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.flush()
        except OSError:
            return
        last = after
        last_heartbeat = time.monotonic()
        stopping = self.server.stopping  # type: ignore[attr-defined]
        while not stopping.is_set():
            try:
                events = service.wait_for_events(resolved_id, last, timeout=0.25)
            except TaskError:
                break
            if events:
                for event in events:
                    payload = json.dumps(
                        event, sort_keys=True, ensure_ascii=True
                    )
                    kind = str(event.get("kind", "event")).replace("\n", " ").replace("\r", " ")
                    chunk = (
                        f"id: {int(event['seq'])}\n"
                        f"event: {kind}\n"
                        f"data: {payload}\n\n"
                    )
                    try:
                        self.wfile.write(chunk.encode("utf-8"))
                        self.wfile.flush()
                    except OSError:
                        return
                    last = int(event["seq"])
                last_heartbeat = time.monotonic()
            elif time.monotonic() - last_heartbeat >= 15.0:
                try:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                except OSError:
                    return
                last_heartbeat = time.monotonic()

    def _stream_operator(self, query: Mapping[str, list[str]]) -> None:
        view = self._operator()
        after_value = self._param({}, query, "after")
        if after_value is None:
            after_value = self.headers.get("Last-Event-ID")
        after = self._optional_int(after_value, "after")
        if after is None:
            after = -1
        if after < -1:
            raise _BadRequest(400, "invalid_request", "after must be >= -1")
        include = self._bool_flag(
            self._param({}, query, "include_bytes"), "include_bytes")
        # Validate the cursor before headers so errors stay JSON.
        try:
            view.events(after=after, limit=0, include_bytes=include)
        except CursorExpired as exc:
            raise _BadRequest(410, "cursor_expired", str(exc)) from None

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.flush()
        except OSError:
            return
        last = after
        last_heartbeat = time.monotonic()
        stopping = self.server.stopping  # type: ignore[attr-defined]
        while not stopping.is_set():
            try:
                events = view.events(after=last, limit=50, include_bytes=include)
            except CursorExpired as exc:
                payload = json.dumps(
                    {"code": "cursor_expired", "error": str(exc)},
                    sort_keys=True, ensure_ascii=True)
                try:
                    self.wfile.write(
                        f"event: operator.error\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    pass
                return
            if not events:
                if time.monotonic() - last_heartbeat >= 15.0:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except OSError:
                        return
                    last_heartbeat = time.monotonic()
                else:
                    time.sleep(0.1)
                continue
            for event in events:
                payload = json.dumps(event, sort_keys=True, ensure_ascii=True)
                chunk = (
                    f"id: {int(event['seq'])}\n"
                    f"event: operator.frame\n"
                    f"data: {payload}\n\n"
                )
                try:
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    return
                last = int(event["seq"])
            last_heartbeat = time.monotonic()


class TaskHTTPServer(ThreadingHTTPServer):
    """Loopback-only threaded HTTP server carrying a :class:`TaskService`."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: TaskService,
                 auth: TokenAuth, operator_view: OperatorView | None = None) -> None:
        self.service = service
        self.auth = auth
        self.operator_view = (
            operator_view if operator_view is not None
            else OperatorView(receipts=service.receipts)
        )
        self.stopping = threading.Event()
        super().__init__(address, TaskRequestHandler)


class TaskServer:
    """Start/stop the authenticated loopback task HTTP API."""

    def __init__(self, service: TaskService, token_file: str | Path,
                 host: str = "127.0.0.1", port: int = 0,
                 operator_view: OperatorView | None = None) -> None:
        if not isinstance(service, TaskService):
            raise TypeError("service must be a TaskService")
        if operator_view is not None and not isinstance(operator_view, OperatorView):
            raise TypeError("operator_view must be an OperatorView")
        self.service = service
        self.host = validate_listen_host(host)
        self.port = int(port)
        if self.port < 0 or self.port > 65535:
            raise ValueError(f"invalid port {port!r}")
        self.auth = TokenAuth(token_file)
        self.token_file = Path(token_file)
        self.operator_view = (
            operator_view if operator_view is not None
            else OperatorView(receipts=service.receipts)
        )
        self._httpd: TaskHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "TaskServer":
        if self._httpd is not None:
            return self
        self._httpd = TaskHTTPServer(
            (self.host, self.port), self.service, self.auth, self.operator_view
        )
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="savvy-task-http",
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        httpd, thread = self._httpd, self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.stopping.set()
            self.service.notify_waiters()
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> "TaskServer":
        return self.start()

    def __exit__(self, *exc) -> bool:
        self.stop()
        return False


# -- stdlib HTTP client (CLI and bridges) -----------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class TaskHttpClient:
    """Small authenticated client for the loopback task API."""

    def __init__(self, base_url: str, token_file: str | Path,
                 timeout: float = 10.0) -> None:
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an http(s) URL")
        parts = urllib.parse.urlsplit(base_url)
        if parts.username is not None or parts.password is not None:
            raise ValueError("base_url must not contain credentials")
        if parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("task API client only talks to loopback hosts")
        self.base_url = base_url.rstrip("/")
        self.token_file = Path(token_file)
        self.timeout = float(timeout)
        # Fail closed at construction if the token file is missing/unsafe.
        load_token_file(self.token_file)

    def _request(self, method: str, path: str, *, body: Mapping[str, Any] | None = None,
                 query: Mapping[str, Any] | None = None,
                 timeout: float | None = None) -> Any:
        token = load_token_file(self.token_file)
        url = self.base_url + path
        if query:
            clean = {key: value for key, value in query.items() if value is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        data = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        if body is not None:
            data = json.dumps(body, sort_keys=True, ensure_ascii=True).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(request, timeout=timeout or self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
            payload: dict[str, Any] = {}
            if raw and len(raw) <= MAX_RESPONSE_BYTES:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        payload = parsed
                except (UnicodeDecodeError, ValueError):
                    payload = {}
            code = str(payload.get("code") or f"http_{exc.code}")
            message = str(payload.get("error") or f"HTTP {exc.code}")
            if exc.code == 401:
                raise AuthError(message) from None
            raise TaskHttpError(message, code=code, http_status=int(exc.code)) from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise TransportError(f"task server unreachable: {type(exc).__name__}") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TransportError("task server response too large")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            raise TransportError("task server returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise TransportError("task server returned a non-object reply")
        return payload

    def start(self, goal: str = "", *, task_id: str | None = None,
              steps: Any = None) -> dict[str, Any]:
        body: dict[str, Any] = {"goal": goal}
        if task_id is not None:
            body["task_id"] = task_id
        if steps is not None:
            body["steps"] = steps
        return self._request("POST", "/task/start", body=body)

    def status(self, task_id: str | None = None) -> dict[str, Any]:
        return self._request("GET", "/task/status", query={"task_id": task_id})

    def pause(self, task_id: str | None = None) -> dict[str, Any]:
        body = {} if task_id is None else {"task_id": task_id}
        return self._request("POST", "/task/pause", body=body)

    def resume(self, task_id: str | None = None) -> dict[str, Any]:
        body = {} if task_id is None else {"task_id": task_id}
        return self._request("POST", "/task/resume", body=body)

    def stop(self, task_id: str | None = None) -> dict[str, Any]:
        body = {} if task_id is None else {"task_id": task_id}
        return self._request("POST", "/task/stop", body=body)

    def inject(self, message: str, task_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"message": message}
        if task_id is not None:
            body["task_id"] = task_id
        return self._request("POST", "/task/inject", body=body)

    def respond(self, message: str, *, task_id: str | None = None,
                request_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"message": message}
        if task_id is not None:
            body["task_id"] = task_id
        if request_id is not None:
            body["request_id"] = request_id
        return self._request("POST", "/task/respond", body=body)

    def request_input(self, prompt: str, task_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"prompt": prompt}
        if task_id is not None:
            body["task_id"] = task_id
        return self._request("POST", "/task/request-input", body=body)

    def events(self, task_id: str | None = None, *, after: int | None = None,
               limit: int | None = None) -> dict[str, Any]:
        return self._request("GET", "/task/events", query={
            "task_id": task_id, "after": after, "limit": limit,
        })

    def screenshots(self, task_id: str | None = None) -> dict[str, Any]:
        return self._request("GET", "/task/screenshots", query={"task_id": task_id})

    def capture_screenshot(self, task_id: str | None = None, *,
                           name: str = "screenshot") -> dict[str, Any]:
        body: dict[str, Any] = {"name": name}
        if task_id is not None:
            body["task_id"] = task_id
        return self._request("POST", "/task/screenshots", body=body)

    def submit_action(self, action: Mapping[str, Any], *, task_id: str | None = None,
                      approval_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"action": dict(action)}
        if task_id is not None:
            body["task_id"] = task_id
        if approval_id is not None:
            body["approval_id"] = approval_id
        return self._request("POST", "/task/action", body=body)

    def issue_approval(self, action: Mapping[str, Any], *, task_id: str | None = None,
                       source: str = "human") -> dict[str, Any]:
        body: dict[str, Any] = {"action": dict(action), "source": source}
        if task_id is not None:
            body["task_id"] = task_id
        return self._request("POST", "/task/approval", body=body)

    def decide_approval(self, approval_id: str, decision: str, *,
                        action: Mapping[str, Any] | None = None,
                        task_id: str | None = None,
                        actor: str = "human") -> dict[str, Any]:
        body: dict[str, Any] = {
            "approval_id": approval_id,
            "decision": decision,
            "actor": actor,
        }
        if action is not None:
            body["action"] = dict(action)
        if task_id is not None:
            body["task_id"] = task_id
        return self._request("POST", "/task/approval", body=body)

    # -- operator view -------------------------------------------------------
    def operator_status(self) -> dict[str, Any]:
        return self._request("GET", "/task/operator/status")

    def operator_events(self, *, after: int | None = None,
                        limit: int | None = None,
                        include_bytes: bool = False) -> dict[str, Any]:
        query: dict[str, Any] = {"after": after, "limit": limit}
        if include_bytes:
            query["include_bytes"] = 1
        return self._request("GET", "/task/operator/events", query=query)

    def operator_frame(self, width: int = 960, height: int = 540) -> dict[str, Any]:
        return self._request("POST", "/task/operator/frame",
                             body={"width": width, "height": height})

    def operator_acquire(self, operator: str, *,
                         ttl_s: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"operator": operator}
        if ttl_s is not None:
            body["ttl_s"] = ttl_s
        return self._request("POST", "/task/operator/acquire", body=body)

    def operator_heartbeat(self, lease_id: str, *,
                           extend_s: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"lease_id": lease_id}
        if extend_s is not None:
            body["extend_s"] = extend_s
        return self._request("POST", "/task/operator/heartbeat", body=body)

    def operator_release(self, lease_id: str) -> dict[str, Any]:
        return self._request("POST", "/task/operator/release",
                             body={"lease_id": lease_id})

    def operator_inject(self, lease_id: str, action: Mapping[str, Any], *,
                        approval_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"lease_id": lease_id, "action": dict(action)}
        if approval_id is not None:
            body["approval_id"] = approval_id
        return self._request("POST", "/task/operator/inject", body=body)
