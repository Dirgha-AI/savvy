"""Client for the Dirgha approval centre (dirgha.approval-record/v1).

Savvy's in-process ``ApprovalAuthority`` (approval.py) stays the standalone
path: it needs no other product installed. When a ``dirgha`` binary is
available (``DIRGHA_BIN`` or on ``PATH``) the durable approval queue is the
Dirgha one, spoken to over its documented JSON CLI contract:

    dirgha approvals list [--status=...] --json   -> {ok: true, approvals: [...]}
    dirgha approvals show <id> --json              -> {ok: true, approval: {...}}
    dirgha approvals request ... --json            -> {ok: true, approval: {...}}
    dirgha approvals approve|deny|cancel <id> --json
    dirgha approvals verify --json

Every record returned is validated against the vendored
``approval-record.schema.json`` (owner: Dirgha-AI/dirgha), so a shape drift in
either product fails closed here. Argv only, never a shell.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .gate import Action

APPROVAL_RECORD_SCHEMA = "dirgha.approval-record/v1"
APPROVAL_RECORD_SCHEMA_FILE = "src/savvy/approval-record.schema.json"
DEFAULT_TIMEOUT_S = 30.0


class ApprovalClientError(RuntimeError):
    """The Dirgha approval centre could not be reached or returned bad data."""

    def __init__(self, message: str, code: str = "approval_client_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RequestSpec:
    """What savvy wants approved, expressed in the shared record fields."""

    workspace_id: str
    summary: str
    target: str
    requester_id: str = "savvy"
    kind: str = "tool_action"
    risk_level: str = "medium"
    ttl_seconds: int = 300
    input_json: str | None = None

    @classmethod
    def from_action(cls, action: Action, *, workspace_id: str, target: str, summary: str | None = None) -> "RequestSpec":
        text = summary or f"{action.kind}: {getattr(action, 'text', '') or getattr(action, 'target', '')}"
        return cls(workspace_id=workspace_id, summary=text[:200], target=target,
                   input_json=json.dumps({"kind": action.kind, "text": getattr(action, "text", None)},
                                         sort_keys=True))


def find_dirgha_binary(env: dict[str, str] | None = None) -> str | None:
    """``DIRGHA_BIN`` when set and executable, else ``dirgha`` on PATH."""
    environ = env if env is not None else os.environ
    explicit = environ.get("DIRGHA_BIN", "").strip()
    if explicit:
        return explicit if os.path.isfile(explicit) and os.access(explicit, os.X_OK) else None
    path = environ.get("PATH")
    if path is None:
        path = os.environ.get("PATH")
    if not path:
        return None
    return shutil.which("dirgha", path=path)


_SCHEMA: dict[str, Any] | None = None


class _RefUnsupported(RuntimeError):
    pass


def approval_record_schema() -> dict[str, Any]:
    """The vendored dirgha.approval-record/v1 schema (read once)."""
    global _SCHEMA
    if _SCHEMA is None:
        path = Path(__file__).with_name("approval-record.schema.json")
        _SCHEMA = json.loads(path.read_text(encoding="utf-8"))
    return _SCHEMA


def _type_ok(value: object, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    return True


def _matches(value: object, schema: dict[str, Any], path: str) -> list[str]:
    """Enforce the JSON-schema subset the approval-record contract uses."""
    if not isinstance(schema, dict):
        return []
    problems: list[str] = []
    if "const" in schema and value != schema["const"]:
        problems.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: must be one of {schema['enum']}")
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, kind) for kind in kinds):
            problems.append(f"{path}: must be {kinds}")
            return problems
    if "pattern" in schema and isinstance(value, str) and not re.search(schema["pattern"], value):
        problems.append(f"{path}: does not match {schema['pattern']}")
    if "oneOf" in schema:
        matches = sum(1 for option in schema["oneOf"] if not _matches(value, option, path))
        if matches != 1:
            problems.append(f"{path}: must match exactly one variant (matched {matches})")
    if isinstance(value, dict):
        for field in schema.get("required", []):
            if field not in value:
                problems.append(f"{path}.{field} is required")
        for field, sub in (schema.get("properties") or {}).items():
            if field in value:
                problems.extend(_matches(value[field], sub, f"{path}.{field}"))
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            problems.extend(_matches(item, schema["items"], f"{path}[{index}]"))
    return problems


def _is_record(value: object) -> list[str]:
    """Validate a record against the vendored dirgha.approval-record/v1 schema."""
    return _matches(value, approval_record_schema(), "approval")


class DirghaApprovalClient:
    """Thin, fail-closed client over ``dirgha approvals ... --json``."""

    def __init__(self, binary: str | None = None, *, timeout_s: float = DEFAULT_TIMEOUT_S,
                 env: dict[str, str] | None = None) -> None:
        self.binary = binary or find_dirgha_binary(env)
        if not self.binary:
            raise ApprovalClientError("no dirgha binary (set DIRGHA_BIN or install dirgha)",
                                      "approval_client_unavailable")
        self.timeout_s = timeout_s
        self.env = dict(env if env is not None else os.environ)

    def _run(self, args: Sequence[str]) -> dict[str, Any]:
        argv = [self.binary, "approvals", *args, "--json"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout_s,
                                  env=self.env, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ApprovalClientError(f"cannot run dirgha approvals: {exc}") from exc
        try:
            payload = json.loads(proc.stdout or "{}")
        except ValueError as exc:
            raise ApprovalClientError(f"dirgha approvals returned non-JSON output: {exc}",
                                      "approval_client_bad_output") from exc
        if not isinstance(payload, dict):
            raise ApprovalClientError("dirgha approvals returned a non-object JSON payload",
                                      "approval_client_bad_output")
        if proc.returncode != 0 or not payload.get("ok"):
            error = payload.get("error") or {}
            raise ApprovalClientError(error.get("message") or f"dirgha approvals exited {proc.returncode}",
                                      error.get("code") or "approval_client_failed")
        return payload

    def _checked(self, record: object) -> dict[str, Any]:
        problems = _is_record(record)
        if problems:
            raise ApprovalClientError(f"approval record is not {APPROVAL_RECORD_SCHEMA}: {problems[0]}",
                                      "approval_record_invalid")
        return record  # type: ignore[return-value]

    def list(self, **filters: str) -> list[dict[str, Any]]:
        args = ["list"]
        for key, value in filters.items():
            args.append(f"--{key.replace('_', '-')}={value}")
        payload = self._run(args)
        rows = payload.get("approvals")
        if not isinstance(rows, list):
            raise ApprovalClientError("dirgha approvals list returned no approvals array",
                                      "approval_client_bad_output")
        return [self._checked(row) for row in rows]

    def show(self, approval_id: str) -> dict[str, Any]:
        return self._checked(self._run(["show", approval_id]).get("approval"))

    def request(self, spec: RequestSpec, action: Action) -> dict[str, Any]:
        args = ["request", f"--kind={spec.kind}", "--tool=savvy",
                f"--action={getattr(action, 'kind', 'action')}", f"--target={spec.target}",
                f"--summary={spec.summary}", f"--workspace={spec.workspace_id}",
                f"--requester={spec.requester_id}", f"--risk={spec.risk_level}",
                f"--ttl={spec.ttl_seconds}"]
        if spec.input_json:
            args.append(f"--input={spec.input_json}")
        return self._checked(self._run(args).get("approval"))

    def decide(self, approval_id: str, verdict: str, *, reason: str | None = None) -> dict[str, Any]:
        if verdict not in ("approve", "deny", "cancel"):
            raise ApprovalClientError(f"unknown verdict {verdict!r}", "approval_client_bad_input")
        args = [verdict, approval_id]
        if reason:
            args.append(f"--reason={reason}")
        return self._checked(self._run(args).get("approval"))


def approval_authority(*, binary: str | None = None, env: dict[str, str] | None = None) -> DirghaApprovalClient | None:
    """The Dirgha approval centre when one is installed, else None (standalone HMAC path)."""
    try:
        return DirghaApprovalClient(binary, env=env)
    except ApprovalClientError:
        return None
