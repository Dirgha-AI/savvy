"""Browser executor plug: CDP actions, a11y-id fast path, artifacts and replay.

``BrowserExecutor`` turns structured browser steps into CDP calls through an
injectable transport (``CdpTransport`` in production, a fake CDP server or
object in tests). Every step passes the safety gate first: ``BLOCK`` never
touches the transport, ``CONFIRM`` needs an ``Approval``, and the default mode
is ``DRY_RUN`` so nothing is dispatched unless the caller selects a live mode.

Perception uses the accessibility tree fast path: ``a11y_snapshot`` returns a
numbered element table (``ref`` 1..N) with deterministic ids derived from role
and name. Recorded actions cite those ids and labels; replay resolves them
against a fresh snapshot and never sends a CSS or XPath selector.

Screenshots and accessibility snapshots are stored as content-addressed
artifacts (SHA-256 + path). Receipts hold hashes, fixed reason codes and
artifact references only: raw action text, targets and exception messages
never enter the receipt chain.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .browser_a11y import (
    AmbiguousTarget,
    TargetNotFound,
    TargetResolutionError,
    number_elements,
    resolve_element,
    snapshot_contains,
)
from .action_receipts import ActionReceiptLog
from .approval_gate import approval_granted
from .browser_device import Approval
from .egress import EgressDecision, EgressGuard
from .egress_navigation import NavigationEgress
from .gate import Action, ActuationMode, GateDecision, classify, mode_allows
from .receipts import ReceiptLog, timing_payload

__all__ = [
    "Artifact",
    "ArtifactStore",
    "BrowserExecOutcome",
    "BrowserExecutor",
    "BrowserReplay",
    "BrowserReplayResult",
    "BrowserTransport",
    "load_plan",
]

_LIVE_MODES = frozenset({ActuationMode.BACKGROUND, ActuationMode.DRIVE})
_TARGET_KINDS = frozenset({"click", "type", "select", "upload"})
_SUPPORTED_KINDS = frozenset({
    "navigate", "click", "type", "select", "scroll", "screenshot",
    "upload", "snapshot", "frame",
})
_ALIASES = {
    "tap": "click",
    "fill": "type",
    "read": "snapshot",
    "observe": "snapshot",
}
_SELECTOR_KEYS = frozenset({
    "selector", "css", "css_selector", "xpath", "query_selector", "queryselector",
})
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class BrowserTransport(Protocol):
    """Pluggable browser transport: one ``call(method, params) -> dict``."""

    def call(self, method: str, params: dict) -> dict:
        ...


@dataclass(frozen=True)
class Artifact:
    """One stored artifact: content hash, path and size."""

    kind: str
    name: str
    path: str
    relative_path: str
    sha256: str
    size: int

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "name": self.name,
            "path": self.path,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "size": self.size,
        }


def _safe_name(name: str, default: str = "artifact") -> str:
    text = _SAFE_NAME.sub("-", str(name or "")).strip("-._")
    return text[:80] or default


class ArtifactStore:
    """Content-addressed artifact store rooted at a directory."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def save_bytes(self, kind: str, name: str, data: bytes,
                   ext: str | None = None) -> Artifact:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"artifact data must be bytes, got {type(data).__name__}")
        raw = bytes(data)
        digest = hashlib.sha256(raw).hexdigest()
        safe_kind = _safe_name(kind, "artifacts")
        safe_name = _safe_name(name)
        suffix = "." + ext.lstrip(".") if ext else ""
        relative = Path(safe_kind) / f"{digest[:16]}{suffix.lower()}"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(raw)
        return Artifact(
            kind=safe_kind,
            name=safe_name,
            path=str(path),
            relative_path=relative.as_posix(),
            sha256=digest,
            size=len(raw),
        )

    def save_json(self, kind: str, name: str, payload: Any) -> Artifact:
        data = (json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True) + "\n").encode("utf-8")
        return self.save_bytes(kind, name, data, ext="json")


