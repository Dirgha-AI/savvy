"""Accessibility invoke and set-value actions with gate routing and readback.

The platform accessibility adapters in :mod:`savvy.a11y` are observe-only. This
module adds the actuation seam beside them: ``invoke`` (press a button, activate
a link) and ``set_value`` (write a field's value) through an injected driver,
classified by the safety gate first and verified by re-observing the tree.

Invariants:

* **Gate first.** ``invoke`` is classified as a click and ``set_value`` as a
  typing action. ``BLOCK`` is refused, ``CONFIRM`` returns ``needs_approval``
  without an approval id, and no driver is called until the gate allows it.
* **Fail closed.** A missing/disabled node, an unavailable backend or a raising
  driver returns a refusal; nothing is reported as executed.
* **Readback.** After dispatch the tree is read again: ``set_value`` is
  verified only when the node's value now equals the requested text; ``invoke``
  is verified when the tree changed (or a caller predicate confirms it).
* **Hash-only receipts.** ``a11y.action`` records carry kind, ref, status,
  reason code, verified and the value SHA-256 — never the value itself.
* **Dry-run by default.** With no driver injected, an allowed action returns
  ``planned`` and dispatches nothing.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from .a11y import A11yAdapter, CanonicalNode, CanonicalTree
from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog

VERIFIED = "verified"
EXECUTED = "executed"
PLANNED = "planned"
NEEDS_APPROVAL = "needs_approval"
REFUSED = "refused"
UNAVAILABLE = "unavailable"

__all__ = [
    "A11yActionError", "ActionResult", "A11yActuationDriver", "A11yActionSession",
    "VERIFIED", "EXECUTED", "PLANNED", "NEEDS_APPROVAL", "REFUSED", "UNAVAILABLE",
]


class A11yActionError(ValueError):
    """A malformed action request."""

    def __init__(self, message: str, code: str = "a11y_action_invalid") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ActionResult:
    kind: str
    ref: int
    status: str
    verified: bool
    reason_code: str
    executed: bool = False

    def to_dict(self) -> dict:
        return {"kind": self.kind, "ref": self.ref, "status": self.status,
                "verified": self.verified, "reason_code": self.reason_code,
                "executed": self.executed}


class A11yActuationDriver:
    """Injectable actuation seam; implementations call the platform a11y API."""

    def invoke(self, ref: int) -> None:
        raise NotImplementedError("invoke is not implemented by this driver")

    def set_value(self, ref: int, value: str) -> None:
        raise NotImplementedError("set_value is not implemented by this driver")


def _tree_digest(tree: CanonicalTree) -> str:
    rows = []
    for node in tree.nodes():
        rows.append([node.ref, node.role, node.name, node.value,
                     sorted(node.states), list(node.actions), node.bounds])
    raw = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _node_after(after: CanonicalTree, before: CanonicalNode) -> CanonicalNode | None:
    exact = after.ref(before.ref)
    if exact is not None and exact.id == before.id:
        return exact
    for node in after.nodes():
        if node.id == before.id:
            return node
    return None


class A11yActionSession:
    """Gate-first invoke/set-value over an accessibility adapter."""

    def __init__(self, adapter: A11yAdapter,
                 driver: A11yActuationDriver | None = None,
                 receipts: ReceiptLog | None = None) -> None:
        self.adapter = adapter
        self.driver = driver
        self.receipts = receipts
        self.tree: CanonicalTree | None = None

    def observe(self) -> CanonicalTree:
        self.tree = self.adapter.snapshot()
        return self.tree

    def _resolve(self, target: object, role: str | None
                 ) -> tuple[CanonicalTree, CanonicalNode | None]:
        tree = self.tree if self.tree is not None else self.observe()
        if not tree.available:
            return tree, None
        if isinstance(target, bool):
            return tree, None
        if isinstance(target, int):
            return tree, tree.ref(target)
        return tree, tree.find(str(target), role=role)

    def _record(self, kind: str, node: CanonicalNode | None, status: str,
                reason: str, verified: bool, value: str | None = None) -> None:
        if self.receipts is None:
            return
        payload = {"action_kind": kind, "ref": int(node.ref) if node else 0,
                   "status": status, "reason_code": reason, "verified": bool(verified)}
        if value is not None:
            payload["value_sha256"] = hashlib.sha256(value.encode("utf-8")).hexdigest()
        self.receipts.append("a11y.action", payload)

    def _result(self, kind: str, node: CanonicalNode | None, status: str,
                reason: str, verified: bool = False, executed: bool = False,
                value: str | None = None) -> ActionResult:
        self._record(kind, node, status, reason, verified, value)
        return ActionResult(kind=kind, ref=int(node.ref) if node else 0, status=status,
                            verified=verified, reason_code=reason, executed=executed)

    def _gate(self, kind: str, node: CanonicalNode, decision: GateDecision,
              approval_id: str) -> ActionResult | None:
        if decision is GateDecision.BLOCK:
            return self._result(kind, node, REFUSED, "gate_blocked")
        if decision is GateDecision.CONFIRM and not str(approval_id or "").strip():
            return self._result(kind, node, NEEDS_APPROVAL, "approval_required")
        return None

    def invoke(self, target: object, *, role: str | None = None,
               approval_id: str = "", verify=None) -> ActionResult:
        """Activate a button/link by ref or exact name, gated and read back."""
        tree, node = self._resolve(target, role)
        if not tree.available:
            return self._result("invoke", None, UNAVAILABLE, "backend_unavailable")
        if node is None:
            return self._result("invoke", None, REFUSED, "node_missing")
        if not node.enabled:
            return self._result("invoke", node, REFUSED, "node_disabled")
        decision = classify(Action(kind="click", target="element"))[1]
        gated = self._gate("invoke", node, decision, approval_id)
        if gated is not None:
            return gated
        if self.driver is None:
            return self._result("invoke", node, PLANNED, "dry_run")
        try:
            self.driver.invoke(node.ref)
        except Exception:
            return self._result("invoke", node, REFUSED, "driver_error")
        after = self.observe()
        if not after.available:
            return self._result("invoke", node, UNAVAILABLE, "backend_unavailable",
                                executed=True)
        if verify is not None:
            ok = bool(verify(after, node))
        else:
            ok = _tree_digest(after) != _tree_digest(tree)
        if ok:
            return self._result("invoke", node, VERIFIED, "ok", verified=True,
                                executed=True)
        return self._result("invoke", node, EXECUTED, "readback_no_change",
                            executed=True)

    def set_value(self, target: object, value: str, *, role: str | None = None,
                  approval_id: str = "", verify=None) -> ActionResult:
        """Write a field's value by ref or exact name, gated and read back."""
        if not isinstance(value, str):
            raise A11yActionError("value must be a string", "a11y_value_invalid")
        tree, node = self._resolve(target, role)
        if not tree.available:
            return self._result("set_value", None, UNAVAILABLE, "backend_unavailable")
        if node is None:
            return self._result("set_value", None, REFUSED, "node_missing")
        if not node.enabled:
            return self._result("set_value", node, REFUSED, "node_disabled")
        if node.value == value:
            return self._result("set_value", node, REFUSED, "value_unchanged",
                                value=value)
        decision = classify(Action(kind="type", text=value, target="element"))[1]
        gated = self._gate("set_value", node, decision, approval_id)
        if gated is not None:
            return gated
        if self.driver is None:
            return self._result("set_value", node, PLANNED, "dry_run", value=value)
        try:
            self.driver.set_value(node.ref, value)
        except Exception:
            return self._result("set_value", node, REFUSED, "driver_error", value=value)
        after = self.observe()
        if not after.available:
            return self._result("set_value", node, UNAVAILABLE, "backend_unavailable",
                                executed=True, value=value)
        if verify is not None:
            ok = bool(verify(after, node))
        else:
            found = _node_after(after, node)
            ok = found is not None and found.value == value
        if ok:
            return self._result("set_value", node, VERIFIED, "ok", verified=True,
                                executed=True, value=value)
        return self._result("set_value", node, EXECUTED, "readback_mismatch",
                            executed=True, value=value)
