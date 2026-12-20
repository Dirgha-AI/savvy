"""Approval records and the decision audit log.

Approvals are the durable half of the approval gate: a decision is keyed by
``approval_id`` and bound to the exact action hash it authorised, so replaying a
decision is idempotent but switching the action behind the same id fails
closed. Consumption is a single conditional ``UPDATE`` so two racing consumers
cannot both burn the same token.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from .constants import MAX_APPROVAL_ID_CHARS
from .db import execute, execute_rowcount, fetch_all, fetch_one
from .errors import ApprovalActionMismatchError, ApprovalConflictError


def row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
    result_payload: dict[str, Any] | None = None
    if row["result_json"] is not None:
        result_payload = json.loads(row["result_json"])
    return {
        "approval_id": str(row["approval_id"]),
        "task_id": row["task_id"],
        "action_hash": str(row["action_hash"]),
        "risk": str(row["risk"]),
        "decision": str(row["decision"]),
        "actor": str(row["actor"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "timestamp": float(row["updated_at"]),
        "expires_at": float(row["expires_at"]),
        "consumed_at": row["consumed_at"],
        "nonce": str(row["nonce"]),
        "signature": str(row["signature"]),
        "source": str(row["source"]),
        "result": result_payload,
    }


def row_to_decision(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "decision_id": str(row["decision_id"]),
        "approval_id": str(row["approval_id"]),
        "task_id": row["task_id"],
        "action_hash": str(row["action_hash"]),
        "decision": str(row["decision"]),
        "actor": str(row["actor"]),
        "ts": float(row["ts"]),
        "reason": str(row["reason"]),
    }


class ApprovalRecords:
    """Mixin: approval and decision-log reads and writes."""

    _row_to_approval = staticmethod(row_to_approval)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        if not isinstance(approval_id, str) or not approval_id:
            return None
        row = self._query_one(
            "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
        )
        return row_to_approval(row) if row is not None else None

    def approvals(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id is None:
            rows = self._query("SELECT * FROM approvals ORDER BY rowid")
        else:
            rows = self._query(
                "SELECT * FROM approvals WHERE task_id = ? ORDER BY rowid",
                (task_id,),
            )
        return [row_to_approval(row) for row in rows]

    def pending_approvals(self) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT * FROM approvals WHERE decision = 'approved' "
            "AND consumed_at IS NULL ORDER BY rowid"
        )
        return [row_to_approval(row) for row in rows]

    def record_decision(
        self,
        approval_id: str,
        *,
        task_id: str | None,
        action_hash: str,
        decision: str,
        actor: str,
        ts: float | None = None,
        risk: str = "",
        expires_at: float = 0.0,
        nonce: str = "",
        signature: str = "",
        source: str = "human",
        result: Mapping[str, Any] | None = None,
        decision_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Persist an approval decision idempotently keyed by ``approval_id``.

        Replaying the same decision and action hash returns the stored result
        unchanged and writes no duplicate row. A different action hash raises
        :class:`ApprovalActionMismatchError`; a different decision or actor for
        the same approval id raises :class:`ApprovalConflictError`.
        """
        if not isinstance(approval_id, str) or not approval_id.strip() \
                or len(approval_id) > MAX_APPROVAL_ID_CHARS:
            raise ValueError(f"approval_id must be 1..{MAX_APPROVAL_ID_CHARS} chars")
        approval_id = approval_id.strip()
        if not isinstance(action_hash, str) or not action_hash.strip():
            raise ValueError("action_hash is required")
        if not isinstance(decision, str) or not decision.strip():
            raise ValueError("decision is required")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("actor is required")
        if result is None:
            result = {}
        if not isinstance(result, Mapping):
            raise ValueError("result must be a mapping")
        timestamp = round(float(ts if ts is not None else self._clock()), 3)
        result_payload = dict(result)
        result_json = json.dumps(result_payload, sort_keys=True, ensure_ascii=True)
        log_id = decision_id or f"{approval_id}:{decision}"

        def operation(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            existing = fetch_one(
                conn, "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            )
            if existing is not None:
                if str(existing["action_hash"]) != action_hash:
                    raise ApprovalActionMismatchError("action mismatch")
                if str(existing["decision"]) != decision \
                        or str(existing["actor"]) != actor:
                    raise ApprovalConflictError("approval already decided")
                stored = existing["result_json"]
                if stored is not None:
                    return json.loads(stored), False
                return row_to_approval(existing)["result"] or {}, False
            execute(
                conn,
                "INSERT INTO approvals (approval_id, task_id, action_hash, risk, "
                "decision, actor, created_at, updated_at, expires_at, consumed_at, "
                "nonce, signature, source, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (
                    approval_id, task_id, action_hash, str(risk or ""), decision,
                    actor, timestamp, timestamp, float(expires_at or 0.0),
                    str(nonce or ""), str(signature or ""), str(source or "human"),
                    result_json,
                ),
            )
            execute(
                conn,
                "INSERT OR IGNORE INTO approval_decisions (decision_id, approval_id, "
                "task_id, action_hash, decision, actor, ts, reason, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)",
                (log_id, approval_id, task_id, action_hash, decision, actor,
                 timestamp, result_json),
            )
            return result_payload, True

        return self._run_write(operation)

    def record_decision_log(
        self,
        decision_id: str,
        approval_id: str,
        *,
        task_id: str | None,
        action_hash: str,
        decision: str,
        actor: str,
        ts: float | None = None,
        reason: str = "",
        result: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append a decision audit row idempotently keyed by ``decision_id``."""
        if not isinstance(decision_id, str) or not decision_id.strip():
            raise ValueError("decision_id is required")
        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("approval_id is required")
        timestamp = round(float(ts if ts is not None else self._clock()), 3)
        result_json = (json.dumps(dict(result), sort_keys=True, ensure_ascii=True)
                       if result is not None else None)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = fetch_one(
                conn,
                "SELECT * FROM approval_decisions WHERE decision_id = ?",
                (decision_id,),
            )
            if existing is not None:
                if str(existing["action_hash"]) != action_hash \
                        or str(existing["decision"]) != decision:
                    raise ApprovalConflictError("decision_id conflict")
                return row_to_decision(existing)
            execute(
                conn,
                "INSERT INTO approval_decisions (decision_id, approval_id, task_id, "
                "action_hash, decision, actor, ts, reason, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (decision_id, approval_id, task_id, action_hash, decision, actor,
                 timestamp, str(reason or ""), result_json),
            )
            return {
                "decision_id": decision_id,
                "approval_id": approval_id,
                "task_id": task_id,
                "action_hash": action_hash,
                "decision": decision,
                "actor": actor,
                "ts": timestamp,
                "reason": str(reason or ""),
            }

        return self._run_write(operation)

    def decision_log(
        self, approval_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if approval_id is None:
            rows = self._query("SELECT * FROM approval_decisions ORDER BY rowid")
        else:
            rows = self._query(
                "SELECT * FROM approval_decisions WHERE approval_id = ? "
                "ORDER BY rowid",
                (approval_id,),
            )
        return [row_to_decision(row) for row in rows]

    def consume_approval(
        self,
        approval_id: str,
        action_hash: str,
        *,
        actor: str = "system",
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Burn an approved token once, bound to the exact action hash."""
        timestamp = round(float(ts if ts is not None else self._clock()), 3)

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            row = fetch_one(
                conn, "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            )
            if row is None:
                return {"status": "unknown", "reason": "unknown approval id"}
            if row["consumed_at"] is not None:
                return {"status": "already_used", "reason": "already used"}
            if str(row["decision"]) != "approved":
                return {"status": "denied", "reason": "approval was denied"}
            if str(row["action_hash"]) != action_hash:
                return {"status": "action_mismatch", "reason": "action mismatch"}
            if timestamp > float(row["expires_at"]):
                return {"status": "expired", "reason": "expired"}
            burned = execute_rowcount(
                conn,
                "UPDATE approvals SET consumed_at = ?, updated_at = ? "
                "WHERE approval_id = ? AND consumed_at IS NULL",
                (timestamp, timestamp, approval_id),
            )
            if burned != 1:
                return {"status": "already_used", "reason": "already used"}
            execute(
                conn,
                "INSERT OR IGNORE INTO approval_decisions (decision_id, approval_id, "
                "task_id, action_hash, decision, actor, ts, reason, result_json) "
                "VALUES (?, ?, ?, ?, 'consumed', ?, ?, '', NULL)",
                (
                    f"{approval_id}:consumed", approval_id, row["task_id"],
                    action_hash, str(actor or "system"), timestamp,
                ),
            )
            return {
                "status": "ok",
                "approval_id": approval_id,
                "action_hash": action_hash,
                "consumed_at": timestamp,
            }

        return self._run_write(operation)


__all__ = ["ApprovalRecords", "row_to_approval", "row_to_decision"]