@dataclass(frozen=True)
class BrowserExecOutcome:
    """Result of one browser step; ``calls`` is what ran or was planned."""

    status: str  # executed | dry_run | needs_approval | blocked | error
    kind: str
    reason: str = ""
    result: Any = None
    calls: tuple[tuple[str, dict], ...] = ()
    artifact: Artifact | None = None
    artifacts: tuple[Artifact, ...] = ()
    receipt_hash: str = ""
    a11y_id: str = ""


def _find_selector_key(node: Any) -> str | None:
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and key.strip().casefold() in _SELECTOR_KEYS:
                return key
            hit = _find_selector_key(value)
            if hit is not None:
                return hit
    elif isinstance(node, list):
        for item in node:
            hit = _find_selector_key(item)
            if hit is not None:
                return hit
    return None


def _normalize_kind(kind: Any) -> str:
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("browser step needs a non-empty string kind")
    normalized = kind.strip().lower()
    return _ALIASES.get(normalized, normalized)


def _has_target(step: dict) -> bool:
    if isinstance(step.get("ref"), int) and not isinstance(step.get("ref"), bool):
        return True
    for key in ("a11y_id", "label", "name"):
        value = step.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _validate_target(step: dict) -> None:
    if "ref" in step and step.get("ref") is not None:
        ref = step.get("ref")
        if isinstance(ref, bool) or not isinstance(ref, int) or ref < 1:
            raise ValueError(f"ref must be an integer >= 1, got {ref!r}")
    for key in ("a11y_id", "label", "name", "role"):
        if key in step and step[key] is not None and not isinstance(step[key], str):
            raise ValueError(f"{key} must be a string")
    if not _has_target(step):
        raise ValueError("step needs a ref, a11y_id or label")


def _upload_files(step: dict) -> list[str]:
    files = step.get("files")
    if files is None and "path" in step:
        files = [step.get("path")]
    if isinstance(files, str):
        files = [files]
    if (not isinstance(files, list) or not files
            or not all(isinstance(item, str) and item.strip() for item in files)):
        raise ValueError("upload needs a non-empty 'path' or 'files' list of strings")
    return list(files)


