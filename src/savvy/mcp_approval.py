"""Approval-over-MCP: structured, hash-bound human approval for mutating tools.

The MCP core is dry-run, so it can describe an action but never has authority
to execute one. This module is the session-side bookkeeping that makes an
approval a *state machine* rather than a boolean: a mutating tool call opens a
ticket bound to the canonical action hash, a decision may only arrive for that
same hash, and execution is a single consumed transition.

Invariants (each one closes a real failure mode):

- **The caller never grants itself authority.** A boolean in the arguments
  (``approved: true``) is not a decision; only a ticket bound to the action
  hash can authorise an execution.
- **A changed action invalidates the decision.** A decision carries the hash
  it answers; if the action no longer hashes to it the decision is refused and
  the ticket stays pending. A human who approved "click Save" cannot have that
  consent reused for "click Delete".
- **Replay is idempotent, never a second execution.** Repeating a decision
  returns the recorded outcome; repeating an *executed* ticket returns the
  recorded execution marked ``replay``.
- **Timeout fails closed.** A pending ticket past its deadline is expired and
  every later use is refused with ``decision=timeout`` semantics.
- **No secrets on the wire.** The human summary carries the target and (for
  non-input verbs) a short text excerpt; typed input text is omitted because
  it is the highest-risk content, and secret-looking text is redacted.

The store is thread-safe: a decision typically arrives from the host UI on
another thread while the agent's tool call is waiting, which is exactly why
:meth:`McpApprovalStore.await_decision` blocks on a condition instead of
sleep-polling. The clock is injected so tests never assert on wall time.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .approval import action_hash as canonical_action_hash
from .gate import Action, GateDecision, Risk, classify, secret_value_reason

#: Decisions a host may deliver. ``approve`` is the only one that can execute.
APPROVAL_VERBS = ("request", "decide", "status", "events")
DECISION_CHOICES = ("approve", "deny")

#: Ticket states. ``pending`` -> ``approved``/``denied`` -> ``executed``.
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUS_EXPIRED = "expired"
STATUS_EXECUTED = "executed"

#: Cap on the human-readable text excerpt (chars, both Python and Rust core).
SUMMARY_EXCERPT_CHARS = 80

#: Verbs whose text is never echoed in a summary: typed content is the most
#: likely carrier of a credential, and the ticket does not need it.
OMITTED_TEXT_KINDS = frozenset({"type", "key"})

#: Upper bound for a blocking wait, so a tool call can never wedge a client
#: forever. The default is 0: a single-stream client answers a ticket out of
#: band, so blocking is opt-in per call.
MAX_WAIT_MS = 60_000


@dataclass
class ApprovalTicket:
    """One approval request: the hash it is bound to and how it ended."""

    approval_id: str
    action_hash: str
    summary: str
    kind: str
    expires_at: float
    status: str = STATUS_PENDING
    reason: str = ""
    source: str = "human"
    decisions: int = 0
    executions: int = 0

    @property
    def decided(self) -> bool:
        return self.status in (STATUS_APPROVED, STATUS_DENIED, STATUS_EXPIRED)

    def public(self) -> dict:
        """Wire view: no clock values, no free text beyond the summary."""
        return {
            "approval_id": self.approval_id,
            "action_hash": self.action_hash,
            "kind": self.kind,
            "status": self.status,
            "reason": self.reason,
            "decisions": self.decisions,
            "executions": self.executions,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ApprovalOutcome:
    """What a decision or an execution attempt resolved to."""

    ok: bool
    status: str
    reason: str
    ticket: ApprovalTicket | None = None
    replay: bool = False


def summarize(kind: str, text: str, target: str) -> str:
    """Human summary for an approval prompt: no secrets, one line, bounded.

    Typed input text is omitted outright; other verbs get a short excerpt so a
    human can see what they are approving. Secret-looking text is redacted
    even though the gate blocks it earlier - this function must be safe on its
    own, because a summary can be logged.
    """
    where = target.strip() or "the current screen"
    summary = f"{kind} on {where}"
    if not text:
        return summary
    if kind in OMITTED_TEXT_KINDS:
        return f"{summary} (text omitted)"
    if secret_value_reason(text) is not None:
        return f'{summary} text="[redacted]"'
    flat = "".join(" " if ch < " " or ch == "\x7f" else ch for ch in text)
    excerpt = flat[:SUMMARY_EXCERPT_CHARS]
    if len(flat) > SUMMARY_EXCERPT_CHARS:
        excerpt += "..."
    return f'{summary} text="{excerpt}"'


def mutating(risk: Risk, decision: GateDecision) -> bool:
    """True when an action changes state and is not already hard-blocked."""
    return decision is not GateDecision.BLOCK and risk is not Risk.READ


class McpApprovalStore:
    """Session-scoped approval tickets; thread-safe, clock-injected.

    ``ttl_s`` bounds how long a pending ticket may wait before it expires into
    a deny. ``now`` is injected because every deadline here is a policy
    decision, and tests must be able to move it.
    """

    def __init__(self, ttl_s: float = 120.0,
                 now: Callable[[], float] | None = None) -> None:
        if ttl_s <= 0:
            raise ValueError("approval ttl must be positive")
        self._ttl = float(ttl_s)
        self._now = now or time.monotonic
        self._tickets: dict[str, ApprovalTicket] = {}
        self._events: list[dict] = []
        self._lock = threading.Condition()

    # -- internals ----------------------------------------------------
    def _event(self, kind: str, ticket: ApprovalTicket | None = None,
               **extra) -> None:
        """Append one ordered event; ``seq`` is the only ordering guarantee."""
        entry = {"seq": len(self._events) + 1, "kind": kind}
        if ticket is not None:
            entry["approval_id"] = ticket.approval_id
            entry["action_hash"] = ticket.action_hash
        entry.update({k: v for k, v in extra.items() if v is not None})
        self._events.append(entry)

    def _expire_if_due(self, ticket: ApprovalTicket) -> bool:
        """Move a pending ticket past its deadline to expired (deny)."""
        if ticket.status is STATUS_PENDING and self._now() > ticket.expires_at:
            ticket.status = STATUS_EXPIRED
            ticket.reason = "approval timed out"
            ticket.source = "timeout"
            self._event("expire", ticket, reason=ticket.reason)
            self._lock.notify_all()
            return True
        return False

    @staticmethod
    def _ticket_id(action_hash: str) -> str:
        # Deterministic: the same action retried reuses its ticket instead of
        # piling up prompts, and both cores derive the same id.
        return f"ap-{action_hash[:16]}"

    # -- request ------------------------------------------------------
    def request(self, action: Action) -> ApprovalOutcome:
        """Open (or return the existing) ticket for a mutating action."""
        risk, decision, reason = classify(action)
        if decision is GateDecision.BLOCK:
            with self._lock:
                self._event("refuse_blocked", None, reason=reason)
            return ApprovalOutcome(False, "blocked", reason)
        if not mutating(risk, decision):
            with self._lock:
                self._event("refuse_not_mutating", None)
            return ApprovalOutcome(False, "not_mutating", reason)
        digest = canonical_action_hash(action)
        with self._lock:
            ticket = self._tickets.get(self._ticket_id(digest))
            if ticket is not None and ticket.status is not STATUS_EXPIRED:
                # A live or already-decided ticket answers the retry; the
                # caller learns its status rather than minting a second id.
                if ticket.status is STATUS_PENDING:
                    self._expire_if_due(ticket)
                return ApprovalOutcome(
                    ticket.status in (STATUS_APPROVED, STATUS_EXECUTED),
                    ticket.status, ticket.reason, ticket,
                )
            ticket = ApprovalTicket(
                approval_id=self._ticket_id(digest),
                action_hash=digest,
                summary=summarize(action.kind, action.text, action.target),
                kind=action.kind,
                expires_at=self._now() + self._ttl,
            )
            self._tickets[ticket.approval_id] = ticket
            self._event("request", ticket, status=ticket.status)
            return ApprovalOutcome(True, ticket.status, ticket.reason, ticket)

    # -- decision -----------------------------------------------------
    def decide(self, approval_id: str, expected_hash: str,
               choice: str) -> ApprovalOutcome:
        """Deliver a decision for ``approval_id``, bound to ``expected_hash``.

        The hash the decider names must equal the ticket's hash *and* the
        ticket must still be pending. Repeating an identical decision returns
        the recorded outcome (``replay=True``); a conflicting one is refused so
        an approve can never be re-labelled into a deny or vice versa.
        """
        if choice not in DECISION_CHOICES:
            raise ValueError(f"unknown approval choice {choice!r}")
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                self._event("refuse_unknown_id", None, approval_id=approval_id)
                return ApprovalOutcome(False, "refused", "unknown approval id")
            if expected_hash != ticket.action_hash:
                # A changed action must invalidate consent: the ticket stays
                # pending so the human can still answer the real action.
                self._event("refuse_hash_mismatch", ticket, reason="action changed")
                return ApprovalOutcome(
                    False, "refused", "action_hash does not match this approval",
                    ticket,
                )
            if self._expire_if_due(ticket):
                return ApprovalOutcome(False, ticket.status, ticket.reason, ticket)
            if ticket.status in (STATUS_APPROVED, STATUS_DENIED):
                recorded = STATUS_APPROVED if choice == "approve" else STATUS_DENIED
                if ticket.status is recorded:
                    self._event("decide_replay", ticket, status=ticket.status)
                    return ApprovalOutcome(True, ticket.status, ticket.reason,
                                           ticket, replay=True)
                self._event("refuse_conflicting_decision", ticket,
                            status=ticket.status)
                return ApprovalOutcome(
                    False, "refused", f"already {ticket.status}", ticket,
                )
            ticket.status = STATUS_APPROVED if choice == "approve" else STATUS_DENIED
            ticket.reason = "human approved" if choice == "approve" else "human denied"
            ticket.decisions += 1
            self._event("decide", ticket, status=ticket.status,
                        decision=choice)
            self._lock.notify_all()
            return ApprovalOutcome(True, ticket.status, ticket.reason, ticket)

    # -- execution ----------------------------------------------------
    def consume(self, approval_id: str, expected_hash: str,
                action: Action | None = None) -> ApprovalOutcome:
        """Burn an approved ticket for exactly one execution.

        ``action`` (when given) must still hash to the ticket's hash, so a
        decision cannot be retargeted by editing the action between the
        decision and the execution. Replays after execution are idempotent and
        never execute twice.
        """
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                self._event("refuse_unknown_id", None, approval_id=approval_id)
                return ApprovalOutcome(False, "refused", "unknown approval id")
            if expected_hash != ticket.action_hash:
                self._event("refuse_hash_mismatch", ticket, reason="action changed")
                return ApprovalOutcome(
                    False, "refused", "action_hash does not match this approval",
                    ticket,
                )
            if action is not None and canonical_action_hash(action) != ticket.action_hash:
                self._event("refuse_hash_mismatch", ticket, reason="action changed")
                return ApprovalOutcome(
                    False, "refused", "action does not match this approval", ticket,
                )
            if self._expire_if_due(ticket):
                return ApprovalOutcome(False, ticket.status, ticket.reason, ticket)
            if ticket.status is STATUS_EXECUTED:
                self._event("execute_replay", ticket)
                return ApprovalOutcome(True, ticket.status, ticket.reason,
                                       ticket, replay=True)
            if ticket.status is not STATUS_APPROVED:
                self._event("refuse_not_approved", ticket, status=ticket.status)
                return ApprovalOutcome(False, ticket.status, ticket.reason or
                                       "no approval", ticket)
            ticket.status = STATUS_EXECUTED
            ticket.executions += 1
            self._event("execute", ticket)
            return ApprovalOutcome(True, ticket.status, ticket.reason, ticket)

    # -- reads --------------------------------------------------------
    def status(self, approval_id: str) -> ApprovalOutcome:
        with self._lock:
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                return ApprovalOutcome(False, "unknown", "unknown approval id")
            if ticket.status is STATUS_PENDING:
                self._expire_if_due(ticket)
            return ApprovalOutcome(True, ticket.status, ticket.reason, ticket)

    def await_decision(self, approval_id: str, timeout_ms: int = 0) -> ApprovalOutcome:
        """Block until the ticket is decided/expired or ``timeout_ms`` elapses.

        Fail closed: a wait that ends without a decision leaves the ticket
        pending, and the caller must treat that as "no approval" (it never
        becomes an implicit yes). ``timeout_ms`` is capped at :data:`MAX_WAIT_MS`.
        """
        budget = min(max(int(timeout_ms), 0), MAX_WAIT_MS) / 1000.0
        deadline = self._now() + budget
        with self._lock:
            while True:
                ticket = self._tickets.get(approval_id)
                if ticket is None:
                    return ApprovalOutcome(False, "unknown", "unknown approval id")
                if ticket.status is STATUS_PENDING:
                    self._expire_if_due(ticket)
                if ticket.decided or ticket.status is STATUS_EXECUTED:
                    return ApprovalOutcome(
                        ticket.status is STATUS_APPROVED,
                        ticket.status, ticket.reason, ticket,
                    )
                remaining = deadline - self._now()
                if remaining <= 0:
                    # Report the wait's outcome; do not fabricate consent and
                    # do not expire the ticket (the human may still answer).
                    self._event("wait_timeout", ticket)
                    return ApprovalOutcome(False, STATUS_PENDING, "no decision yet",
                                           ticket)
                self._lock.wait(remaining)

    def events(self) -> list[dict]:
        with self._lock:
            return [dict(entry) for entry in self._events]

    def pending(self) -> list[ApprovalTicket]:
        with self._lock:
            return [t for t in self._tickets.values() if t.status is STATUS_PENDING]


def ticket_payload(outcome: ApprovalOutcome, ttl_s: float | None = None) -> dict:
    """Stable wire payload for a ticket (ids, hashes, status, summary).

    A refused outcome reports the refusal, not the ticket's status: "refused"
    with a reason is what the host needs to see, while the ticket keeps its
    real state (usually still ``pending``) so the prompt is not burnt.
    """
    ticket = outcome.ticket
    if ticket is None:
        return {"status": outcome.status, "reason": outcome.reason}
    payload = ticket.public()
    if not outcome.ok:
        payload["status"] = outcome.status
        payload["reason"] = outcome.reason
    payload["replay"] = outcome.replay
    payload["expires_in_s"] = int(ttl_s) if ttl_s is not None else None
    return payload


def approval_suffix(ticket: ApprovalTicket, ttl_s: float) -> str:
    """Reply-text suffix a mutating ``savvy_act`` appends before executing.

    Kept in one place so the Rust core can mirror the exact same line.
    """
    return (
        f"; approval required: id={ticket.approval_id} "
        f"action_hash={ticket.action_hash} expires_in_s={int(ttl_s)} "
        f'summary="{ticket.summary}"; not executed pending a decision '
        f"bound to this hash"
    )


def summarize_events(events: Iterable[dict]) -> str:
    """Compact one-line event trace, used by tests and logs."""
    return " ".join(
        f"{e['seq']}:{e['kind']}" + (f"({e.get('status')})" if e.get("status") else "")
        for e in events
    )
