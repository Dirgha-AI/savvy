"""Post-action grounded verification: did the action do what was intended?

Pre-action verification (``click_verify``) asks whether a point really is
the intended control. This module asks the follow-up question after dispatch:
did observed state actually move to the intended outcome? An expectation is
a deterministic predicate over a before/after :class:`Snapshot` (screen
hash, state fields, element table). A :class:`RetryPolicy` bounds retries or
aborts; the runner never reports success unless every expectation passed,
and records evidence hashes for the receipt chain.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .receipts import ReceiptLog

EXPECTATION_KINDS = (
    "screen_changed", "field_equals", "field_present", "field_absent",
    "text_contains", "element_present", "element_absent",
)


@dataclass(frozen=True)
class Snapshot:
    """Observed state at one point in time (hash + fields + elements)."""

    seq: int = 0
    screen_sha256: str = ""
    fields: dict[str, Any] = field(default_factory=dict)
    elements: dict[str, Any] = field(default_factory=dict)

    def digest(self) -> str:
        canonical = json.dumps(
            {"screen_sha256": self.screen_sha256, "fields": self.fields,
             "elements": self.elements},
            sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class Expectation:
    """One deterministic post-condition on observed state."""

    kind: str
    target: str = ""
    value: Any = None

    def check(self, before: Snapshot, after: Snapshot) -> tuple[bool, str]:
        if self.kind not in EXPECTATION_KINDS:
            return False, f"unknown expectation kind {self.kind!r}"
        if self.kind == "screen_changed":
            if not before.screen_sha256 or not after.screen_sha256:
                return False, "screen hash missing; cannot prove change"
            changed = before.screen_sha256 != after.screen_sha256
            return changed, "screen changed" if changed else "screen unchanged"
        if self.kind == "field_equals":
            if self.target not in after.fields:
                return False, f"field {self.target!r} absent"
            ok = after.fields.get(self.target) == self.value
            return ok, "field equals expected" if ok else "field value differs"
        if self.kind == "field_present":
            ok = self.target in after.fields and after.fields.get(self.target) is not None
            return ok, "field present" if ok else f"field {self.target!r} absent"
        if self.kind == "field_absent":
            ok = self.target not in after.fields
            return ok, "field absent" if ok else f"field {self.target!r} still present"
        if self.kind == "text_contains":
            text = after.fields.get(self.target)
            if not isinstance(text, str):
                return False, f"field {self.target!r} is not text"
            ok = str(self.value) in text
            return ok, "text contains expected" if ok else "text missing expected value"
        if self.kind == "element_present":
            ok = self.target in after.elements
            return ok, "element present" if ok else f"element {self.target!r} absent"
        ok = self.target not in after.elements
        return ok, "element absent" if ok else f"element {self.target!r} still present"


@dataclass(frozen=True)
class PostCheck:
    ok: bool
    reason: str
    expectation: Expectation
    before_sha256: str
    after_sha256: str


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry/abort policy; ``max_attempts`` counts total attempts."""

    max_attempts: int = 2
    on_failure: str = "abort"  # abort | retry

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.on_failure not in ("abort", "retry"):
            raise ValueError("on_failure must be 'abort' or 'retry'")


@dataclass
class ActionResult:
    status: str  # verified | unverified | aborted | error
    attempts: int
    checks: list[PostCheck] = field(default_factory=list)
    reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    receipt_hash: str = ""


def verify_expectations(before: Snapshot, after: Snapshot,
                        expectations: Sequence[Expectation]) -> list[PostCheck]:
    if not expectations:
        raise ValueError("at least one expectation is required")
    checks: list[PostCheck] = []
    for expectation in expectations:
        if not isinstance(expectation, Expectation):
            raise TypeError("expectations must be Expectation instances")
        ok, reason = expectation.check(before, after)
        checks.append(PostCheck(ok=ok, reason=reason, expectation=expectation,
                                before_sha256=before.digest(),
                                after_sha256=after.digest()))
    return checks


class GroundedActionRunner:
    """Observe -> act -> re-observe -> verify, with bounded retry or abort."""

    def __init__(self, observe: Callable[[], Snapshot],
                 act: Callable[[int], Any],
                 expectations: Sequence[Expectation],
                 policy: RetryPolicy | None = None,
                 receipts: ReceiptLog | None = None) -> None:
        if not callable(observe) or not callable(act):
            raise TypeError("observe and act must be callable")
        if not expectations:
            raise ValueError("at least one expectation is required")
        self.observe = observe
        self.act = act
        self.expectations = tuple(expectations)
        self.policy = policy or RetryPolicy()
        self.receipts = receipts

    def run(self) -> ActionResult:
        before = self.observe()
        checks: list[PostCheck] = []
        attempts = 0
        status, reason = "unverified", ""
        for attempt in range(1, self.policy.max_attempts + 1):
            attempts = attempt
            try:
                self.act(attempt)
            except Exception as exc:  # fail closed: an action error is not success
                status, reason = "error", f"action error: {type(exc).__name__}"
                break
            after = self.observe()
            checks = verify_expectations(before, after, self.expectations)
            if all(check.ok for check in checks):
                status, reason = "verified", "all expectations satisfied"
                break
            failed = [check.reason for check in checks if not check.ok]
            reason = "; ".join(failed)
            if self.policy.on_failure == "abort":
                status = "aborted"
                break
            before = after
            status = "unverified"
        evidence = {
            "attempts": attempts,
            "expectations": len(self.expectations),
            "passed": sum(1 for check in checks if check.ok),
            "before_sha256": checks[-1].before_sha256 if checks else before.digest(),
            "after_sha256": checks[-1].after_sha256 if checks else before.digest(),
        }
        receipt_hash = ""
        if self.receipts is not None:
            receipt_hash = self.receipts.append("post_action", {
                "status": status,
                "attempts": attempts,
                "expectations": len(self.expectations),
                "passed": evidence["passed"],
                "before_sha256": evidence["before_sha256"],
                "after_sha256": evidence["after_sha256"],
            })["hash"]
        return ActionResult(status=status, attempts=attempts, checks=checks,
                            reason=reason, evidence=evidence,
                            receipt_hash=receipt_hash)
