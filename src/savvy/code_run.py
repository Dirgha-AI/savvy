"""Bind the code-mode runtime to a tool registry: gate, dry-run, receipts.

``savvy.code_mode`` runs a bounded script but deliberately knows nothing about
tools, gates or audit - it takes an injected ``call_tool`` and an injected
``check`` hook. Nothing in the product surfaces it, so the runtime was
reachable only from its own test. This module is that surface:

* the allowlist is derived from the registry, and only tools with a bound
  handler are allowlisted (an unbound tool cannot become a silent no-op);
* the gate hook re-classifies each call through ``gate.classify``; a mutating
  tool without explicit approval is refused *before* the call, and a
  ``BLOCK`` verdict is refused with ``gate_blocked``;
* dry-run stays the default: :class:`DryRunBackend` performs no action and says
  so in every result, so ``savvy code run`` proves a script without touching
  a host;
* every call is receipted through the registry (hashes only), and tool outputs
  cross the boundary through ``sanitize_event_data`` (redaction + truncation),
  so a screen read cannot smuggle an identifier or a secret into a report.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .code_mode import (DEFAULT_MAX_CALLS, DEFAULT_MAX_LOOP, DEFAULT_MAX_SCRIPT_BYTES,
                        DEFAULT_MAX_STEPS, run_script)
from .gate import Action, GateDecision, classify
from .noca_tasks import sanitize_event_data
from .tool_registry import ToolRegistry

# Code mode identifiers may not start with '_' or contain '.'.
_NON_IDENT = re.compile(r"[^0-9A-Za-z_]")


class CodeRunError(RuntimeError):
    """Raised for setup problems (no tools, unknown tool) before a run starts."""

    code = "code_run_error"


class NoToolsBound(CodeRunError):
    code = "no_bound_tools"


class UnknownToolName(CodeRunError):
    code = "unknown_tool"


@dataclass(frozen=True)
class CodeRunReport:
    """Outcome of one scripted run, safe to print or receipt."""

    status: str  # ok | blocked | error
    reason_code: str
    reason: str
    calls: tuple[str, ...] = ()
    steps: int = 0
    outputs: tuple[Any, ...] = ()
    receipt_hashes: tuple[str, ...] = ()
    dry_run: bool = True

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "calls": list(self.calls),
            "steps": self.steps,
            "outputs": list(self.outputs),
            "receipt_hashes": list(self.receipt_hashes),
            "dry_run": self.dry_run,
        }


class DryRunBackend:
    """Explicit no-op backend: proves script shape, performs nothing."""

    def __call__(self, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        return {"dry_run": True, "tool": name, "arg_names": sorted(args)}


class ScriptRunner:
    """Run code-mode scripts over a :class:`ToolRegistry` with the gate in front."""

    def __init__(self, registry: ToolRegistry, *,
                 approved: bool = False,
                 dry_run: bool = True,
                 receipts: Any | None = None) -> None:
        if not isinstance(registry, ToolRegistry):
            raise CodeRunError("registry must be a ToolRegistry")
        self.registry = registry
        self.approved = bool(approved)
        self.dry_run = bool(dry_run)
        self.receipts = receipts if receipts is not None else registry.receipts
        self._receipt_hashes: list[str] = []
        self._alias_to_name: dict[str, str] = {}

    # -- naming ------------------------------------------------------------
    # Code mode refuses attribute access, so a dotted registry name such as
    # ``browser.read`` must be called as a plain identifier (``browser_read``).
    @staticmethod
    def alias_for(name: str) -> str:
        alias = _NON_IDENT.sub("_", str(name)).lstrip("_")
        if not alias or alias[0].isdigit():
            alias = "t_" + alias
        return alias

    def _resolve(self, name: str) -> str:
        return self._alias_to_name.get(name, name)

    # -- allowlist ---------------------------------------------------------
    def allowed_tools(self) -> tuple[str, ...]:
        """Only tools a backend can actually dispatch are allowlisted."""
        return tuple(sorted(spec.name for spec in self.registry.specs() if spec.usable))

    def _spec(self, name: str):
        try:
            return self.registry.get(name)
        except KeyError:
            raise UnknownToolName(f"no tool named {name!r}") from None

    # -- gate hook ---------------------------------------------------------
    def check(self, name: str, args: Mapping[str, Any]) -> tuple[bool, str]:
        spec = self._spec(self._resolve(name))
        _, decision, reason = classify(
            Action(kind="api", text=f"{spec.method} {spec.path}", target=spec.domain))
        if decision is GateDecision.BLOCK:
            return False, f"gate_blocked: {reason}"
        if (spec.mutating or decision is GateDecision.CONFIRM) and not self.approved:
            return False, "approval_required: mutating tool needs approved=True"
        return True, ""

    # -- dispatch ----------------------------------------------------------
    def _call(self, name: str, args: Mapping[str, Any]) -> Any:
        result = self.registry.call(self._resolve(name), args, approved=self.approved,
                                    dry_run=self.dry_run)
        if self.receipts is not None and result.receipt_hash:
            # The registry hashes and logs the call; keep the handle for the report.
            self._receipt_hashes.append(result.receipt_hash)
        if result.status not in ("executed", "dry_run"):
            raise RuntimeError(f"{result.status}: {result.reason_code}")
        # Sanitize the payload at the boundary: mappings keep their own keys so
        # response bodies are dropped, not nested one level down where the
        # redaction would miss them.
        if isinstance(result.result, Mapping):
            return sanitize_event_data(result.result)
        return sanitize_event_data({"output": result.result})["output"]

    def run(self, script: str, *, tools: Iterable[str] | None = None,
            max_steps: int = DEFAULT_MAX_STEPS,
            max_calls: int = DEFAULT_MAX_CALLS,
            max_loop: int = DEFAULT_MAX_LOOP,
            max_script_bytes: int = DEFAULT_MAX_SCRIPT_BYTES) -> CodeRunReport:
        available = self.allowed_tools()
        if not available:
            raise NoToolsBound("no tool has a bound handler; bind one or use a dry-run backend")
        allow = available if tools is None else tuple(str(name) for name in tools)
        for name in allow:
            self._spec(name)  # unknown names fail here, not mid-script
        self._alias_to_name = {self.alias_for(name): name for name in allow}
        self._receipt_hashes = []
        result = run_script(script, self._call, self._alias_to_name,
                            check=self.check,
                            max_steps=max_steps, max_calls=max_calls,
                            max_loop=max_loop, max_script_bytes=max_script_bytes)
        return CodeRunReport(
            status=result.status,
            reason_code=result.reason_code,
            reason=result.reason,
            calls=tuple(self._resolve(call) for call in result.calls),
            steps=result.steps,
            outputs=tuple(result.outputs),
            receipt_hashes=tuple(self._receipt_hashes),
            dry_run=self.dry_run,
        )


def bind_dry_run(registry: ToolRegistry, names: Iterable[str]) -> tuple[str, ...]:
    """Bind the explicit dry-run backend to ``names``; return what got bound.

    Used by the CLI so ``savvy code run`` exercises a script end to end while
    every tool result states ``dry_run: true``. Unknown names raise.
    """
    backend = DryRunBackend()
    bound: list[str] = []
    for name in names:
        spec = registry.get(name)  # UnknownTool propagates: fail closed
        registry.bind(name, lambda payload, _n=spec.name: backend(_n, payload))
        bound.append(spec.name)
    return tuple(bound)
