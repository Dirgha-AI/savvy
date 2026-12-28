"""InstaBox offload plug: gate-first, dry-run by default, receipted.

Gated dispatch follows the rest of Savvy: dry-run is the default, mutating
calls need explicit approval, a command is classified by the gate before
dispatch, and every path appends a hash-only receipt.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .gate import Action, ActuationMode, GateDecision, classify
from .instabox import (
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT_S,
    MAX_EXEC_TIMEOUT_S,
    MAX_TIMEOUT_S,
    InstaboxAuthError,
    InstaboxClient,
    InstaboxError,
    InstaboxProtocolError,
    InstaboxResponse,
    InstaboxTimeout,
    InstaboxTransport,
    InstaboxUnreachable,
    InstaboxValidationError,
    UrllibInstaboxTransport,
    _int_field,
    _machine_id,
)
from .receipts import ReceiptLog, timing_payload

MAX_WAIT_S = 3600.0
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


def _bounded_wait(value: float, name: str, maximum: float) -> float:
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= maximum:
        raise ValueError(f"{name} must be in [0, {maximum}], got {value!r}")
    return number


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
    dispatched: bool = False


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
            timeout = values.get("timeoutSeconds", values.get("timeout_seconds"))
            if timeout is not None:
                try:
                    _int_field(timeout, "timeoutSeconds", 1, MAX_EXEC_TIMEOUT_S)
                except InstaboxValidationError as exc:
                    return self._finish("blocked", op, machine, mutating=True,
                                        reason_code=exc.code, reason=str(exc))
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
        needs_approval = mutating or decision is GateDecision.CONFIRM
        if needs_approval and not approved:
            return self._finish(
                "needs_approval", op, machine, mutating=mutating,
                reason_code="approval_required",
                reason="operation needs approval: pass approved=True after human approval")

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
                                request_hash=request_hash, dispatched=True)
        except (InstaboxTimeout, InstaboxUnreachable) as exc:
            self._mark_unavailable()
            return self._finish("unavailable", op, machine, mutating=mutating,
                                reason_code=exc.code, reason="service unavailable",
                                request_hash=request_hash, dispatched=True)
        except InstaboxValidationError as exc:
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code=exc.code, reason=str(exc),
                                request_hash=request_hash)
        except InstaboxError as exc:
            return self._finish("blocked", op, machine, mutating=mutating,
                                reason_code=exc.code, reason=str(exc),
                                request_hash=request_hash, dispatched=True)
        dispatch = time.perf_counter() - started
        if not result.ok:
            if result.status_code >= 500:
                self._mark_unavailable()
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
        """Poll a machine until it is running (bounded, read-only, live modes only)."""
        try:
            machine = _machine_id(machine_id)
        except InstaboxValidationError as exc:
            return {"ok": False, "reason_code": exc.code, "reason": str(exc), "state": ""}
        if self.mode not in (ActuationMode.BACKGROUND, ActuationMode.DRIVE):
            return {"ok": False, "reason_code": "mode_forbids_dispatch",
                    "reason": f"mode {self.mode.value} never dispatches", "state": ""}
        if self.client is None:
            return {"ok": False, "reason_code": "no_transport",
                    "reason": "no InstaBox transport configured", "state": ""}
        if self._cooling_down():
            return {"ok": False, "reason_code": "cooldown",
                    "reason": "service unavailable; cooling down", "state": ""}
        try:
            wait_timeout = _bounded_wait(timeout_s, "timeout_s", MAX_WAIT_S)
            interval = _bounded_wait(interval_s, "interval_s", MAX_WAIT_S)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "reason_code": "validation", "reason": str(exc), "state": ""}
        deadline = clock() + wait_timeout
        last_state = ""

        def timed_out() -> dict[str, Any]:
            return {"ok": False, "reason_code": "timeout",
                    "reason": f"machine not running after {wait_timeout}s (state {last_state or 'unknown'})",
                    "state": last_state}

        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                return timed_out()
            try:
                response = self.client.get_machine(machine, timeout_s=min(remaining, MAX_TIMEOUT_S))
            except InstaboxTimeout:
                self._mark_unavailable()
                return timed_out()
            except (InstaboxAuthError, InstaboxUnreachable) as exc:
                self._mark_unavailable()
                return {"ok": False, "reason_code": exc.code, "reason": str(exc),
                        "state": last_state}
            except InstaboxError as exc:
                return {"ok": False, "reason_code": exc.code, "reason": str(exc),
                        "state": last_state}
            if not response.ok:
                if response.status_code >= 500:
                    self._mark_unavailable()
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
                return timed_out()
            sleep(min(interval, max(0.0, deadline - clock())))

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
                dispatch: float = 0.0, dispatched: bool = False) -> InstaboxPlugOutcome:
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
            receipt_hash=receipt_hash, result=result,
            dispatched=bool(dispatched or result is not None))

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

