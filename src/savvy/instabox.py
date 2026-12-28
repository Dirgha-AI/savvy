"""InstaBox sandbox transport and gated offload plug.

InstaBox gives each agent a Linux machine of its own in the cloud
(https://instabox.sh). This module is the clean-room client Savvy uses to
offload heavy processing -- model serving, evaluations, training -- to an
InstaBox machine: list, create, run a command, pause, resume, stop, start
and delete machines over the documented REST API.

Savvy core stays stdlib-only: the transport is injectable, defaults to
stdlib ``urllib`` only when a caller explicitly builds
:class:`UrllibInstaboxTransport`, and nothing in ``import savvy`` opens a
socket. The API key is sent only in the ``X-API-Key`` header and never
appears in URLs, reprs, receipts or error messages.

Gated dispatch follows the rest of Savvy: dry-run is the default, mutating
calls need explicit approval, a command is classified by the gate before
dispatch, and every path appends a hash-only receipt.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .gate import Action, ActuationMode, GateDecision, classify
from .receipts import ReceiptLog, timing_payload

DEFAULT_BASE_URL = "https://api.instabox.sh"
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 660.0
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_EXEC_TIMEOUT_S = 600
EXEC_GRACE_S = 30
DEFAULT_EXEC_TIMEOUT_S = 60
UNAVAILABLE_COOLDOWN_S = 30.0

#: Operations the plug accepts. Reads never need approval; writes do.
OPERATIONS = (
    "list", "get", "usage", "create", "exec",
    "suspend", "resume", "stop", "start", "delete",
)
READ_OPERATIONS = frozenset({"list", "get", "usage"})
MUTATING_OPERATIONS = frozenset(OPERATIONS) - READ_OPERATIONS
LIFECYCLE_ACTIONS = ("suspend", "resume", "stop", "start")
STATUSES = ("dry_run", "executed", "needs_approval", "blocked", "unavailable")

#: Response headers that could carry credentials; dropped before storage.
SENSITIVE_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key",
})

_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})


class InstaboxError(RuntimeError):
    """Base for client and transport failures; ``code`` is the stable name."""

    code = "instabox_error"

    def __init__(self, message: str, *, method: str = "", path: str = "",
                 status: int | None = None) -> None:
        self.method = method
        self.path = path
        self.status = status
        detail = message
        if method or path:
            detail = f"{method} {path}: {message}".strip()
        if status is not None:
            detail += f" (HTTP {status})"
        super().__init__(detail)


class InstaboxAuthError(InstaboxError):
    """The service rejected the API key (HTTP 401/403) or none was set."""

    code = "auth_denied"


class InstaboxNotFound(InstaboxError):
    """The service has no such machine or route (HTTP 404)."""

    code = "not_found"


class InstaboxTimeout(InstaboxError):
    """The request exceeded the bounded timeout."""

    code = "timeout"


class InstaboxUnreachable(InstaboxError):
    """The service could not be reached at all."""

    code = "unreachable"


class InstaboxProtocolError(InstaboxError):
    """The service answered with something that is not a valid response."""

    code = "bad_response"


class InstaboxValidationError(InstaboxError):
    """The request was refused before any network call."""

    code = "validation"


def _bounded_timeout(value: float) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"timeout must be a number, got {value!r}") from exc
    if not 0 < timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT_S}], got {timeout}")
    return timeout


def sanitize_headers(headers) -> dict[str, str]:
    """Copy headers, dropping credential-bearing names and capping sizes."""
    safe: dict[str, str] = {}
    for key, value in dict(headers or {}).items():
        name = str(key)
        if name.lower() in SENSITIVE_HEADERS:
            continue
        safe[name] = str(value)[:4096]
    return safe


def _validate_path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise InstaboxValidationError("path must start with /", path=str(path))
    if any(ch in path for ch in ("?", "#", "\\", "\r", "\n", "\x00")):
        raise InstaboxValidationError("path carries a query, fragment or control character", path=path)
    if ".." in path.split("/"):
        raise InstaboxValidationError("path traversal is not allowed", path=path)
    return path


def _machine_id(value: str) -> str:
    """Validate a machine id (``m_...``) before it enters a URL path."""
    if not isinstance(value, str) or not value.strip():
        raise InstaboxValidationError("machine id is required")
    machine_id = value.strip()
    if not machine_id.startswith("m_") or not machine_id[2:].replace("-", "").isalnum():
        raise InstaboxValidationError(
            f"machine id must look like m_..., got {value!r}")
    return machine_id


@dataclass(frozen=True)
class InstaboxResponse:
    """One HTTP answer: status, sanitized headers and raw body bytes."""

    status_code: int
    headers: dict[str, str]
    body: bytes = b""

    def __post_init__(self) -> None:
        if not isinstance(self.status_code, int) or isinstance(self.status_code, bool):
            raise TypeError("status_code must be an int")
        if not isinstance(self.body, (bytes, bytearray)):
            raise TypeError("body must be bytes")
        object.__setattr__(self, "body", bytes(self.body))
        object.__setattr__(self, "headers", sanitize_headers(self.headers))

    @property
    def ok(self) -> bool:
        """True for a 2xx status."""
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        """Body decoded as UTF-8 with replacement (never raises)."""
        return self.body.decode("utf-8", "replace")

    @property
    def body_sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    def json(self) -> Any:
        """Parse the body as JSON; a malformed body fails closed."""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise InstaboxProtocolError(f"response is not valid JSON: {exc}") from None


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the API key must not travel to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@runtime_checkable
class InstaboxTransport(Protocol):
    """The one network-touching seam; injected everywhere else."""

    def request(self, method: str, path: str, *,
                json_body: Mapping[str, Any] | None = None,
                headers: Mapping[str, str] | None = None,
                timeout_s: float | None = None) -> InstaboxResponse:
        ...

    def close(self) -> None:
        ...


class UrllibInstaboxTransport:
    """Stdlib HTTPS transport for the InstaBox REST API.

    The API key is sent only in the ``X-API-Key`` header. Representations
    mask it, error messages carry method/path/status only, response headers
    are sanitized before they are stored, and redirects are refused so the
    key is never forwarded to another origin.
    """

    def __init__(self, base_url: str = DEFAULT_BASE_URL, *,
                 api_key: str = "", timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        parsed = urllib.parse.urlparse(str(base_url))
        if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("base_url must be https (or loopback for tests)")
        if not parsed.hostname:
            raise ValueError("base_url must name a host")
        self.base_url = str(base_url).rstrip("/")
        self._api_key = str(api_key or "")
        self.timeout_s = _bounded_timeout(timeout_s)
        self._opener = urllib.request.build_opener(_RefuseRedirects())

    def __repr__(self) -> str:
        auth = "set" if self._api_key else "unset"
        return f"UrllibInstaboxTransport(base_url={self.base_url!r}, auth={auth})"

    __str__ = __repr__

    def request(self, method: str, path: str, *,
                json_body: Mapping[str, Any] | None = None,
                headers: Mapping[str, str] | None = None,
                timeout_s: float | None = None) -> InstaboxResponse:
        verb = str(method or "").upper()
        if verb not in _METHODS:
            raise InstaboxValidationError(f"unsupported method {method!r}", method=verb, path=str(path))
        safe_path = _validate_path(path)
        if not self._api_key:
            raise InstaboxAuthError("no API key configured (set INSTABOX_API_KEY)",
                                    method=verb, path=safe_path)
        read_timeout = self.timeout_s if timeout_s is None else _bounded_timeout(timeout_s)
        data = None
        if json_body is not None:
            data = json.dumps(dict(json_body)).encode("utf-8")
        request_headers = {"Accept": "application/json", "X-API-Key": self._api_key}
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        for key, value in dict(headers or {}).items():
            request_headers[str(key)] = str(value)
        request = urllib.request.Request(
            self.base_url + safe_path, data=data, headers=request_headers, method=verb)
        try:
            with self._opener.open(request, timeout=read_timeout) as response:
                body = response.read(MAX_BODY_BYTES + 1)
                if len(body) > MAX_BODY_BYTES:
                    raise InstaboxProtocolError("response body exceeds the size cap",
                                                method=verb, path=safe_path)
                return InstaboxResponse(response.status, dict(response.headers.items()), body)
        except urllib.error.HTTPError as exc:
            body = exc.read(MAX_BODY_BYTES) or b""
            if 300 <= exc.code < 400:
                raise InstaboxProtocolError("redirect refused: credentials are never forwarded",
                                            method=verb, path=safe_path, status=exc.code) from None
            if exc.code in (401, 403):
                raise InstaboxAuthError("service rejected the API key",
                                        method=verb, path=safe_path, status=exc.code) from None
            if exc.code == 404:
                raise InstaboxNotFound("no such machine or route",
                                       method=verb, path=safe_path, status=exc.code) from None
            return InstaboxResponse(exc.code, dict(exc.headers.items()) if exc.headers else {}, body)
        except (socket.timeout, TimeoutError):
            raise InstaboxTimeout("request timed out", method=verb, path=safe_path) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise InstaboxTimeout("request timed out", method=verb, path=safe_path) from None
            raise InstaboxUnreachable("service could not be reached",
                                      method=verb, path=safe_path) from None

    def close(self) -> None:
        self._api_key = ""


class InstaboxClient:
    """Thin typed wrapper over the InstaBox REST API.

    Lifecycle calls carry a fresh ``Idempotency-Key``; delete also echoes
    the machine id in ``X-Confirm-Delete``. Exec takes exactly one of
    ``cmd`` (shell string) or ``argv`` (program and arguments, no shell).
    """

    def __init__(self, transport: InstaboxTransport, *,
                 idempotency_key: Callable[[], str] | None = None) -> None:
        if transport is None:
            raise ValueError("transport is required")
        self.transport = transport
        self._new_key = idempotency_key or (lambda: str(uuid.uuid4()))

    def __repr__(self) -> str:
        return f"InstaboxClient(transport={type(self.transport).__name__})"

    __str__ = __repr__

    def _request(self, method: str, path: str, *,
                 json_body: Mapping[str, Any] | None = None,
                 headers: Mapping[str, str] | None = None,
                 timeout_s: float | None = None) -> InstaboxResponse:
        return self.transport.request(method, path, json_body=json_body, headers=headers,
                                      timeout_s=timeout_s)

    def list_machines(self) -> InstaboxResponse:
        return self._request("GET", "/v1/machines")

    def get_machine(self, machine_id: str) -> InstaboxResponse:
        return self._request("GET", f"/v1/machines/{_machine_id(machine_id)}")

    def get_operation(self, operation_id: str) -> InstaboxResponse:
        if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_id):
            raise InstaboxValidationError(f"invalid operation id {operation_id!r}")
        return self._request("GET", f"/v1/operations/{operation_id}")

    def usage(self) -> InstaboxResponse:
        return self._request("GET", "/v1/usage")

    def create_machine(self, *, name: str | None = None, template_id: str | None = None,
                       vcpus: int | None = None, mem_mib: int | None = None,
                       metadata: Mapping[str, Any] | None = None) -> InstaboxResponse:
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = str(name)
        if template_id is not None:
            body["templateId"] = str(template_id)
        if vcpus is not None:
            body["vcpus"] = int(vcpus)
        if mem_mib is not None:
            body["memMiB"] = int(mem_mib)
        if metadata is not None:
            body["metadata"] = dict(metadata)
        return self._request("POST", "/v1/machines", json_body=body,
                             headers={"Idempotency-Key": self._new_key()})

    def exec_command(self, machine_id: str, *, cmd: str | None = None,
                     argv: list[str] | tuple[str, ...] | None = None,
                     cwd: str | None = None, timeout_seconds: int | None = None,
                     envs: Mapping[str, str] | None = None) -> InstaboxResponse:
        if (cmd is None) == (argv is None):
            raise InstaboxValidationError("exactly one of cmd or argv is required")
        body: dict[str, Any] = {}
        if cmd is not None:
            if not isinstance(cmd, str) or not cmd.strip():
                raise InstaboxValidationError("cmd must be a non-empty string")
            body["cmd"] = cmd
        if argv is not None:
            if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(a, str) for a in argv):
                raise InstaboxValidationError("argv must be a non-empty list of strings")
            body["argv"] = list(argv)
        if cwd is not None:
            body["cwd"] = str(cwd)
        if envs is not None:
            body["envs"] = {str(k): str(v) for k, v in dict(envs).items()}
        if timeout_seconds is not None:
            try:
                timeout = int(timeout_seconds)
            except (TypeError, ValueError):
                raise InstaboxValidationError("timeoutSeconds must be an integer") from None
            if not 1 <= timeout <= MAX_EXEC_TIMEOUT_S:
                raise InstaboxValidationError(
                    f"timeoutSeconds must be in 1..{MAX_EXEC_TIMEOUT_S}, got {timeout}")
            body["timeoutSeconds"] = timeout
        remote_timeout = body.get("timeoutSeconds", DEFAULT_EXEC_TIMEOUT_S)
        return self._request("POST", f"/v1/machines/{_machine_id(machine_id)}/exec",
                             json_body=body, timeout_s=remote_timeout + EXEC_GRACE_S)

    def _lifecycle(self, machine_id: str, action: str) -> InstaboxResponse:
        machine = _machine_id(machine_id)
        return self._request("POST", f"/v1/machines/{machine}/{action}", json_body={},
                             headers={"Idempotency-Key": self._new_key()})

    def suspend(self, machine_id: str) -> InstaboxResponse:
        return self._lifecycle(machine_id, "suspend")

    def resume(self, machine_id: str) -> InstaboxResponse:
        return self._lifecycle(machine_id, "resume")

    def stop(self, machine_id: str) -> InstaboxResponse:
        return self._lifecycle(machine_id, "stop")

    def start(self, machine_id: str) -> InstaboxResponse:
        return self._lifecycle(machine_id, "start")

    def delete_machine(self, machine_id: str) -> InstaboxResponse:
        machine = _machine_id(machine_id)
        return self._request("DELETE", f"/v1/machines/{machine}",
                             headers={"Idempotency-Key": self._new_key(),
                                      "X-Confirm-Delete": machine})

    def find_machine(self, name: str) -> dict[str, Any] | None:
        """Find one machine by exact name; None when absent or unreadable."""
        response = self.list_machines()
        if not response.ok:
            return None
        try:
            data = response.json()
        except InstaboxProtocolError:
            return None
        machines = data.get("machines", []) if isinstance(data, dict) else []
        for machine in machines:
            if isinstance(machine, dict) and machine.get("name") == name:
                return machine
        return None


@dataclass
class InstaboxPlugOutcome:
    """One plug step: status, operation, reason and receipt hash."""

    status: str
    operation: str
    machine: str = ""
    mutating: bool = False
    reason: str = ""
    reason_code: str = ""
    receipt_hash: str = ""
    result: InstaboxResponse | None = None

    @property
    def dispatched(self) -> bool:
        """True only when a request actually reached the transport."""
        return self.result is not None


def _request_hash(operation: str, machine: str, params: Mapping[str, Any]) -> str:
    """Hash of the request shape; the receipt keeps only this digest."""
    payload = {"operation": operation, "machine": machine, "params": dict(params)}
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class InstaboxPlug:
    """InstaBox offload as a Savvy plug: gated, dry-run by default, receipted."""

    def __init__(self, transport: InstaboxTransport | None = None, *,
                 receipts: ReceiptLog | None = None,
                 mode: ActuationMode | str = ActuationMode.DRY_RUN,
                 base_url: str = DEFAULT_BASE_URL,
                 api_key: str = "",
                 timeout_s: float = DEFAULT_TIMEOUT_S,
                 unavailable_cooldown_s: float = UNAVAILABLE_COOLDOWN_S,
                 idempotency_key: Callable[[], str] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if transport is None and base_url:
            transport = UrllibInstaboxTransport(
                base_url, api_key=api_key, timeout_s=timeout_s)
        if not isinstance(unavailable_cooldown_s, (int, float)) or unavailable_cooldown_s < 0:
            raise ValueError("unavailable_cooldown_s must be >= 0")
        self.transport = transport
        self.client = InstaboxClient(transport, idempotency_key=idempotency_key) if transport else None
        self.receipts = receipts
        self.mode = ActuationMode(mode)
        self.unavailable_cooldown_s = float(unavailable_cooldown_s)
        self._clock = clock
        self._unavailable_until = 0.0

    def __repr__(self) -> str:
        auth = "set" if getattr(self.transport, "_api_key", "") else "unset"
        return (f"InstaboxPlug(mode={self.mode.value!r}, "
                f"transport={'yes' if self.transport else 'no'}, auth={auth})")

    __str__ = __repr__

    # -- availability ------------------------------------------------------
    def _cooling_down(self) -> bool:
        return self._clock() < self._unavailable_until

    def _mark_unavailable(self) -> None:
        self._unavailable_until = self._clock() + self.unavailable_cooldown_s

    # -- one gated step ----------------------------------------------------
    def act(self, operation: str, *, machine: str = "",
            params: Mapping[str, Any] | None = None,
            approved: bool = False) -> InstaboxPlugOutcome:
        """Gate, approve, then (live only) dispatch exactly once."""
        op = str(operation or "").strip().lower()
        if op not in OPERATIONS:
            return self._finish("blocked", op, machine, reason_code="unknown_operation",
                                reason=f"operation must be one of {', '.join(OPERATIONS)}")
        if params is not None and not isinstance(params, Mapping):
            return self._finish("blocked", op, machine, reason_code="invalid_params",
                                reason="params must be a mapping")
        values = dict(params or {})
        mutating = op in MUTATING_OPERATIONS
        machine = str(machine or "").strip()

        if op == "exec":
            cmd = values.get("cmd")
            argv = values.get("argv")
            if isinstance(cmd, str) and cmd.strip():
                text = cmd
            elif isinstance(argv, (list, tuple)) and argv:
                text = " ".join(str(part) for part in argv)
            else:
                return self._finish("blocked", op, machine, mutating=True,
                                    reason_code="missing_command",
                                    reason="exec needs cmd or argv")
            action = Action(kind="script", text=text)
        else:
            action = Action(kind="api", text=f"{op} {machine}".strip())
        _, decision, gate_reason = classify(action)
        if decision is GateDecision.BLOCK:
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code="gate_block", reason=gate_reason)

        if op not in ("list", "usage", "create"):
            try:
                machine = _machine_id(machine)
            except InstaboxValidationError as exc:
                return self._finish("blocked", op, machine, mutating=mutating,
                                    reason_code=exc.code, reason=str(exc))
        if op == "create":
            name = values.get("name")
            if name is not None and (not isinstance(name, str) or not name.strip()):
                return self._finish("blocked", op, machine, mutating=True,
                                    reason_code="invalid_name",
                                    reason="name must be a non-empty string")
        if mutating and not approved:
            return self._finish(
                "needs_approval", op, machine, mutating=True,
                reason_code="approval_required",
                reason="mutating operation: pass approved=True after human approval")

        request_hash = _request_hash(op, machine, values)
        if self.mode is ActuationMode.DRY_RUN:
            return self._finish("dry_run", op, machine, mutating=mutating,
                                reason_code="dry_run", reason="dry-run: nothing dispatched",
                                request_hash=request_hash)
        if self.mode not in (ActuationMode.BACKGROUND, ActuationMode.DRIVE):
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code="mode_forbids_dispatch",
                                reason=f"mode {self.mode.value} never dispatches",
                                request_hash=request_hash)
        if self.client is None:
            return self._finish("unavailable", op, machine, mutating=mutating,
                                reason_code="no_transport",
                                reason="no InstaBox transport configured",
                                request_hash=request_hash)
        if self._cooling_down():
            return self._finish("unavailable", op, machine, mutating=mutating,
                                reason_code="cooldown",
                                reason="service unavailable; cooling down",
                                request_hash=request_hash)

        started = time.perf_counter()
        try:
            result = self._dispatch(op, machine, values)
        except InstaboxAuthError:
            self._mark_unavailable()
            return self._finish("unavailable", op, machine, mutating=mutating,
                                reason_code="auth_denied",
                                reason="service rejected the API key",
                                request_hash=request_hash)
        except (InstaboxTimeout, InstaboxUnreachable) as exc:
            self._mark_unavailable()
            return self._finish("unavailable", op, machine, mutating=mutating,
                                reason_code=exc.code, reason="service unavailable",
                                request_hash=request_hash)
        except InstaboxValidationError as exc:
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code=exc.code, reason=str(exc),
                                request_hash=request_hash)
        except InstaboxError as exc:
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code=exc.code, reason=str(exc),
                                request_hash=request_hash)
        dispatch = time.perf_counter() - started
        if not result.ok:
            if result.status_code >= 500:
                return self._finish("unavailable", op, machine, mutating=mutating,
                                    reason_code="upstream_error",
                                    reason=f"upstream returned HTTP {result.status_code}",
                                    result=result, request_hash=request_hash, dispatch=dispatch)
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code="upstream_rejected",
                                reason=f"upstream returned HTTP {result.status_code}",
                                result=result, request_hash=request_hash, dispatch=dispatch)
        return self._finish("executed", op, machine, mutating=mutating,
                            reason_code="dispatched", reason="dispatched",
                            result=result, request_hash=request_hash, dispatch=dispatch)

    def wait_ready(self, machine_id: str, *, timeout_s: float = 180.0,
                   interval_s: float = 2.0,
                   sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
        """Poll a machine until it is running (bounded, read-only)."""
        try:
            machine = _machine_id(machine_id)
        except InstaboxValidationError as exc:
            return {"ok": False, "reason_code": exc.code, "reason": str(exc), "state": ""}
        if self.client is None:
            return {"ok": False, "reason_code": "no_transport",
                    "reason": "no InstaBox transport configured", "state": ""}
        deadline = clock() + max(0.0, float(timeout_s))
        last_state = ""
        while True:
            try:
                response = self.client.get_machine(machine)
            except InstaboxError as exc:
                return {"ok": False, "reason_code": exc.code, "reason": str(exc),
                        "state": last_state}
            if not response.ok:
                code = "upstream_error" if response.status_code >= 500 else "upstream_rejected"
                return {"ok": False, "reason_code": code,
                        "reason": f"upstream returned HTTP {response.status_code}",
                        "state": last_state}
            try:
                data = response.json()
            except InstaboxProtocolError as exc:
                return {"ok": False, "reason_code": exc.code, "reason": str(exc),
                        "state": last_state}
            state = str(data.get("state", "")) if isinstance(data, dict) else ""
            last_state = state
            if state == "running":
                return {"ok": True, "reason_code": "ready", "state": state, "machine": data}
            if state in ("error", "failed", "deleted", "deleting"):
                return {"ok": False, "reason_code": "machine_failed",
                        "reason": f"machine is {state}", "state": state}
            if clock() >= deadline:
                return {"ok": False, "reason_code": "timeout",
                        "reason": f"machine not running after {timeout_s}s (state {state or 'unknown'})",
                        "state": state}
            sleep(interval_s)

    def _dispatch(self, op: str, machine: str, values: Mapping[str, Any]) -> InstaboxResponse:
        client = self.client
        assert client is not None
        if op == "list":
            return client.list_machines()
        if op == "get":
            return client.get_machine(machine)
        if op == "usage":
            return client.usage()
        if op == "create":
            return client.create_machine(
                name=values.get("name"),
                template_id=values.get("templateId", values.get("template_id")),
                vcpus=values.get("vcpus"),
                mem_mib=values.get("memMiB", values.get("mem_mib")),
                metadata=values.get("metadata"))
        if op == "exec":
            return client.exec_command(
                machine,
                cmd=values.get("cmd"),
                argv=values.get("argv"),
                cwd=values.get("cwd"),
                timeout_seconds=values.get("timeoutSeconds", values.get("timeout_seconds")),
                envs=values.get("envs"))
        if op == "delete":
            return client.delete_machine(machine)
        return getattr(client, op)(machine)

    # -- receipts ----------------------------------------------------------
    def _finish(self, status: str, operation: str, machine: str, *,
                mutating: bool = False, reason: str = "", reason_code: str = "",
                request_hash: str = "", result: InstaboxResponse | None = None,
                dispatch: float = 0.0) -> InstaboxPlugOutcome:
        receipt_hash = ""
        if self.receipts is not None:
            payload = {
                **timing_payload(dispatch=dispatch),
                "provider": "instabox",
                "operation": operation,
                "machine_sha256": hashlib.sha256(machine.encode("utf-8")).hexdigest() if machine else "",
                "mutating": bool(mutating),
                "mode": self.mode.value,
                "status": status,
                "reason_code": reason_code,
                "request_sha256": request_hash,
                "response_sha256": result.body_sha256 if result else "",
            }
            receipt_hash = self.receipts.append("instabox", payload)["hash"]
        return InstaboxPlugOutcome(
            status=status, operation=operation, machine=machine,
            mutating=bool(mutating), reason=reason, reason_code=reason_code,
            receipt_hash=receipt_hash, result=result)

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        """Release the transport (if it owns anything) and fail closed after."""
        transport, self.transport = self.transport, None
        self.client = None
        close = getattr(transport, "close", None)
        if callable(close):
            close()
        self._unavailable_until = 0.0

    def __enter__(self) -> "InstaboxPlug":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
