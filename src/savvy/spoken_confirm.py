"""Spoken confirmation for voice commands that write, spend or destroy.

The command grammar parses an utterance into an intent and slots; this module
puts it through the same ladder as every other action: gate first, dry-run by
default, receipt on every path.

- Read-only commands (open, scroll, approve, ...) run directly through the
  injected :class:`Actuator` (dry-run unless a live mode and executor were
  configured).
- Write, spend and destructive commands are held as a pending confirmation
  with a short spoken code. Nothing is dispatched until the speaker says an
  explicit confirm bound to that pending action: either ``confirm <code>`` or
  ``confirm <action> [target]`` (for example ``confirm delete report.pdf``).
  Bare "yes" or "confirm" alone is not consent.
- ``cancel`` (or a negated phrase) aborts the pending confirmation. A pending
  confirmation expires after ``ttl_s`` on the injected clock; an expired
  confirmation never executes.
- Every request, confirmation, cancellation, timeout and execution appends a
  receipt. Confirm receipts bind the canonical action hash to the resulting
  actuation receipt hash; raw utterance text, targets and codes never enter a
  receipt, only SHA-256 digests and fixed fields.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Callable

from .actuator import ActOutcome, Actuator, DeviceExecutor
from .approval import action_hash
from .gate import Action, ActuationMode, GateDecision, Risk, classify
from .receipts import ReceiptLog
from .voice_grammar import VoiceCommand, command_to_action, parse_voice_command

#: Risks that always require explicit spoken confirmation by default.
DEFAULT_CONFIRM_RISKS = frozenset({Risk.WRITE, Risk.SPEND, Risk.DESTRUCTIVE})
DEFAULT_CONFIRM_TTL_S = 15.0


@dataclass(frozen=True)
class PendingConfirmation:
    """One action waiting for an explicit spoken confirm."""

    command_id: str
    command: VoiceCommand
    action: Action
    action_hash: str
    code: str
    risk: Risk
    gate_reason: str
    created_at: float
    expires_at: float


@dataclass
class TurnResult:
    """Outcome of one spoken utterance."""

    status: str  # clarify | needs_confirm | cancelled | expired | rejected |
    #              blocked | dry_run | executed
    reply: str
    command: VoiceCommand | None = None
    outcome: ActOutcome | None = None
    risk: str = ""
    confirm_code: str = ""
    action_hash: str = ""
    receipt_hash: str = ""
    confirmed: bool = False


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _confirm_code(action_digest: str, command_id: str) -> str:
    """Deterministic four-digit spoken code bound to action and command id."""
    digest = hashlib.sha256(f"{action_digest}:{command_id}".encode("utf-8")).hexdigest()
    return f"{int(digest[:8], 16) % 10000:04d}"


def _norm_text(value: object) -> str:
    return " ".join(str(value).casefold().split())


class VoiceCommandSession:
    """Parse utterances, confirm risky ones, gate-first and receipt everything."""

    def __init__(
        self,
        receipts: ReceiptLog,
        mode: ActuationMode | str = ActuationMode.DRY_RUN,
        executor: DeviceExecutor | None = None,
        ttl_s: float = DEFAULT_CONFIRM_TTL_S,
        clock: Callable[[], float] | None = None,
        confirm_risks: frozenset[Risk] | None = None,
        actuator: Actuator | None = None,
    ) -> None:
        if ttl_s <= 0:
            raise ValueError("confirmation ttl must be positive")
        self.receipts = receipts
        self.actuator = actuator if actuator is not None else Actuator(
            receipts, mode=mode, executor=executor
        )
        self.mode = self.actuator.mode
        self.ttl_s = float(ttl_s)
        self._clock = clock if clock is not None else time.monotonic
        self.confirm_risks = (
            DEFAULT_CONFIRM_RISKS if confirm_risks is None else frozenset(confirm_risks)
        )
        self._pending: PendingConfirmation | None = None
        self._seq = 0
        self.history: list[TurnResult] = []

    # -- state -------------------------------------------------------------

    @property
    def pending(self) -> PendingConfirmation | None:
        return self._pending

    def _now(self) -> float:
        return float(self._clock())

    def expire(self) -> TurnResult | None:
        """Expire a timed-out pending confirmation, if any; returns its result."""
        if self._pending is None:
            return None
        if self._now() <= self._pending.expires_at:
            return None
        result = self._expire_pending()
        self._record(result)
        return result

    # -- public entry point ------------------------------------------------

    def handle(self, utterance: str) -> TurnResult:
        """Handle one spoken utterance and return its turn result."""
        command = parse_voice_command(utterance)
        if self._pending is not None and self._now() > self._pending.expires_at:
            expired = self._expire_pending()
            self._record(expired)
            if command.intent == "confirm":
                return expired
        if command.needs_clarification:
            return self._record(self._clarify(command, utterance))
        if command.intent == "cancel":
            return self._record(self._cancel(command, utterance))
        if command.intent == "confirm":
            return self._record(self._confirm(command, utterance))
        return self._record(self._execute_command(command, utterance))

    # -- handlers ----------------------------------------------------------

    def _clarify(self, command: VoiceCommand, utterance: str) -> TurnResult:
        record = self.receipts.append("spoken_command", {
            "intent": command.intent,
            "decision": "clarify",
            "confidence": round(command.confidence, 3),
            "utterance_sha256": _sha256(utterance),
            "slots_keys": sorted(command.slots),
        })
        return TurnResult(
            status="clarify",
            reply=command.clarification or "Say a command.",
            command=command,
            receipt_hash=record["hash"],
        )

    def _cancel(self, command: VoiceCommand, utterance: str) -> TurnResult:
        if self._pending is not None:
            pending = self._pending
            self._pending = None
            record = self.receipts.append("spoken_confirm", {
                "confirmed": False,
                "reason": "cancelled",
                "command_id": pending.command_id,
                "action_hash": pending.action_hash,
                "risk": pending.risk.value,
                "utterance_sha256": _sha256(utterance),
            })
            return TurnResult(
                status="cancelled",
                reply="Cancelled.",
                command=command,
                risk=pending.risk.value,
                action_hash=pending.action_hash,
                receipt_hash=record["hash"],
            )
        record = self.receipts.append("spoken_command", {
            "intent": "cancel",
            "decision": "cancelled",
            "utterance_sha256": _sha256(utterance),
        })
        return TurnResult(
            status="cancelled",
            reply="Nothing to cancel." if command.slots.get("negated") else "Cancelled.",
            command=command,
            receipt_hash=record["hash"],
        )

    def _supersede_pending(self, utterance: str) -> None:
        if self._pending is None:
            return
        pending = self._pending
        self._pending = None
        self.receipts.append("spoken_confirm", {
            "confirmed": False,
            "reason": "superseded",
            "command_id": pending.command_id,
            "action_hash": pending.action_hash,
            "risk": pending.risk.value,
            "utterance_sha256": _sha256(utterance),
        })

    def _execute_command(self, command: VoiceCommand, utterance: str) -> TurnResult:
        self._supersede_pending(utterance)
        action = command_to_action(command)
        risk, decision, gate_reason = classify(action)
        action_digest = action_hash(action)
        slots_keys = sorted(command.slots)
        if decision is GateDecision.BLOCK:
            record = self.receipts.append("spoken_command", {
                "intent": command.intent,
                "decision": "blocked",
                "risk": risk.value,
                "action_hash": action_digest,
                "gate_reason": gate_reason,
                "utterance_sha256": _sha256(utterance),
                "slots_keys": slots_keys,
            })
            return TurnResult(
                status="blocked",
                reply=f"Blocked: {gate_reason}",
                command=command,
                risk=risk.value,
                action_hash=action_digest,
                receipt_hash=record["hash"],
            )
        needs_confirm = decision is GateDecision.CONFIRM or risk in self.confirm_risks
        if needs_confirm:
            self._seq += 1
            command_id = f"vc-{self._seq}"
            code = _confirm_code(action_digest, command_id)
            now = self._now()
            pending = PendingConfirmation(
                command_id=command_id,
                command=command,
                action=action,
                action_hash=action_digest,
                code=code,
                risk=risk,
                gate_reason=gate_reason,
                created_at=now,
                expires_at=now + self.ttl_s,
            )
            self._pending = pending
            record = self.receipts.append("spoken_command", {
                "intent": command.intent,
                "decision": "needs_confirm",
                "risk": risk.value,
                "command_id": command_id,
                "action_hash": action_digest,
                "confirm_code_sha256": _sha256(code),
                "expires_in_ms": int(round(self.ttl_s * 1000)),
                "confidence": round(command.confidence, 3),
                "utterance_sha256": _sha256(utterance),
                "slots_keys": slots_keys,
            })
            return TurnResult(
                status="needs_confirm",
                reply=f"Say confirm {code} to {command.intent}, or cancel.",
                command=command,
                risk=risk.value,
                confirm_code=code,
                action_hash=action_digest,
                receipt_hash=record["hash"],
            )
        outcome = self.actuator.act(action, None, None)
        record = self.receipts.append("spoken_command", {
            "intent": command.intent,
            "decision": "allowed",
            "risk": risk.value,
            "action_hash": action_digest,
            "outcome_status": outcome.status,
            "actuation_receipt_hash": outcome.receipt_hash,
            "mode": self.mode.value,
            "confidence": round(command.confidence, 3),
            "utterance_sha256": _sha256(utterance),
            "slots_keys": slots_keys,
        })
        return TurnResult(
            status=outcome.status,
            reply=self._reply_for_outcome(command.intent, outcome, confirmed=False),
            command=command,
            outcome=outcome,
            risk=risk.value,
            action_hash=action_digest,
            receipt_hash=record["hash"],
            confirmed=False,
        )

    def _confirm_binding(self, pending: PendingConfirmation,
                         command: VoiceCommand) -> tuple[bool, str]:
        slots = command.slots
        code = slots.get("code")
        if code is not None:
            return (True, "code") if str(code) == pending.code else (False, "code mismatch")
        action = slots.get("action")
        if action == pending.command.intent:
            target = slots.get("target")
            pending_target = pending.command.slots.get("target")
            if target is not None and pending_target:
                if _norm_text(target) != _norm_text(pending_target):
                    return False, "target mismatch"
            return True, "action"
        return False, "no binding"

    def _confirm(self, command: VoiceCommand, utterance: str) -> TurnResult:
        if self._pending is None:
            record = self.receipts.append("spoken_command", {
                "intent": "confirm",
                "decision": "no_pending",
                "utterance_sha256": _sha256(utterance),
            })
            return TurnResult(
                status="rejected",
                reply="Nothing is waiting for confirmation.",
                command=command,
                receipt_hash=record["hash"],
            )
        pending = self._pending
        matched, reason = self._confirm_binding(pending, command)
        if not matched:
            record = self.receipts.append("spoken_confirm", {
                "confirmed": False,
                "reason": reason.replace(" ", "_"),
                "command_id": pending.command_id,
                "action_hash": pending.action_hash,
                "risk": pending.risk.value,
                "utterance_sha256": _sha256(utterance),
            })
            return TurnResult(
                status="rejected",
                reply=f"Confirmation did not match. Say confirm {pending.code} or cancel.",
                command=command,
                risk=pending.risk.value,
                confirm_code=pending.code,
                action_hash=pending.action_hash,
                receipt_hash=record["hash"],
            )
        self._pending = None
        outcome = self.actuator.act(pending.action, None, None, approved=True)
        record = self.receipts.append("spoken_confirm", {
            "confirmed": True,
            "reason": reason,
            "command_id": pending.command_id,
            "action_hash": pending.action_hash,
            "risk": pending.risk.value,
            "mode": self.mode.value,
            "outcome_status": outcome.status,
            "actuation_receipt_hash": outcome.receipt_hash,
            "confirm_code_sha256": _sha256(pending.code),
            "utterance_sha256": _sha256(utterance),
        })
        return TurnResult(
            status=outcome.status,
            reply=self._reply_for_outcome(pending.command.intent, outcome, confirmed=True),
            command=command,
            outcome=outcome,
            risk=pending.risk.value,
            confirm_code=pending.code,
            action_hash=pending.action_hash,
            receipt_hash=record["hash"],
            confirmed=True,
        )

    def _expire_pending(self) -> TurnResult:
        pending = self._pending
        assert pending is not None
        self._pending = None
        record = self.receipts.append("spoken_confirm", {
            "confirmed": False,
            "reason": "timeout",
            "command_id": pending.command_id,
            "action_hash": pending.action_hash,
            "risk": pending.risk.value,
            "expires_in_ms": int(round(self.ttl_s * 1000)),
        })
        return TurnResult(
            status="expired",
            reply="Confirmation expired.",
            command=pending.command,
            risk=pending.risk.value,
            action_hash=pending.action_hash,
            receipt_hash=record["hash"],
        )

    @staticmethod
    def _reply_for_outcome(intent: str, outcome: ActOutcome, *, confirmed: bool) -> str:
        prefix = "Confirmed: " if confirmed else ""
        if outcome.status == "dry_run":
            return f"{prefix}dry run planned {intent}."
        if outcome.status == "executed":
            return f"{prefix}{intent} executed."
        return f"{prefix}{outcome.status}: {outcome.reason}"

    def _record(self, result: TurnResult) -> TurnResult:
        self.history.append(result)
        return result
