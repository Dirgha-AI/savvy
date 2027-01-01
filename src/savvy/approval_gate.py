"""Fail-closed resolution of CONFIRM approvals for executors and the duplex shell.

The approval may be a mapping with an explicit boolean ``granted`` key (a
``SpokenApprover.confirm`` result), an object with a ``confirm(action)``
method (a ``SpokenApprover``), or an object with a boolean ``granted``
attribute. Anything else — ``None``, unknown objects, non-``True`` values or
a raising approver — denies.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .gate import Action


def confirm_action(approval: Any, action: Action) -> tuple[bool, str]:
    """Resolve one CONFIRM action against any approval handle, failing closed."""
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


__all__ = ["approval_granted", "confirm_action"]
