"""Safe-mode confirmations for destructive actions.

Safe mode composes the existing primitives instead of forking them:

* :func:`savvy.gate.classify` decides read/write/spend/destructive and
  BLOCK/CONFIRM/ALLOW;
* :class:`savvy.approval.ApprovalAuthority` binds a single-use host token to
  the exact action hash (a changed target invalidates it);
* :class:`savvy.approval.ApprovalPrompt` enforces the grace window, denies
  injected input, defaults to deny and treats timeout as deny.

A destructive action in safe mode never runs on a bare ``approved=True``: it
needs a verified host-issued approval token, consumed once. Missing
authority, missing token, expired/reused/mismatched token, injected input and
timeouts all fail closed with a typed reason code.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .approval import Approval, ApprovalAuthority, ApprovalPrompt, action_hash
from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog


@dataclass(frozen=True)
class SafeDecision:
    """Outcome of one safe-mode check or prompt resolution."""

    decision: str  # allow | needs_approval | blocked | denied
    risk: str = ""
    reason: str = ""
    reason_code: str = ""
    action_hash: str = ""
    approval: Approval | None = None

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"


class SafeModeGate:
    """Stateless safe-mode check: destructive/CONFIRM needs a host token."""

    def __init__(self, authority: ApprovalAuthority | None = None) -> None:
        self.authority = authority

    def check(self, action: Action, *, approved: bool = False,
              approval: Approval | None = None,
              egress: "EgressGuard | None" = None) -> SafeDecision:
        risk, gate_decision, gate_reason = classify(action, egress=egress)
        digest = action_hash(action)
        if gate_decision is GateDecision.BLOCK:
            return SafeDecision("blocked", risk.value, gate_reason, "gate_block", digest)
        if gate_decision is GateDecision.CONFIRM:
            if not approved:
                return SafeDecision("needs_approval", risk.value, gate_reason,
                                    "approval_required", digest)
            if self.authority is None:
                return SafeDecision(
                    "needs_approval", risk.value,
                    "safe mode needs a host approval authority", "no_authority", digest)
            if approval is None:
                return SafeDecision(
                    "needs_approval", risk.value,
                    "approved=True is not enough in safe mode: pass a host token",
                    "approval_token_required", digest)
            if not self.authority.consume(action, approval):
                detail = self.authority.last_error or "rejected"
                return SafeDecision("blocked", risk.value,
                                    f"approval rejected: {detail}",
                                    "approval_rejected", digest)
            return SafeDecision("allow", risk.value, "approved by host token",
                                "approved", digest)
        return SafeDecision("allow", risk.value, gate_reason, "allowed", digest)


class SafeModeSession:
    """Interactive safe mode: request -> prompt -> submit -> run (one token)."""

    def __init__(self, authority: ApprovalAuthority,
                 prompt: ApprovalPrompt | None = None, *,
                 receipts: ReceiptLog | None = None,
                 egress: "EgressGuard | None" = None) -> None:
        if not isinstance(authority, ApprovalAuthority):
            raise TypeError("authority must be an ApprovalAuthority")
        self.authority = authority
        self.prompt = prompt
        self.receipts = receipts
        # Per-session egress policy: a refused host is a hard block, an
        # unlisted host becomes a confirmation naming the exact host.
        self.egress = egress
        self._gate = SafeModeGate(authority)
        self._pending: Action | None = None
        self._pending_risk = ""

    @property
    def pending(self) -> Action | None:
        return self._pending

    def request(self, action: Action) -> SafeDecision:
        """Classify an action; a destructive one opens a confirmation prompt."""
        risk, gate_decision, gate_reason = classify(action, egress=self.egress)
        digest = action_hash(action)
        if gate_decision is GateDecision.BLOCK:
            return self._record(SafeDecision(
                "blocked", risk.value, gate_reason, "gate_block", digest), "blocked")
        if gate_decision is not GateDecision.CONFIRM:
            return self._record(SafeDecision(
                "allow", risk.value, gate_reason, "allowed", digest), "human")
        self._pending = action
        self._pending_risk = risk.value
        if self.prompt is not None:
            self.prompt.show()
        return self._record(SafeDecision(
            "needs_approval", risk.value,
            "destructive action needs human confirmation", "prompt_shown", digest),
            "human")

    def submit(self, choice: str, source: str = "human") -> SafeDecision:
        """Resolve the pending prompt; approval mints a single-use token."""
        if self._pending is None:
            return self._record(SafeDecision(
                "blocked", "", "no pending confirmation", "no_pending"), source)
        if self.prompt is None:
            self._pending = None
            return self._record(SafeDecision(
                "denied", self._pending_risk, "no approval prompt wired",
                "no_prompt"), source)
        decision = self.prompt.submit(choice, source)
        if decision is None:
            # Input arrived inside the grace window: ignored, prompt still open.
            return SafeDecision("needs_approval", self._pending_risk,
                                "input ignored during grace window", "ignored",
                                action_hash(self._pending))
        action = self._pending
        self._pending = None
        if not decision.granted:
            return self._record(SafeDecision(
                "denied", self._pending_risk, decision.reason,
                f"prompt_{decision.source}", action_hash(action)), decision.source)
        token = self.authority.issue(action, "human")
        return self._record(SafeDecision(
            "allow", self._pending_risk, "human approved", "approved",
            action_hash(action), token), "human")

    def run(self, action: Action, approval: Approval,
            dispatch: Callable[[], Any]) -> SafeDecision:
        """Consume a host token for this exact action, then dispatch once."""
        outcome = self._gate.check(action, approved=True, approval=approval,
                                   egress=self.egress)
        if not outcome.allowed:
            return self._record(outcome, "human")
        try:
            dispatch()
        except Exception as exc:  # fail closed: a dispatch error is not success
            return self._record(SafeDecision(
                "blocked", outcome.risk, f"dispatch error: {type(exc).__name__}",
                "dispatch_error", outcome.action_hash), "human")
        return self._record(SafeDecision(
            "allow", outcome.risk, "dispatched after confirmation", "dispatched",
            outcome.action_hash), "human")

    def _record(self, decision: SafeDecision, source: str) -> SafeDecision:
        if self.receipts is not None:
            self.receipts.append("safe_mode", {
                "decision": decision.decision,
                "risk": decision.risk,
                "reason_code": decision.reason_code,
                "action_hash": decision.action_hash,
                "source": str(source or "unknown")[:20],
            })
        return decision