def _validate_step(step: Any) -> tuple[str, dict]:
    """Validate a structured browser step; return (normalized kind, copy)."""
    if not isinstance(step, dict):
        raise ValueError("browser step must be an object")
    bad = _find_selector_key(step)
    if bad is not None:
        raise ValueError(
            f"selector-free browser action required: selector key {bad!r} is not allowed")
    kind = _normalize_kind(step.get("kind"))
    if kind not in _SUPPORTED_KINDS:
        raise ValueError(f"unsupported browser action kind {kind!r}")
    clean = dict(step)
    clean["kind"] = kind
    if kind == "navigate":
        url = clean.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("navigate needs a non-empty 'url' string")
        scheme = urllib.parse.urlsplit(url.strip()).scheme.lower()
        if scheme not in ("http", "https", "about", "data"):
            raise ValueError(
                f"unsupported URL scheme {scheme!r}; use http, https, about or data")
        clean["url"] = url.strip()
    elif kind == "click":
        _validate_target(clean)
    elif kind == "type":
        _validate_target(clean)
        if "text" not in clean or not isinstance(clean.get("text"), str):
            raise ValueError("type needs a string 'text' field")
    elif kind == "select":
        _validate_target(clean)
        if "value" not in clean or not isinstance(clean.get("value"), str):
            raise ValueError("select needs a string 'value' field")
    elif kind == "upload":
        _validate_target(clean)
        clean["files"] = _upload_files(clean)
    elif kind == "scroll":
        for key in ("dx", "dy"):
            if key in clean and clean[key] is not None:
                value = clean[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{key} must be a number, got {value!r}")
                if abs(value) > 1_000_000:
                    raise ValueError(f"{key} is out of bounds")
    elif kind == "frame":
        if clean.get("top") is True:
            clean = {"kind": "frame", "top": True}
        else:
            index = clean.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                raise ValueError("frame needs a non-negative integer 'index' or top=true")
            clean = {"kind": "frame", "index": index}
    elif kind == "screenshot":
        fmt = clean.get("format", "png")
        if not isinstance(fmt, str) or fmt.lower() not in ("png", "jpeg", "jpg"):
            raise ValueError(f"unsupported screenshot format {fmt!r}")
        if "name" in clean and clean["name"] is not None and not isinstance(clean["name"], str):
            raise ValueError("screenshot name must be a string")
    return kind, clean


def _gate_action(kind: str, step: dict) -> Action:
    if kind == "click":
        label = step.get("label") or step.get("name") or ""
        return Action(kind="click", text=str(label), target="element")
    if kind == "type":
        return Action(kind="type", text=str(step.get("text", "")), target="element")
    if kind == "select":
        return Action(kind="type", text=str(step.get("value", "")), target="element")
    if kind == "upload":
        first = _upload_files(step)[0]
        return Action(kind="type", text=f"upload {os.path.basename(first)}",
                      target="element")
    if kind == "navigate":
        return Action(kind="navigate", text="", target="")
    if kind == "scroll":
        return Action(kind="scroll", text="", target="")
    return Action(kind="read", text="", target="")


def _planned_call(kind: str, step: dict) -> tuple[str, dict]:
    if kind == "navigate":
        return "navigate", {"url": step["url"]}
    if kind == "snapshot":
        return "a11y_snapshot", {}
    if kind == "frame":
        if step.get("top") is True:
            return "frame", {"top": True}
        return "frame", {"index": int(step["index"])}
    if kind == "screenshot":
        return "screenshot", {"format": step.get("format", "png")}
    if kind == "scroll":
        return "scroll", {"dx": int(step.get("dx", 0) or 0),
                          "dy": int(step.get("dy", 0) or 0)}
    if kind == "click":
        return "click", {"a11y_id": step.get("a11y_id", ""),
                         "label": step.get("label", ""), "ref": step.get("ref")}
    if kind == "type":
        return "fill", {"a11y_id": step.get("a11y_id", ""),
                        "label": step.get("label", ""), "text": step.get("text", "")}
    if kind == "select":
        return "select", {"a11y_id": step.get("a11y_id", ""),
                          "label": step.get("label", ""), "value": step.get("value", "")}
    return "upload", {"a11y_id": step.get("a11y_id", ""),
                      "label": step.get("label", ""), "files": list(step["files"])}


def _sha_json(obj: Any) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, default=str).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class BrowserExecutor:
    """Gate-first browser executor over an injected transport (dry-run default)."""

    def __init__(self, transport: BrowserTransport | None = None,
                 artifacts: ArtifactStore | str | Path | None = None,
                 receipts: ReceiptLog | None = None,
                 mode: ActuationMode = ActuationMode.DRY_RUN,
                 approval: Approval | None = None,
                 snapshot_artifacts: bool = True,
                 egress: EgressGuard | None = None,
                 action_receipts: ActionReceiptLog | None = None) -> None:
        self.transport = transport
        if artifacts is None:
            artifacts = ArtifactStore(tempfile.mkdtemp(prefix="savvy-browser-artifacts-"))
        elif not isinstance(artifacts, ArtifactStore):
            artifacts = ArtifactStore(artifacts)
        self.artifacts = artifacts
        self.receipts = receipts
        self.mode = ActuationMode(mode)
        self.approval = approval
        self.snapshot_artifacts = bool(snapshot_artifacts)
        # Per-session egress policy. ``None`` keeps the pre-guard behaviour
        # exactly: no resolution, no allowlist, nothing refused.
        self.egress = egress
        # Optional signed action chain: one signature per step, so an auditor
        # holding only the public key can check what happened without trusting
        # this process.
        self.action_receipts = action_receipts
        self._navigation = NavigationEgress(egress) if egress is not None else None
        self.planned: list[tuple[str, dict]] = []
        self.history: list[BrowserExecOutcome] = []
        self._elements: list[dict] = []
        self._step = 0
        self._closed = False

    @property
    def is_live(self) -> bool:
        return self.mode in _LIVE_MODES

    # -- public API ---------------------------------------------------------
    def act(self, step: dict, approval: Approval | None = None) -> BrowserExecOutcome:
        """Gate, plan or perform one browser step; failures become outcomes."""
        if not isinstance(step, dict):
            return self._finish("blocked", "", reason="browser step must be an object",
                                receipt_reason="invalid_step")
        raw_kind = step.get("kind", "")
        try:
            kind, clean = _validate_step(step)
        except ValueError as exc:
            return self._finish("blocked", str(raw_kind), reason=str(exc),
                                receipt_reason="invalid_step", step=step)
        gate_action = _gate_action(kind, clean)
        # The guard also inspects URL-shaped text a click/type carries; a
        # refused host becomes a hard block, an unlisted one an approval.
        _risk, decision, gate_reason = classify(gate_action, egress=self.egress)
        if kind == "navigate" and self._navigation is not None:
            # The navigate URL lives in the step, not in the gate action, so it
            # is decided here: the same rules, but named for the human.
            verdict = self._navigation.check(str(clean.get("url", "")))
            if verdict.decision is EgressDecision.BLOCKED:
                return self._finish("blocked", kind, reason=verdict.block_reason(),
                                    receipt_reason="egress_blocked", step=clean)
            if verdict.decision is EgressDecision.APPROVAL_REQUIRED:
                decision = GateDecision.CONFIRM
                gate_reason = verdict.approval_reason()
        if decision is GateDecision.BLOCK:
            return self._finish("blocked", kind, reason=gate_reason,
                                receipt_reason="gate_blocked", step=clean)
        effective = approval if approval is not None else self.approval
        approved = approval_granted(effective, gate_action)
        if decision is GateDecision.CONFIRM and not approved:
            return self._finish(
                "needs_approval", kind,
                reason=f"{gate_reason}; pass an Approval",
                receipt_reason="needs_approval", step=clean)
        if not mode_allows(self.mode, gate_action):
            return self._finish(
                "blocked", kind,
                reason=f"mode {self.mode.value} forbids {kind}",
                receipt_reason="mode_blocked", step=clean)
        if self.mode not in _LIVE_MODES:
            planned = _planned_call(kind, clean)
            self.planned.append(planned)
            return self._finish(
                "dry_run", kind,
                reason=f"{self.mode.value}: nothing dispatched",
                calls=(planned,), receipt_reason="dry_run", step=clean)
        if self._closed:
            return self._finish("error", kind, reason="executor is closed",
                                receipt_reason="closed", step=clean)
        if self.transport is None:
            return self._finish("error", kind, reason="no browser transport configured",
                                receipt_reason="no_transport", step=clean)
        if kind == "navigate" and self._navigation is not None:
            # Re-check at dispatch time: a hostname can resolve differently
            # between the gate decision and this call (DNS rebinding window).
            verdict = self._navigation.check(str(clean.get("url", "")))
            if verdict.decision is EgressDecision.BLOCKED:
                # Only a hard block re-blocks here; an unlisted host was already
                # approved for this step and must not be re-asked.
                return self._finish("blocked", kind, reason=verdict.block_reason(),
                                    receipt_reason="egress_blocked", step=clean)

        started = time.perf_counter()
        try:
            dispatched = self._dispatch(kind, clean)
        except TargetResolutionError as exc:
            return self._finish(
                "error", kind, reason=f"target error: {exc}",
                receipt_reason="target_not_found", step=clean,
                dispatch=time.perf_counter() - started)
        except Exception as exc:  # fail closed: a transport error is an outcome
            return self._finish(
                "error", kind, reason=f"transport error: {exc}",
                receipt_reason="transport_error", step=clean,
                dispatch=time.perf_counter() - started)
        dispatch = time.perf_counter() - started
        if kind == "navigate" and self._navigation is not None:
            # The transport followed hops the caller never chose. A refused hop
            # ends the session here: no follow-up step may act on that page.
            blocked = self._navigation.check_result(
                str(clean.get("url", "")), dispatched.get("result"))
            if blocked is not None:
                return self._finish(
                    "blocked", kind, reason=blocked.block_reason(),
                    receipt_reason="egress_redirect_blocked",
                    calls=tuple(dispatched.get("calls", ())),
                    step=clean, dispatch=dispatch)
        return self._finish(
            "executed", kind, reason="dispatched",
            result=dispatched.get("result"),
            calls=tuple(dispatched.get("calls", ())),
            artifacts=tuple(dispatched.get("artifacts", ())),
            a11y_id=str(dispatched.get("a11y_id", "")),
            receipt_reason="dispatched", step=clean, dispatch=dispatch)

    def replay(self, plan: dict, approval: Approval | None = None) -> "BrowserReplayResult":
        """Replay a selector-free recorded plan through this executor."""
        return BrowserReplay(self, approval=approval).replay(plan)

    def close(self) -> None:
        """Close the underlying transport (idempotent)."""
        if self._closed:
            return
        self._closed = True
        close = getattr(self.transport, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def __enter__(self) -> "BrowserExecutor":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # -- dispatch -----------------------------------------------------------
    def _refresh_snapshot(self, store: bool = True,
                          name: str = "snapshot") -> tuple[list[dict], Artifact | None]:
        if self.transport is None:
            raise RuntimeError("no browser transport configured")
        payload = self.transport.call("a11y_snapshot", {})
        if not isinstance(payload, dict):
            raise RuntimeError(
                f"a11y_snapshot returned {type(payload).__name__}, expected dict")
        raw = payload.get("elements")
        if not isinstance(raw, list):
            raise RuntimeError("a11y_snapshot payload has no 'elements' list")
        elements = number_elements(raw)
        self._elements = elements
        artifact = None
        if store and self.snapshot_artifacts:
            artifact = self.artifacts.save_json(
                "a11y", name, {"elements": elements})
        return elements, artifact

    def _resolve(self, step: dict, elements: list[dict]) -> dict:
        if (step.get("a11y_id") or step.get("label") or step.get("name")
                or step.get("role")):
            return resolve_element(
                elements,
                a11y_id=step.get("a11y_id"),
                role=step.get("role"),
                label=step.get("label") or step.get("name"),
            )
        ref = step.get("ref")
        if isinstance(ref, int) and not isinstance(ref, bool) and 1 <= ref <= len(elements):
            return elements[ref - 1]
        raise TargetNotFound(f"ref {ref!r} is not in the current snapshot")

    def _dispatch(self, kind: str, step: dict) -> dict:
        if kind == "navigate":
            params = {"url": step["url"]}
            result = self.transport.call("navigate", params)
            self._elements = []
            return {"result": result, "calls": (("navigate", params),)}
        if kind == "snapshot":
            elements, artifact = self._refresh_snapshot(
                store=True, name=step.get("name", "snapshot"))
            return {
                "result": elements,
                "calls": (("a11y_snapshot", {}),),
                "artifacts": (artifact,) if artifact is not None else (),
            }
        if kind == "screenshot":
            fmt = step.get("format", "png")
            params = {"format": fmt}
            result = self.transport.call("screenshot", params)
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, str) or not data:
                raise RuntimeError("screenshot transport returned no image data")
            try:
                raw = base64.b64decode(data, validate=True)
            except Exception as exc:
                raise RuntimeError(f"invalid screenshot base64: {exc}") from exc
            ext = "jpg" if fmt.lower() in ("jpeg", "jpg") else "png"
            artifact = self.artifacts.save_bytes(
                "screenshots", step.get("name", "screenshot"), raw, ext=ext)
            return {
                "result": {"bytes": len(raw), "format": fmt,
                           "sha256": artifact.sha256, "path": artifact.path},
                "calls": (("screenshot", params),),
                "artifacts": (artifact,),
            }
        if kind == "scroll":
            params = {"dx": int(step.get("dx", 0) or 0),
                      "dy": int(step.get("dy", 0) or 0)}
            result = self.transport.call("scroll", params)
            return {"result": result, "calls": (("scroll", params),)}
        if kind == "frame":
            params = {"top": True} if step.get("top") is True else \
                {"index": int(step["index"])}
            result = self.transport.call("frame", params)
            self._elements = []
            return {"result": result, "calls": (("frame", params),)}

        elements, snapshot_artifact = self._refresh_snapshot(
            store=True, name=f"before-{kind}")
        element = self._resolve(step, elements)
        if element.get("enabled") is False:
            raise TargetNotFound(f"target {element.get('id')} is disabled")
        ref = element["ref"]
        artifacts = (snapshot_artifact,) if snapshot_artifact is not None else ()
        if kind == "click":
            method, params = "click", {"ref": ref}
        elif kind == "type":
            method, params = "fill", {"ref": ref, "text": step.get("text", "")}
        elif kind == "select":
            method, params = "select", {"ref": ref, "value": step.get("value", "")}
        else:
            method, params = "upload", {"ref": ref, "files": list(step["files"])}
        result = self.transport.call(method, params)
        return {
            "result": result,
            "calls": ((method, params),),
            "artifacts": artifacts,
            "a11y_id": str(element.get("id", "")),
        }

    # -- outcomes and receipts ---------------------------------------------
    def _finish(self, status: str, kind: str, *, reason: str,
                receipt_reason: str, result: Any = None,
                calls: tuple[tuple[str, dict], ...] = (),
                artifacts: tuple[Artifact, ...] = (), a11y_id: str = "",
                step: dict | None = None, dispatch: float = 0.0) -> BrowserExecOutcome:
        self._step += 1
        receipt_hash = ""
        command_sha = target_sha = ""
        if self.receipts is not None:
            step = step if isinstance(step, dict) else {}
            target_obj = {
                "a11y_id": a11y_id or step.get("a11y_id", ""),
                "role": step.get("role", ""),
                "label": step.get("label") or step.get("name") or "",
                "ref": step.get("ref"),
            }
            first = artifacts[0] if artifacts else None
            payload = {
                **timing_payload(observe=0.0, inference=0.0, dispatch=dispatch),
                "step": self._step,
                "kind": kind or "invalid",
                "mode": self.mode.value,
                "status": status,
                "a11y_id": target_obj["a11y_id"] if isinstance(target_obj["a11y_id"], str) else "",
                "command_sha256": _sha_json({"kind": kind, "step": step}) if step else "",
                "target_sha256": _sha_json(target_obj),
                "artifact_sha256": first.sha256 if first is not None else "",
                "artifact_path": first.path if first is not None else "",
                "artifacts": [
                    {"kind": art.kind, "sha256": art.sha256, "path": art.path}
                    for art in artifacts
                ],
                "reason": receipt_reason,
            }
            record = self.receipts.append("browser", payload)
            receipt_hash = record["hash"]
            command_sha = payload["command_sha256"]
            target_sha = payload["target_sha256"]
        if self.action_receipts is not None:
            # Hashes and fixed codes only: this record is what gets shared.
            self.action_receipts.append_action(
                action_kind=kind or "invalid",
                status=status,
                reason_code=receipt_reason,
                mode=self.mode.value.replace("-", "_"),
                command_sha256=command_sha,
                target_sha256=target_sha,
                step=self._step,
            )
        outcome = BrowserExecOutcome(
            status=status,
            kind=kind,
            reason=reason,
            result=result,
            calls=tuple(calls),
            artifact=artifacts[0] if artifacts else None,
            artifacts=tuple(artifacts),
            receipt_hash=receipt_hash,
            a11y_id=a11y_id,
        )
        self.history.append(outcome)
        return outcome


