"""Signed receipt records for individual actions (CU-19/44/46/49 remainder).

Why this exists: :mod:`savvy.receipts` is the unsigned v0 hash chain and
:mod:`savvy.receipt_v1` is the signed chain primitive, but neither says what an
*action* record may contain. This module is that contract: fixed payload keys,
fixed reason-code shape, and a verify that fails closed for a caller who holds
only the public key.

Invariants, all fail closed:

1. **No raw action data.** Records carry hashes, fixed reason codes, counts,
   mode and booleans only. Raw action text, URLs, selectors and exception
   messages are rejected, not redacted after the fact.
2. **Signed, always.** Every record is signed by the injected signer; a log
   that cannot verify its existing chain against that signer's public key is
   refused at construction instead of being appended to.
3. **Verification is a veto.** :func:`verify_action_receipts` and
   :func:`require_action_receipts` report/raise on any tamper; a failed check
   never returns success.
"""
from __future__ import annotations

import re
from pathlib import Path
from .receipt_v1 import ReceiptLogV1, ReceiptSigner, verify_v1

__all__ = [
    "ACTION_PAYLOAD_KEYS",
    "ACTION_STATUSES",
    "ActionReceiptError",
    "ActionReceiptLog",
    "action_payload",
    "require_action_receipts",
    "verify_action_receipts",
]

#: Payload keys an action record may carry. Anything else is refused so a new
#: field cannot quietly smuggle action text or a credential into the chain.
ACTION_PAYLOAD_KEYS = frozenset({
    "action_kind",
    "status",
    "reason_code",
    "mode",
    "command_sha256",
    "target_sha256",
    "step",
    "verified",
})

#: Statuses an action can end in. Mirrors the executor's outcome vocabulary.
ACTION_STATUSES = frozenset({
    "executed", "verified", "failed", "blocked", "needs_approval",
    "dry_run", "error", "uncertain",
})

_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ActionReceiptError(ValueError):
    """An action record is malformed or a receipt chain cannot be trusted."""


def _code(value: str, field: str) -> str:
    if not isinstance(value, str) or not _CODE_RE.match(value):
        raise ActionReceiptError(
            f"{field} must be a lowercase snake_case code (<=48 chars), got {value!r}")
    return value


def _sha(value: str, field: str) -> str:
    if value in ("", None):
        return ""
    if not isinstance(value, str) or not _HEX64_RE.match(value):
        raise ActionReceiptError(f"{field} must be 64 lowercase hex chars or empty")
    return value


def action_payload(
    *,
    action_kind: str,
    status: str,
    reason_code: str,
    mode: str = "",
    command_sha256: str = "",
    target_sha256: str = "",
    step: int = 0,
    verified: bool | None = None,
    **extra: object,
) -> dict:
    """Build the receipt-safe payload for one action.

    ``reason_code`` is a fixed vocabulary word (``gate_blocked``,
    ``egress_blocked``, ...), never a message: messages can carry the target.
    """
    if extra:
        raise ActionReceiptError(
            f"payload fields not allowed for an action record: {sorted(extra)}")
    payload: dict = {
        "action_kind": _code(action_kind, "action_kind"),
        "status": _code(status, "status"),
        "reason_code": _code(reason_code, "reason_code"),
    }
    if payload["status"] not in ACTION_STATUSES:
        raise ActionReceiptError(
            f"status {status!r} is not an action status; expected one of "
            f"{sorted(ACTION_STATUSES)}")
    if mode:
        payload["mode"] = _code(mode, "mode")
    if command_sha256:
        payload["command_sha256"] = _sha(command_sha256, "command_sha256")
    if target_sha256:
        payload["target_sha256"] = _sha(target_sha256, "target_sha256")
    if step:
        if isinstance(step, bool) or not isinstance(step, int) or step < 0:
            raise ActionReceiptError("step must be an integer >= 0")
        payload["step"] = step
    if verified is not None:
        if not isinstance(verified, bool):
            raise ActionReceiptError("verified must be a boolean")
        payload["verified"] = verified
    return payload


def validate_action_payload(payload: object) -> list[str]:
    """Every problem with one action payload, empty when it is well formed."""
    if not isinstance(payload, dict):
        return ["payload must be an object"]
    problems: list[str] = []
    unknown = sorted(set(payload) - ACTION_PAYLOAD_KEYS)
    if unknown:
        problems.append(f"payload keys not allowed for an action record: {unknown}")
    for key in ("action_kind", "status", "reason_code"):
        if key not in payload:
            problems.append(f"payload is missing {key!r}")
        elif not isinstance(payload[key], str) or not _CODE_RE.match(payload[key]):
            problems.append(f"payload {key!r} is not a snake_case code")
    if payload.get("status") not in ACTION_STATUSES:
        problems.append(f"payload status {payload.get('status')!r} is not an action status")
    for key in ("command_sha256", "target_sha256"):
        if key in payload and payload[key] not in ("", None):
            value = payload[key]
            if not isinstance(value, str) or not _HEX64_RE.match(value):
                problems.append(f"payload {key!r} is not 64 lowercase hex chars")
    return problems


class ActionReceiptLog:
    """Append-only, signed action receipt chain.

    A thin policy layer over :class:`~savvy.receipt_v1.ReceiptLogV1`: every
    ``append_action`` builds an action payload, then the v1 log signs and
    chains it. Resuming an existing file re-verifies the whole chain first.
    """

    def __init__(self, path: str | Path, signer: ReceiptSigner) -> None:
        if not callable(getattr(signer, "sign", None)):
            raise TypeError("signer must implement sign(message) -> bytes")
        self.log = ReceiptLogV1(path, signer)

    @property
    def path(self) -> Path:
        return self.log.path

    @property
    def signer(self) -> ReceiptSigner:
        return self.log.signer

    def append_action(self, **fields: object) -> dict:
        """Sign and append one action record; returns the written record."""
        payload = action_payload(**fields)  # type: ignore[arg-type]
        return self.log.append("action", payload)

    def head(self):
        return self.log.head()


def verify_action_receipts(path: str | Path, verifier_or_pub: object) -> tuple[bool, list[str]]:
    """Verify a signed action chain offline; collect every problem.

    Returns ``(ok, errors)``. ``ok`` is only ``True`` when the chain verifies
    *and* every record is well-shaped for an action.
    """
    ok, errors = verify_v1(path, verifier_or_pub)
    problems = list(errors)
    try:
        import json

        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return False, problems + [f"cannot read receipt log: {exc}"]
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # verify_v1 already reported the JSON error
        if not isinstance(rec, dict):
            continue
        if rec.get("kind") != "action":
            problems.append(f"line {lineno}: record kind is not 'action'")
        for problem in validate_action_payload(rec.get("payload")):
            problems.append(f"line {lineno}: {problem}")
    return (ok and not problems), problems


def require_action_receipts(path: str | Path, verifier_or_pub: object) -> None:
    """Raise :class:`ActionReceiptError` unless the chain verifies cleanly."""
    ok, errors = verify_action_receipts(path, verifier_or_pub)
    if not ok:
        raise ActionReceiptError(
            "action receipt chain failed verification: " + "; ".join(errors))
