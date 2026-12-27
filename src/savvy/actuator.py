"""Actuation coordinator: the ladder for ONE step, composed in order.

The gate decides *whether* an action may happen, the mode decides *where*,
the identity gate proves a live target is still the planned window/element,
the verifier re-checks the target geometry, the device layer renders the
command, an injected executor runs it, and a live write is read back before it
may be reported ``executed``. This module wires those rungs together and
never re-implements them:

1. ``classify`` -- a hard rule or credential types BLOCK outright; a
   destructive/send/spend surface needs human approval (``approved=True``).
2. ``mode_allows`` -- a mode that forbids the verb blocks the step.
3. identity -- for a live pointer/write step, a required ``planned_context``
   is verified against fresh evidence through an injected ``IdentityGate``;
   anything unproven is ``identity_failed`` before dispatch.
4. verifier -- for a pointer action (click/press/tap) with a point, the
   point must be accepted for the grounded element, else verify_failed.
5. command -- phone-ish kinds (tap, type, key back/home) render through
   ``devices.PhoneAction.to_adb`` with normalized coordinates; everything
   else renders as a plain script line ``<kind> <text> [target]`` (the
   non-element target is appended when present, e.g. ``click 10,20``) so a
   CLI/DOM backend can parse it.
6. read-back -- a live write requires an injected ``WriteReadBack`` and a
   before snapshot (missing blocks ``readback_unavailable``); after dispatch
   the resulting state is polled and verified. Failure is ``readback_failed``;
   ``executed`` is returned only when read-back succeeded.
7. dispatch -- DRY_RUN plans, GUIDE only speaks; only BACKGROUND/DRIVE
   dispatch, and only through an executor (fail closed without one). Dry-run
   and guide make no identity/read-back probe calls.

Every return path appends a hash-chained receipt holding timing phases and
the outcome status -- never media, raw action text or credentials. An
executor exception becomes a blocked, receipted outcome instead of a crash.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Protocol

from .devices import PhoneAction
from .gate import Action, ActuationMode, GateDecision, Risk, classify, mode_allows
from .identity_gate import (
    ContextProvider, IdentityGate, IdentityVerdict, TargetContext,
)
from .judge import empty_signals, receipt_fields
from .locate import Element
from .privacy import known_secret_values, redact_for_model
from .readback import (
    Clock, ReadBackResult, ReadBackSpec, SystemClock, WriteReadBack,
)
from .receipts import ReceiptLog, timing_payload
from .click_verify import CompositeVerifier, GeometryVerifier, Verdict
from .vault import (
    SecretScope,
    SecretVault,
    SecretVaultError,
    has_placeholder,
    mask_placeholders,
    resolve_text,
)

# Kinds rendered through the phone device layer instead of a script line.
_TAP_KINDS = frozenset({"click", "tap"})
# Pointer kinds whose point must be verified before anything is dispatched.
_VERIFY_KINDS = frozenset({"click", "right_click", "press", "tap"})
# Guidance is never a device command: the embedding product speaks/draws it.
_GUIDANCE_KINDS = frozenset({"point", "say", "done", "wait", "observe", "read", "call_user"})
# Kinds that mutate state and therefore need identity + read-back when live.
_WRITE_KINDS = frozenset(
    {"click", "right_click", "type", "key", "script", "api", "press", "tap", "scroll"})
# Modes that may dispatch: DRY_RUN plans, GUIDE only speaks.
_LIVE_MODES = frozenset({ActuationMode.BACKGROUND, ActuationMode.DRIVE})
_KEY_NAMES = frozenset({"back", "home"})


class ActuationDenied(ValueError):
    """Live actuation was requested without an executor (fail closed)."""


@dataclass
class ActOutcome:
    """One step's result: status, action, verification and dispatch evidence."""

    status: str  # executed | dry_run | needs_approval | blocked | verify_failed | identity_failed | readback_failed
    action: Action
    verdict: Verdict | None = None
    command: str = ""
    receipt_hash: str = ""
    reason: str = ""
    identity: IdentityVerdict | None = None
    readback: ReadBackResult | None = None
    judge: dict | None = None