@dataclass(frozen=True)
class BrowserReplayResult:
    """Outcome of replaying one selector-free browser plan."""

    ok: bool
    task: str
    steps: int
    executed: int
    dry_run: int
    failed_at: int | None
    statuses: tuple[str, ...]
    receipt_hash: str = ""
    artifacts: tuple[Artifact, ...] = ()
    detail: str = ""
    model_calls: int = field(default=0, init=False)


def _validate_plan(plan: Any) -> tuple[str, list[dict]]:
    if not isinstance(plan, dict):
        raise ValueError("browser plan must be a JSON object")
    if plan.get("version") != 1:
        raise ValueError(f"unsupported browser plan version: {plan.get('version')!r}")
    task = plan.get("task", "")
    if not isinstance(task, str):
        raise ValueError("browser plan task must be a string")
    steps = plan.get("steps")
    if not isinstance(steps, list):
        raise ValueError("browser plan steps must be a list")
    out: list[dict] = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"browser plan step {index} must be an object")
        bad = _find_selector_key(step)
        if bad is not None:
            raise ValueError(
                f"browser plan step {index} uses selector key {bad!r}; "
                "selector-free replay requires a11y ids or labels")
        out.append(step)
    return task, out


def load_plan(path: str | Path) -> dict:
    """Load and validate a selector-free browser plan from JSON."""
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    _validate_plan(plan)
    return plan


