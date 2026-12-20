"""Unified browser + desktop + terminal tool registry with capability discovery.

One registry names every computer-use tool Savvy can expose, independent of
which backend is wired. A tool spec carries its domain (``browser``,
``desktop``, ``terminal``), its NOCA-compatible service/method/path triple,
whether it mutates state and whether it needs a fresh ``state_id``. Binding a
handler makes the tool *available*; an unbound tool is honestly reported as
unavailable instead of failing later at call time.

``call`` runs the same safety ladder as the rest of Savvy: classify with the
gate (BLOCK refuses), require approval for mutating/CONFIRM tools, default to
dry-run (handler not invoked), and fail closed on a missing handler. Optional
receipts record only fixed metadata and hashes -- never arguments or results.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from .gate import Action, GateDecision, classify
from .noca_controllers import validate_method, validate_path
from .receipts import ReceiptLog

DOMAINS = ("browser", "desktop", "terminal")
DOMAIN_SERVICE = {"browser": "browser", "desktop": "computer", "terminal": "terminal"}


class UnknownTool(KeyError):
    """No tool with this name is registered."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    domain: str
    method: str
    path: str
    description: str = ""
    mutating: bool = False
    available: bool = True
    requires_state_id: bool = False
    handler: Callable[[Mapping[str, Any]], Any] | None = field(
        default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("tool name must be a non-empty string")
        if self.domain not in DOMAINS:
            raise ValueError(f"domain must be one of {DOMAINS}, got {self.domain!r}")
        object.__setattr__(self, "method", validate_method(self.method))
        validate_path(self.path)
        if not isinstance(self.mutating, bool) or not isinstance(self.available, bool):
            raise ValueError("mutating and available must be bools")
        if self.handler is not None and not callable(self.handler):
            raise TypeError("handler must be callable")

    @property
    def service(self) -> str:
        return DOMAIN_SERVICE[self.domain]

    @property
    def usable(self) -> bool:
        return bool(self.available and self.handler is not None)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "domain": self.domain,
            "service": self.service,
            "method": self.method,
            "path": self.path,
            "mutating": self.mutating,
            "available": self.usable,
            "requires_state_id": self.requires_state_id,
            "description": self.description,
        }

    def noca_tool(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "service": self.service,
            "method": self.method,
            "path": self.path,
            "mutating": self.mutating,
            "available": self.usable,
            "description": self.description,
        }


@dataclass
class ToolCallResult:
    status: str  # executed | dry_run | needs_approval | blocked | unavailable
    tool: str
    reason: str = ""
    reason_code: str = ""
    result: Any = None
    receipt_hash: str = ""


def builtin_specs() -> tuple[ToolSpec, ...]:
    """Canonical computer-use tools across all three domains (unbound)."""
    return (
        ToolSpec("browser.navigate", "browser", "POST", "/v1/browser/navigate",
                 "Navigate the browser to a URL", mutating=True),
        ToolSpec("browser.read", "browser", "GET", "/v1/browser/page",
                 "Read the current page (url/title/dom summary)"),
        ToolSpec("browser.click", "browser", "POST", "/v1/browser/click",
                 "Click an element by selector or ref", mutating=True),
        ToolSpec("desktop.state", "desktop", "GET", "/v1/computer/state",
                 "Capture a screen state and state_id"),
        ToolSpec("desktop.screenshot", "desktop", "GET", "/v1/computer/screen",
                 "Capture a screenshot"),
        ToolSpec("desktop.click", "desktop", "POST", "/v1/computer/click",
                 "Click at screen coordinates", mutating=True, requires_state_id=True),
        ToolSpec("desktop.type", "desktop", "POST", "/v1/computer/type",
                 "Type text at the focused control", mutating=True, requires_state_id=True),
        ToolSpec("desktop.key", "desktop", "POST", "/v1/computer/key",
                 "Press a key or chord", mutating=True, requires_state_id=True),
        ToolSpec("terminal.exec", "terminal", "POST", "/v1/terminal/exec",
                 "Run a shell command in the target terminal", mutating=True),
        ToolSpec("terminal.output", "terminal", "GET", "/v1/terminal/output",
                 "Read the last command output"),
    )


