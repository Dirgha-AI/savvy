"""Out-of-band approval tokens: the model proposes, the host approves.

The host process holds a secret the model cannot read
and reveals a per-action token only after a human approves. Each token binds
the exact action (canonical hash), an expiry and a single-use nonce, so a
model can neither mint, replay nor retarget an approval. Fail closed: no
secret or no ttl means no authority at all.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from .gate import Action


#: Every approval records where the answer came from. Only "human" may grant.
APPROVAL_SOURCES = ("human", "injected", "default", "timeout")


@dataclass(frozen=True)
class Approval:
    action_hash: str
    expires_at: float
    nonce: str
    signature: str
    #: Provenance of the answer. Defaults to "human" so existing callers and
    #: tokens stay valid; non-human sources are rejected by the authority.
    source: str = "human"

    def __post_init__(self) -> None:
        if self.source not in APPROVAL_SOURCES:
            raise ValueError(f"unknown approval source {self.source!r}")


@dataclass(frozen=True)
class Decision:
    """One approval outcome with its provenance and reason.

    The module has no persistent receipt file, so the decision itself is the
    receipt: ``source`` says who answered and ``reason`` says why it stuck.
    """

    granted: bool
    source: str
    reason: str
    approval: Approval | None = None


def confirm_action(approval: Any, action: Action) -> tuple[bool, str]:
    """Resolve one CONFIRM action against any approval handle, failing closed.

    Supported handles: a mapping with an explicit boolean ``granted`` key (a
    ``SpokenApprover.confirm`` result), an object with a ``confirm(action)``
    method (a ``SpokenApprover``), or an object with a boolean ``granted``
    attribute. Anything else (``None``, unknown objects, non-``True`` values
    or a raising approver) denies.
    """
    if approval is None:
        return False, "needs_approval"
    if isinstance(approval, Mapping):
        granted = approval.get("granted") is True
        status = str(approval.get("status") or ("granted" if granted else "denied"))
        return granted, status
    confirm = getattr(approval, "confirm", None)
    if callable(confirm):
        try:
            result = confirm(action)
        except Exception:  # fail closed: an unavailable approver cannot grant
            return False, "approver_error"
        if isinstance(result, Mapping):
            granted = result.get("granted") is True
            status = str(result.get("status") or ("granted" if granted else "denied"))
            return granted, status
        granted = getattr(result, "granted", False) is True
        return granted, "granted" if granted else "denied"
    granted = getattr(approval, "granted", False) is True
    return granted, "granted" if granted else "needs_approval"


def approval_granted(approval: Any, action: Action | None = None) -> bool:
    """Boolean view of :func:`confirm_action` for executors."""
    if action is None:
        if approval is None:
            return False
        if isinstance(approval, Mapping):
            return approval.get("granted") is True
        return getattr(approval, "granted", False) is True
    return confirm_action(approval, action)[0]


def action_hash(action: Action) -> str:
    """Canonical SHA-256 over kind/text/target (sorted fields, tight separators)."""
    canonical = json.dumps(
        {"kind": action.kind, "text": action.text, "target": action.target},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sign(secret: bytes, action_digest: str, expires_at: float, nonce: str) -> str:
    message = f"{action_digest}|{expires_at}|{nonce}".encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


class ApprovalAuthority:
    """Host-side issuer/verifier for per-action approval tokens.

    The secret lives in the host process only; ``redacted()`` is the safe
    string to log. Consumed nonces are remembered so a token is single-use,
    and ``verify`` also rejects them so a caller cannot replay by mistake.
    """

    def __init__(
        self,
        secret: bytes,
        ttl_s: int = 120,
        now: Callable[[], float] | None = None,
    ) -> None:
        if not secret:
            raise ValueError("approval secret must be non-empty")
        if ttl_s <= 0:
            raise ValueError("approval ttl must be positive")
        self._secret = bytes(secret)
        self._ttl = ttl_s
        self._now = now or time.time
        self._used: set[str] = set()
        self.last_error: str | None = None

    def issue(self, action: Action, source: str = "human") -> Approval:
        """Mint a token only for a human answer; anything else is refused.

        Injected/synthetic input can never approve: it is recorded in
        ``last_error`` and raises instead of minting a token.
        """
        if source not in APPROVAL_SOURCES:
            raise ValueError(f"unknown approval source {source!r}")
        if source != "human":
            self.last_error = f"{source} input cannot approve"
            raise PermissionError(self.last_error)
        digest = action_hash(action)
        expires_at = self._now() + self._ttl
        nonce = secrets.token_hex(16)
        return Approval(
            action_hash=digest,
            expires_at=expires_at,
            nonce=nonce,
            signature=_sign(self._secret, digest, expires_at, nonce),
            source=source,
        )

    def request(self, action: Action, source: str = "human") -> Decision:
        """Issue-or-deny with a recorded reason; never raises for bad input."""
        if source == "injected":
            return Decision(False, "injected", "injected input cannot approve")
        if source != "human":
            return Decision(False, source, f"{source} is not a human approval")
        return Decision(True, "human", "human approved", self.issue(action, source))

    def verify(self, action: Action, approval: Approval) -> bool:
        """True only for an unexpired token bound to this exact action."""
        self.last_error = None
        if not (
            isinstance(approval.action_hash, str)
            and isinstance(approval.nonce, str)
            and isinstance(approval.signature, str)
            and isinstance(approval.expires_at, (int, float))
        ):
            self.last_error = "malformed approval"
            return False
        if self._now() > approval.expires_at:
            self.last_error = "expired"
            return False
        if not hmac.compare_digest(approval.action_hash, action_hash(action)):
            self.last_error = "action mismatch"
            return False
        expected = _sign(
            self._secret, approval.action_hash, approval.expires_at, approval.nonce
        )
        if not hmac.compare_digest(approval.signature, expected):
            self.last_error = "bad signature"
            return False
        if approval.nonce in self._used:
            self.last_error = "already used"
            return False
        return True

    def consume(self, action: Action, approval: Approval) -> bool:
        """Verify, then burn the nonce so the token can never be reused."""
        if not self.verify(action, approval):
            return False
        self._used.add(approval.nonce)
        return True

    def redacted(self) -> str:
        """Safe to log: never includes the secret."""
        return (
            f"ApprovalAuthority(secret=<redacted>, ttl_s={self._ttl}, "
            f"used={len(self._used)})"
        )


def model_cannot_approve() -> None:
    """Guard for executor paths: approval must originate from the host.

    Executors call this when an action arrives without a host-issued
    ``ApprovalAuthority`` token. It is a hard failure, never a prompt the
    model can answer itself. (Documented helper; not wired yet.)
    """
    raise PermissionError("approval must come from the host, not the model")


class ApprovalPrompt:
    """The human-in-the-loop prompt, hardened so it cannot approve itself.

    Rules (each one closes a real failure mode):

    - **Grace window (0.5 s).** Input arriving before the human could have
      seen the prompt is ignored. A Return keypress queued while the overlay
      was still painting, or a synthetic event racing the first frame, must
      not count as consent. 0.5 s is the shortest window that covers a slow
      first paint on a low-end device.
    - **Injected input never approves.** Anything arriving through an
      injected-input path is tagged ``"injected"`` and denied, whatever it
      says. A model that can type can also press the button.
    - **Default is deny.** Return with nothing focused is ``"default"`` and
      denies; there is no "yes by accident".
    - **No always wins.** Once a deny lands in a prompt's window, a racing
      approve in that same window is denied too.
    - **Timeout is a deny**, recorded as ``"timeout"``.

    Every decision is kept in ``decisions`` (an in-memory receipt: source and
    reason, never free text from the model).
    """

    GRACE_S = 0.5

    def __init__(self, now: Callable[[], float] | None = None) -> None:
        self._now = now or time.monotonic
        self._shown_at: float | None = None
        self._denied = False
        self._decisions: list[Decision] = []

    @property
    def decisions(self) -> tuple[Decision, ...]:
        return tuple(self._decisions)

    def show(self) -> None:
        """Prompt became visible: start the grace window."""
        self._shown_at = self._now()
        self._denied = False

    def submit(self, choice: str, source: str = "human") -> Decision | None:
        """Answer the prompt. Returns None when the input is ignored.

        ``choice`` is one of ``approve``, ``deny``, ``default`` (Return with
        nothing focused) or ``timeout``. ``source`` is who delivered it.
        """
        if source not in APPROVAL_SOURCES:
            raise ValueError(f"unknown approval source {source!r}")
        if source == "injected":
            return self._record(
                Decision(False, "injected", "injected input cannot approve")
            )
        if choice == "timeout":
            return self._record(Decision(False, "timeout", "prompt timed out"))
        if self._shown_at is None:
            return self._record(Decision(False, source, "no prompt pending"))
        # Grace: ignore input that arrives before the human could have seen
        # the prompt. Timeout above is a clock event, not input.
        if self._now() - self._shown_at < self.GRACE_S:
            return None
        if choice == "default":
            return self._record(
                Decision(False, "default", "no focused choice: default is deny")
            )
        if choice == "deny":
            self._denied = True
            return self._record(Decision(False, source, "denied"))
        if choice == "approve":
            if self._denied:
                return self._record(
                    Decision(False, source, "deny wins in the same window")
                )
            return self._record(Decision(True, source, "approved"))
        raise ValueError(f"unknown approval choice {choice!r}")

    def submit_all(
        self, choices: list[str], source: str = "human"
    ) -> Decision | None:
        """Resolve several answers in one window; a deny anywhere wins."""
        if "deny" in choices:
            return self.submit("deny", source)
        decision: Decision | None = None
        for choice in choices:
            decision = self.submit(choice, source)
            if decision is not None and not decision.granted:
                break
        return decision

    def _record(self, decision: Decision) -> Decision:
        self._decisions.append(decision)
        return decision