class BrowserReplay:
    """Replay a recorded selector-free browser action list (zero model calls)."""

    def __init__(self, executor: BrowserExecutor,
                 approval: Approval | None = None) -> None:
        self.executor = executor
        self.approval = approval

    def replay(self, plan: dict) -> BrowserReplayResult:
        task, steps = _validate_plan(plan)
        statuses: list[str] = []
        artifacts: list[Artifact] = []
        executed = 0
        dry_run = 0
        failed_at: int | None = None
        receipt_hash = ""
        detail = ""
        live = self.executor.is_live

        for index, step in enumerate(steps):
            try:
                kind = _normalize_kind(step.get("kind"))
            except ValueError as exc:
                statuses.append("blocked")
                failed_at = index
                detail = f"invalid step {index}: {exc}"
                break
            if kind == "assert_text":
                text = step.get("text")
                present = step.get("present", True)
                if not isinstance(text, str) or not text.strip():
                    statuses.append("blocked")
                    failed_at = index
                    detail = f"invalid step {index}: assert_text needs text"
                    break
                if not isinstance(present, bool):
                    statuses.append("blocked")
                    failed_at = index
                    detail = f"invalid step {index}: present must be a boolean"
                    break
                if not live:
                    statuses.append("dry_run")
                    dry_run += 1
                    continue
                outcome = self.executor.act({"kind": "snapshot"},
                                            approval=self.approval)
                receipt_hash = outcome.receipt_hash or receipt_hash
                artifacts.extend(outcome.artifacts)
                if outcome.status != "executed":
                    statuses.append(outcome.status)
                    failed_at = index
                    detail = f"{outcome.status} at step {index}: {outcome.reason}"
                    break
                elements = outcome.result if isinstance(outcome.result, list) else []
                if snapshot_contains(elements, text, present=present):
                    statuses.append("verified")
                    executed += 1
                else:
                    statuses.append("verify_failed")
                    failed_at = index
                    detail = f"assertion failed at step {index}"
                    break
                continue

            outcome = self.executor.act(step, approval=self.approval)
            statuses.append(outcome.status)
            artifacts.extend(outcome.artifacts)
            receipt_hash = outcome.receipt_hash or receipt_hash
            if outcome.status == "dry_run":
                dry_run += 1
                continue
            if outcome.status == "executed":
                executed += 1
                continue
            failed_at = index
            detail = f"{outcome.status} at step {index}: {outcome.reason}"
            break

        ok = failed_at is None and dry_run == 0 and executed == len(steps)
        if ok:
            detail = f"replayed {executed}/{len(steps)} steps selector-free"
        elif failed_at is None and dry_run:
            detail = (f"{self.executor.mode.value}: {dry_run} steps planned, "
                      "nothing dispatched")

        if self.executor.receipts is not None:
            record = self.executor.receipts.append("browser_replay", {
                **timing_payload(observe=0.0, inference=0.0, dispatch=0.0),
                "task_sha256": (hashlib.sha256(task.encode("utf-8")).hexdigest()
                                if task else ""),
                "steps": len(steps),
                "executed": executed,
                "dry_run": dry_run,
                "ok": ok,
                "failed_at": -1 if failed_at is None else failed_at,
                "artifact_count": len(artifacts),
            })
            receipt_hash = record["hash"]

        return BrowserReplayResult(
            ok=ok,
            task=task,
            steps=len(steps),
            executed=executed,
            dry_run=dry_run,
            failed_at=failed_at,
            statuses=tuple(statuses),
            receipt_hash=receipt_hash,
            artifacts=tuple(artifacts),
            detail=detail,
        )