class DeviceExecutor(Protocol):
    """Pluggable command runner (ADB, UIA, DOM, CLI, ...)."""

    def run(self, command: str) -> str: ...


def _normalized(point: tuple[float, float], width: int, height: int) -> tuple[int, int]:
    """Pixel point -> PhoneAction's 0..1000 normalized coordinates."""
    x, y = float(point[0]), float(point[1])
    w, h = max(1, int(width)), max(1, int(height))
    rx = max(0, min(999, round(x * 1000 / w)))
    ry = max(0, min(999, round(y * 1000 / h)))
    return int(rx), int(ry)


def _script_line(action: Action) -> str:
    """Non-phone command line: kind, text and a non-element target."""
    parts = [action.kind]
    if action.text:
        parts.append(action.text)
    if action.target and action.target != "element":
        parts.append(action.target)
    return " ".join(parts)


class Actuator:
    """Composes gate -> mode -> identity -> verify -> read-back -> dispatch.

    ``history`` keeps every returned outcome (and the blocked attempt that
    raised for a missing executor) in order, for audit and replay.
    """

    def __init__(self, receipts: ReceiptLog,
                 mode: ActuationMode = ActuationMode.DRY_RUN,
                 executor: DeviceExecutor | None = None,
                 verifier: CompositeVerifier | None = None,
                 vault: SecretVault | None = None,
                 default_scope: SecretScope | dict[str, str] | None = None,
                 identity_gate: IdentityGate | None = None,
                 context_provider: ContextProvider | None = None,
                 readback: WriteReadBack | None = None,
                 clock: Clock | None = None,
                 sleeper=time.sleep) -> None:
        self.receipts = receipts
        self.mode = ActuationMode(mode)
        self.executor = executor
        # Fail closed by default: geometry rejects anything not grounded.
        self.verifier = verifier if verifier is not None else CompositeVerifier(GeometryVerifier())
        self.vault = vault
        self.default_scope = SecretScope.coerce(default_scope)
        self.context_provider = context_provider
        if identity_gate is None and context_provider is not None:
            identity_gate = IdentityGate(context_provider)
        self.identity_gate = identity_gate
        self.readback = readback
        self.clock = clock if clock is not None else SystemClock()
        self.sleeper = sleeper
        self.history: list[ActOutcome] = []

    def act(self, action: Action, element: Element | None,
            point: tuple[float, float] | None, width: int = 1080,
            height: int = 2400, approved: bool = False,
            scope: SecretScope | dict[str, str] | None = None,
            planned_context: TargetContext | None = None,
            readback_spec: ReadBackSpec | None = None,
            judge: dict | None = None) -> ActOutcome:
        signals = receipt_fields(judge)
        risk, decision, gate_reason = classify(action)
        if decision is GateDecision.BLOCK:
            return self._finish("blocked", action, reason=gate_reason, judge=signals)
        if decision is GateDecision.CONFIRM and not approved:
            return self._finish("needs_approval", action,
                                reason=f"{gate_reason}; pass approved=True", judge=signals)
        if not mode_allows(self.mode, action):
            return self._finish("blocked", action,
                                reason=f"mode {self.mode.value} forbids {action.kind}",
                                judge=signals)

        is_live = (self.mode in _LIVE_MODES
                   and action.kind not in _GUIDANCE_KINDS)
        is_write = (action.kind in _WRITE_KINDS
                    or risk in (Risk.WRITE, Risk.SPEND, Risk.DESTRUCTIVE))

        identity: IdentityVerdict | None = None
        if is_live and is_write:
            identity = self._verify_identity(planned_context)
            if not identity.ok:
                return self._finish(
                    "identity_failed", action, identity=identity,
                    reason=f"{identity.reason_code}: {identity.detail}",
                    receipt_reason=f"identity_failed:{identity.reason_code}")

        verdict: Verdict | None = None
        if point is not None and action.kind in _VERIFY_KINDS:
            verdict = self.verifier.verify(point, element)
            if not verdict.ok:
                return self._finish("verify_failed", action, verdict=verdict,
                                    identity=identity,
                                    reason=f"target not verified: {verdict.reason}",
                                    judge=signals)

        known = known_secret_values(self.vault)
        resolved_text = action.text
        resolved_action = action
        masked_action = action
        if has_placeholder(action.text) or has_placeholder(action.target):
            if has_placeholder(action.target):
                return self._finish(
                    "blocked", action, verdict=verdict,
                    reason="secret denied: placeholder in target is not allowed",
                    receipt_reason="secret denied", scrub_values=known,
                )
            current_scope = self.default_scope if scope is None else scope
            try:
                resolved_text = resolve_text(
                    action.text, self.vault,
                    scope=current_scope, action=action.kind,
                )
            except SecretVaultError as exc:
                return self._finish(
                    "blocked", action, verdict=verdict,
                    reason=f"secret denied: {exc}",
                    receipt_reason="secret denied", scrub_values=known,
                )
            resolved_action = Action(kind=action.kind, text=resolved_text,
                                     target=action.target)
            masked_action = Action(kind=action.kind,
                                   text=mask_placeholders(action.text),
                                   target=action.target)

        command = self._command(masked_action, point, width, height)
        resolved_command = (self._command(resolved_action, point, width, height)
                            if resolved_action is not action else command)
        scrub_values = known + ((resolved_text, resolved_command)
                                if resolved_action is not action else ())
        if self.mode not in _LIVE_MODES or action.kind in _GUIDANCE_KINDS:
            return self._finish("dry_run", action, verdict=verdict, command=command,
                                reason=f"{self.mode.value}: nothing dispatched",
                                scrub_values=scrub_values, judge=signals)
        before_snapshot = None
        if is_write:
            if self.readback is None:
                result = ReadBackResult(
                    ok=False, reason_code="readback_unavailable",
                    detail="no read-back probe configured", attempts=0,
                    before_sha256="", after_sha256="", evidence_sha256="")
                return self._finish(
                    "blocked", action, verdict=verdict, identity=identity,
                    readback=result, command=command,
                    reason="readback_unavailable: no read-back probe configured",
                    receipt_reason="readback_unavailable")
            before_snapshot, error = self.readback.capture_before(action, element)
            if before_snapshot is None:
                detail = error or "readback_unavailable: before snapshot missing"
                result = ReadBackResult(
                    ok=False, reason_code="readback_unavailable", detail=detail,
                    attempts=0, before_sha256="", after_sha256="",
                    evidence_sha256="")
                return self._finish(
                    "blocked", action, verdict=verdict, identity=identity,
                    readback=result, command=command, reason=detail,
                    receipt_reason="readback_unavailable")

        if self.executor is None:
            self._finish("blocked", action, verdict=verdict, identity=identity,
                         command=command,
                         reason="live actuation requires an executor",
                         judge=signals)
            raise ActuationDenied("live actuation requires an executor")

        started = time.perf_counter()
        try:
            self.executor.run(resolved_command)
        except Exception as exc:  # fail closed: a device error is not a crash
            dispatch = time.perf_counter() - started
            return self._finish("blocked", action, verdict=verdict,
                                identity=identity, command=command,
                                reason=f"executor error: {exc}",
                                receipt_reason="executor error",
                                dispatch=dispatch,
                                scrub_values=scrub_values, judge=signals)
        dispatch = time.perf_counter() - started

        readback_result: ReadBackResult | None = None
        if is_write:
            readback_result = self.readback.verify(
                action, element, before_snapshot, spec=readback_spec)
            if not readback_result.ok:
                return self._finish(
                    "readback_failed", action, verdict=verdict,
                    identity=identity, readback=readback_result,
                    command=command,
                    reason=(f"{readback_result.reason_code}: "
                            f"{readback_result.detail}"),
                    receipt_reason=(
                        f"readback_failed:{readback_result.reason_code}"),
                    dispatch=dispatch, scrub_values=scrub_values, judge=signals)
        return self._finish("executed", action, verdict=verdict,
                            identity=identity, readback=readback_result,
                            command=command, reason="dispatched",
                            dispatch=dispatch, scrub_values=scrub_values,
                            judge=signals)

    # -- internals ---------------------------------------------------------

    def _verify_identity(self, planned_context: TargetContext | None
                         ) -> IdentityVerdict:
        if planned_context is None:
            return IdentityVerdict(
                ok=False, reason_code="identity_unavailable",
                detail="planned target context required", confidence=0.0)
        if self.identity_gate is None:
            return IdentityVerdict(
                ok=False, reason_code="identity_unavailable",
                detail="no identity gate configured", confidence=0.0)
        return self.identity_gate.verify(planned_context)

    def _command(self, action: Action, point: tuple[float, float] | None,
                 width: int, height: int) -> str:
        if action.kind in _TAP_KINDS and point is not None:
            rx, ry = _normalized(point, width, height)
            return PhoneAction("tap", rx=rx, ry=ry).to_adb(width, height)
        if action.kind == "type" and action.text:
            return PhoneAction("type", text=action.text).to_adb(width, height)
        if action.kind == "key" and action.text in _KEY_NAMES:
            return PhoneAction(action.text).to_adb(width, height)
        return _script_line(action)

    def _finish(self, status: str, action: Action, *,
                verdict: Verdict | None = None,
                identity: IdentityVerdict | None = None,
                readback: ReadBackResult | None = None,
                command: str = "",
                reason: str = "", receipt_reason: str | None = None,
                dispatch: float = 0.0,
                scrub_values: tuple[str, ...] = (),
                judge: dict | None = None) -> ActOutcome:
        """Append the receipt, record history and build the outcome.

        The receipt carries hashes and fixed fields only: action text,
        targets and raw exception messages never enter it. Known secret values
        are scrubbed from both the outcome reason and the receipt reason.
        Judge flags are additive fields with a redacted, bounded excerpt.
        """
        known = known_secret_values(self.vault) + tuple(
            value for value in scrub_values if isinstance(value, str) and value
        )
        safe_reason = redact_for_model(reason, secrets=known)
        safe_receipt_reason = redact_for_model(
            reason if receipt_reason is None else receipt_reason, secrets=known
        )
        signals = receipt_fields(judge) if judge is not None else empty_signals()
        payload = {
            **timing_payload(observe=0.0, inference=0.0, dispatch=dispatch),
            "status": status,
            "kind": action.kind,
            "mode": self.mode.value,
            "command_sha256": (hashlib.sha256(command.encode("utf-8")).hexdigest()
                               if command else ""),
            "verdict_ok": bool(verdict.ok) if verdict is not None else None,
            "identity_ok": bool(identity.ok) if identity is not None else None,
            "identity_reason": identity.reason_code if identity is not None else "",
            "readback_ok": bool(readback.ok) if readback is not None else None,
            "readback_reason": readback.reason_code if readback is not None else "",
            "readback_attempts": int(readback.attempts) if readback is not None else 0,
            "readback_evidence_sha256": (readback.evidence_sha256
                                         if readback is not None else ""),
            "reason": safe_receipt_reason,
            **signals,
        }
        record = self.receipts.append("actuation", payload)
        outcome = ActOutcome(status=status, action=action, verdict=verdict,
                             command=command, receipt_hash=record["hash"],
                             reason=safe_reason, identity=identity,
                             readback=readback, judge=signals)
        self.history.append(outcome)
        return outcome