class ToolRegistry:
    """Registry of tool specs with capability discovery and gated calls."""

    def __init__(self, receipts: ReceiptLog | None = None) -> None:
        self.receipts = receipts
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if not isinstance(spec, ToolSpec):
            raise TypeError("spec must be a ToolSpec")
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} is already registered")
        self._tools[spec.name] = spec
        return spec

    def bind(self, name: str, handler: Callable[[Mapping[str, Any]], Any]) -> ToolSpec:
        """Attach a backend handler, making the tool available for dispatch."""
        spec = self._get(name)
        if not callable(handler):
            raise TypeError("handler must be callable")
        bound = replace(spec, handler=handler)
        self._tools[name] = bound
        return bound

    def _get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise UnknownTool(f"no tool named {name!r}") from None

    def get(self, name: str) -> ToolSpec:
        return self._get(name)

    def specs(self, domain: str | None = None) -> tuple[ToolSpec, ...]:
        if domain is not None and domain not in DOMAINS:
            raise ValueError(f"domain must be one of {DOMAINS}, got {domain!r}")
        return tuple(
            spec for spec in self._tools.values()
            if domain is None or spec.domain == domain)

    def discover(self, domain: str | None = None) -> list[dict[str, Any]]:
        """Public capability discovery: every tool with honest availability."""
        return [spec.describe() for spec in self.specs(domain)]

    def capabilities(self) -> dict[str, Any]:
        summary: dict[str, dict[str, int]] = {}
        for domain in DOMAINS:
            specs = self.specs(domain)
            summary[domain] = {
                "total": len(specs),
                "available": sum(1 for spec in specs if spec.usable),
                "mutating": sum(1 for spec in specs if spec.mutating),
            }
        return {
            "domains": summary,
            "total": sum(item["total"] for item in summary.values()),
            "available": sum(item["available"] for item in summary.values()),
        }

    def noca_catalog(self) -> dict[str, Any]:
        """The registry as a NOCA v2 tools payload."""
        return {"version": 2,
                "tools": [spec.noca_tool() for spec in self._tools.values()]}

    def call(self, name: str, args: Mapping[str, Any] | None = None, *,
             approved: bool = False, dry_run: bool = True) -> ToolCallResult:
        """Gate, availability-check, then (live only) invoke the handler."""
        spec = self._get(name)
        if args is not None and not isinstance(args, Mapping):
            return self._finish(spec, "blocked", "args must be a mapping",
                                "invalid_args", None)
        payload = dict(args or {})
        if not spec.usable:
            return self._finish(spec, "unavailable", "no backend handler bound",
                                "unavailable", None)
        action = Action(kind="api", text=f"{spec.method} {spec.path}",
                        target=spec.domain)
        _, decision, gate_reason = classify(action)
        if decision is GateDecision.BLOCK:
            return self._finish(spec, "blocked", gate_reason, "gate_block", None)
        if (spec.mutating or decision is GateDecision.CONFIRM) and not approved:
            return self._finish(
                spec, "needs_approval",
                "mutating tool: pass approved=True after the gate",
                "approval_required", None)
        if dry_run:
            return self._finish(spec, "dry_run", "dry-run: handler not invoked",
                                "dry_run", None)
        try:
            result = spec.handler(payload)
        except Exception as exc:  # fail closed: a backend error is not a crash
            return self._finish(spec, "blocked",
                                f"handler error: {type(exc).__name__}",
                                "handler_error", None)
        return self._finish(spec, "executed", "dispatched", "dispatched", result)

    def _finish(self, spec: ToolSpec, status: str, reason: str,
                reason_code: str, result: Any) -> ToolCallResult:
        receipt_hash = ""
        if self.receipts is not None:
            digest = hashlib.sha256(
                json.dumps({"name": spec.name, "status": status},
                           sort_keys=True).encode("utf-8")).hexdigest()
            receipt_hash = self.receipts.append("tool_call", {
                "tool": spec.name,
                "domain": spec.domain,
                "method": spec.method,
                "path": spec.path,
                "mutating": spec.mutating,
                "status": status,
                "reason_code": reason_code,
                "call_sha256": digest,
            })["hash"]
        return ToolCallResult(status=status, tool=spec.name, reason=reason,
                              reason_code=reason_code, result=result,
                              receipt_hash=receipt_hash)
