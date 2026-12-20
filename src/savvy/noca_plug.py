"""NOCA plugs: gate-first controller dispatch, dry-run by default.

``noca/computer``, ``noca/browser`` and ``noca/terminal`` wrap one
:class:`~savvy.noca_controllers.NocaController` each. The ladder for every
call is the same as the rest of Savvy:

1. the gate classifies the action (a terminal command body is gated as a
   script, so destructive shell text is blocked outright);
2. the catalog allowlist resolves the route -- an unlisted route or a
   traversal path is refused before anything is dispatched;
3. a mutating route (or a gate CONFIRM) needs explicit approval;
4. computer screen actions need a ``state_id``;
5. only a live mode dispatches; the default DRY_RUN plans and receipts but
   sends zero requests;
6. transport failures become an honest ``unavailable`` outcome (one attempt,
   then a cooldown so there is no retry storm);
7. every path appends a hash-only receipt: route metadata, hashes and fixed
   reason codes -- never a token, body, screenshot or free-form secret.

``close()`` releases the transport and drops it, so a closed plug fails
closed instead of reconnecting by accident.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .gate import Action, ActuationMode, GateDecision, classify
from .noca_controllers import (
    NocaControlError,
    NocaController,
    NocaResult,
    Route,
    RouteCatalog,
    SERVICES,
    health_paths,
    validate_method,
    validate_path,
)
from .noca_transport import (
    DEFAULT_TIMEOUT_S,
    NocaAuthError,
    NocaTimeout,
    NocaTransport,
    NocaTransportError,
    NocaUnreachable,
    UrllibNocaTransport,
)
from .receipts import ReceiptLog, timing_payload

UNAVAILABLE_COOLDOWN_S = 30.0
#: Outcome statuses a caller can branch on.
STATUSES = ("dry_run", "executed", "needs_approval", "blocked", "unavailable")


@dataclass
class NocaPlugOutcome:
    """One plug step: status, route metadata, reason and receipt hash."""

    status: str
    service: str
    method: str
    path: str
    route: str = ""
    mutating: bool = False
    reason: str = ""
    reason_code: str = ""
    receipt_hash: str = ""
    result: NocaResult | None = None

    @property
    def dispatched(self) -> bool:
        """True only when a request actually reached the transport."""
        return self.result is not None


def _gate_action(method: str, path: str,
                 body: Mapping[str, Any] | None) -> Action:
    """Map a controller call to the gate's vocabulary.

    A body that carries a command/script/input string is gated as a script,
    so the destructive-shell and credential rules apply to it; anything else
    is gated as an API call on the route.
    """
    if isinstance(body, Mapping):
        for key in ("command", "cmd", "script", "text"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return Action(kind="script", text=value)
            if isinstance(value, (list, tuple)) and value:
                return Action(kind="script", text=" ".join(str(part) for part in value))
    return Action(kind="api", text=f"{method} {path}")


def _request_hash(method: str, path: str, body: Mapping[str, Any] | None,
                  params: Mapping[str, str] | None,
                  state_id: str | None) -> str:
    """Hash of the request shape; the receipt keeps only this digest."""
    payload = {
        "method": method,
        "path": path,
        "body": dict(body) if body else None,
        "params": dict(params) if params else None,
        "state_id": state_id,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _as_catalog(catalog) -> RouteCatalog | None:
    if catalog is None:
        return None
    if isinstance(catalog, RouteCatalog):
        return catalog
    if isinstance(catalog, Mapping):
        return RouteCatalog.from_payload(catalog)
    return RouteCatalog(catalog)


def _safe_path(path: str) -> str:
    """A receipt may only carry a path that passed validation."""
    try:
        return validate_path(path)
    except NocaControlError:
        return ""


def _safe_method(method: str) -> str:
    """A receipt may only carry a documented Lite method."""
    try:
        return validate_method(method)
    except NocaControlError:
        return ""


class NocaPlug:
    """One NOCA service as a Savvy plug, gated and receipted per step."""

    def __init__(self, service: str, *,
                 transport: NocaTransport | None = None,
                 catalog=None,
                 receipts: ReceiptLog | None = None,
                 mode: ActuationMode | str = ActuationMode.DRY_RUN,
                 artifacts=None,
                 base_url: str = "",
                 token: str = "",
                 ca_path: str | None = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S,
                 unavailable_cooldown_s: float = UNAVAILABLE_COOLDOWN_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if service not in SERVICES:
            raise ValueError(f"service must be one of {SERVICES}, got {service!r}")
        if transport is None and base_url:
            transport = UrllibNocaTransport(
                base_url, token=token, ca_path=ca_path, timeout_s=timeout_s)
        if not isinstance(unavailable_cooldown_s, (int, float)) or unavailable_cooldown_s < 0:
            raise ValueError("unavailable_cooldown_s must be >= 0")
        self.service = service
        self.transport = transport
        self.catalog = _as_catalog(catalog)
        self.receipts = receipts
        self.mode = ActuationMode(mode)
        self.artifacts = artifacts
        self.unavailable_cooldown_s = float(unavailable_cooldown_s)
        self._clock = clock
        self._unavailable_until = 0.0

    def __repr__(self) -> str:
        auth = "set" if getattr(self.transport, "_token", "") else "unset"
        routes = len(self.catalog.for_service(self.service)) if self.catalog else 0
        return (f"NocaPlug(service={self.service!r}, mode={self.mode.value!r}, "
                f"routes={routes}, transport={'yes' if self.transport else 'no'}, "
                f"auth={auth})")

    __str__ = __repr__

    # -- availability ------------------------------------------------------
    def _cooling_down(self) -> bool:
        return self._clock() < self._unavailable_until

    def _mark_unavailable(self) -> None:
        self._unavailable_until = self._clock() + self.unavailable_cooldown_s

    def probe(self) -> dict[str, Any]:
        """One attempt per health route; marks a cooldown when absent."""
        if self.transport is None:
            return {"service": self.service, "ok": False,
                    "reason": "no_transport", "checks": []}
        if self._cooling_down():
            return {"service": self.service, "ok": False,
                    "reason": "cooldown", "checks": []}
        checks: list[dict[str, Any]] = []
        for path in health_paths(self.service):
            try:
                response = self.transport.request("GET", path)
            except Exception as exc:  # a probe reports, never raises
                code = getattr(exc, "code", type(exc).__name__)
                checks.append({"path": path, "ok": False, "error": code})
                if code in ("auth_denied", "timeout", "unreachable"):
                    self._mark_unavailable()
                    break
                continue
            checks.append({"path": path, "ok": response.ok,
                           "status": response.status_code})
        ok = bool(checks) and all(check["ok"] for check in checks)
        if not ok:
            self._mark_unavailable()
        return {"service": self.service, "ok": ok, "checks": checks}

    # -- one gated step ----------------------------------------------------
    def act(self, method: str, path: str, *,
            json_body: Mapping[str, Any] | None = None,
            params: Mapping[str, str] | None = None,
            state_id: str | None = None,
            approved: bool = False,
            gate_text: str | None = None) -> NocaPlugOutcome:
        """Gate, allowlist, approve, then (live only) dispatch exactly once."""
        try:
            verb = validate_method(method)
        except NocaControlError as exc:
            return self._finish("blocked", str(method or ""), str(path or ""),
                                reason_code=exc.code, reason=str(exc))
        body = dict(json_body) if isinstance(json_body, Mapping) else None
        if json_body is not None and body is None:
            return self._finish("blocked", verb, path, reason_code="invalid_body",
                                reason="json_body must be a mapping")
        action = _gate_action(verb, path, body)
        if gate_text is not None:
            action = Action(kind=action.kind, text=str(gate_text))
        action = Action(kind=action.kind, text=action.text, target=self.service)
        _, decision, gate_reason = classify(action)
        if decision is GateDecision.BLOCK:
            return self._finish("blocked", verb, path, reason_code="gate_block",
                                reason=gate_reason)
        try:
            path = validate_path(path)
        except NocaControlError as exc:
            return self._finish("blocked", verb, str(path), reason_code=exc.code,
                                reason=str(exc))
        if self.catalog is None:
            return self._finish("blocked", verb, path, reason_code="no_catalog",
                                reason="no route catalog configured")
        try:
            route = self.catalog.resolve(self.service, verb, path)
        except NocaControlError as exc:
            return self._finish("blocked", verb, path, reason_code=exc.code,
                                reason=str(exc))
        if not route.available:
            return self._finish("blocked", verb, path, route=route.name,
                                mutating=route.mutating,
                                reason_code="route_unavailable",
                                reason=f"route {route.name!r} is unavailable")
        if (route.mutating or decision is GateDecision.CONFIRM) and not approved:
            return self._finish(
                "needs_approval", verb, path, route=route.name,
                mutating=route.mutating, reason_code="approval_required",
                reason="mutating route: pass approved=True after human approval")
        if params is not None and not isinstance(params, Mapping):
            return self._finish("blocked", verb, path, route=route.name,
                                mutating=route.mutating,
                                reason_code="invalid_params",
                                reason="params must be a mapping of strings")
        if state_id is not None:
            if not isinstance(state_id, str) or not state_id.strip():
                return self._finish("blocked", verb, path, route=route.name,
                                    mutating=route.mutating,
                                    reason_code="invalid_state_id",
                                    reason="state_id must be a non-empty string")
            recorded = (body or {}).get("state_id")
            if isinstance(recorded, str) and recorded != state_id:
                return self._finish("blocked", verb, path, route=route.name,
                                    mutating=route.mutating,
                                    reason_code="conflicting_state_id",
                                    reason="state_id argument conflicts with the body")
        effective_state = state_id
        if effective_state is None and body is not None:
            recorded = body.get("state_id")
            effective_state = recorded if isinstance(recorded, str) else None
        if route_needs_state(self.service, route) and not effective_state:
            return self._finish("blocked", verb, path, route=route.name,
                                mutating=route.mutating,
                                reason_code="state_id_required",
                                reason="screen action: fetch a state_id first")
        request_hash = _request_hash(verb, path, body, params, state_id)
        if self.mode is ActuationMode.DRY_RUN:
            return self._finish("dry_run", verb, path, route=route.name,
                                mutating=route.mutating, reason_code="dry_run",
                                reason="dry-run: nothing dispatched",
                                request_hash=request_hash)
        if self.mode not in (ActuationMode.BACKGROUND, ActuationMode.DRIVE):
            return self._finish("blocked", verb, path, route=route.name,
                                mutating=route.mutating,
                                reason_code="mode_forbids_dispatch",
                                reason=f"mode {self.mode.value} never dispatches",
                                request_hash=request_hash)
        if self.transport is None:
            return self._finish("unavailable", verb, path, route=route.name,
                                mutating=route.mutating, reason_code="no_transport",
                                reason="no NOCA transport configured",
                                request_hash=request_hash)
        if self._cooling_down():
            return self._finish("unavailable", verb, path, route=route.name,
                                mutating=route.mutating, reason_code="cooldown",
                                reason="service unavailable; cooling down",
                                request_hash=request_hash)
        controller = NocaController(self.service, self.transport, self.catalog,
                                    artifacts=self.artifacts)
        started = time.perf_counter()
        try:
            result = controller.send(
                verb, path, json_body=body, params=params,
                state_id=state_id, approved=True)
        except NocaAuthError:
            self._mark_unavailable()
            return self._finish("unavailable", verb, path, route=route.name,
                                mutating=route.mutating, reason_code="auth_denied",
                                reason="service rejected the token",
                                request_hash=request_hash)
        except (NocaTimeout, NocaUnreachable) as exc:
            self._mark_unavailable()
            return self._finish("unavailable", verb, path, route=route.name,
                                mutating=route.mutating, reason_code=exc.code,
                                reason="service unavailable",
                                request_hash=request_hash)
        except NocaTransportError as exc:
            return self._finish("blocked", verb, path, route=route.name,
                                mutating=route.mutating, reason_code=exc.code,
                                reason="transport error",
                                request_hash=request_hash)
        except NocaControlError as exc:
            return self._finish("blocked", verb, path, route=route.name,
                                mutating=route.mutating, reason_code=exc.code,
                                reason=str(exc), request_hash=request_hash)
        dispatch = time.perf_counter() - started
        return self._finish("executed", verb, path, route=route.name,
                            mutating=route.mutating, reason_code="dispatched",
                            reason="dispatched", result=result,
                            request_hash=request_hash, dispatch=dispatch)

    # -- receipts ----------------------------------------------------------
    def _finish(self, status: str, method: str, path: str, *,
                route: str = "", mutating: bool = False,
                reason: str = "", reason_code: str = "",
                request_hash: str = "", result: NocaResult | None = None,
                dispatch: float = 0.0) -> NocaPlugOutcome:
        receipt_hash = ""
        if self.receipts is not None:
            payload = {
                **timing_payload(dispatch=dispatch),
                "service": self.service,
                "method": _safe_method(method),
                "path": _safe_path(path),
                "route": route,
                "mutating": bool(mutating),
                "mode": self.mode.value,
                "status": status,
                "reason_code": reason_code,
                "request_sha256": request_hash,
                "response_sha256": result.body_sha256 if result else "",
                "artifact_sha256": (
                    result.screen_artifact.digest
                    if result is not None and result.screen_artifact else ""),
            }
            receipt_hash = self.receipts.append("noca", payload)["hash"]
        return NocaPlugOutcome(
            status=status, service=self.service, method=method, path=path,
            route=route, mutating=bool(mutating), reason=reason,
            reason_code=reason_code, receipt_hash=receipt_hash, result=result)

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        """Release the transport (if it owns anything) and fail closed after."""
        transport, self.transport = self.transport, None
        close = getattr(transport, "close", None)
        if callable(close):
            close()
        self._unavailable_until = 0.0

    def __enter__(self) -> "NocaPlug":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def route_needs_state(service: str, route: Route) -> bool:
    """Whether a route is a screen action needing a state_id."""
    flag = route.raw.get("requires_state_id")
    if isinstance(flag, bool):
        return flag
    return service == "computer" and route.mutating
