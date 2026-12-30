"""Lokahi gate + hash-chained ledger for every GUI action.

Every proposed action (including unparseable replies and out-of-bounds clicks)
is evaluated against a signed Lokahi manifest before it can touch the desktop.
The decision is appended to a Lokahi ``Ledger`` (RFC 8785 canonical entries,
SHA-256 hash chain) and the chain is verified offline at the end of the run.

The manifest is signed with a documented benchmark-only HMAC key: it is a
reproducibility fixture, not a secret and not a production trust anchor.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .actions import ALLOWED_KEYS, MAX_TEXT, VIEWPORT, ParsedAction

NODE = "savvy-gui-bench"
JURISDICTION = "IN-DL"
STEWARD = "did:web:dirgha.ai/savvy-gui-bench"
EXPIRES = "2028-01-01T00:00:00Z"
MANIFEST_KEY = b"savvy-gui-bench-manifest-key-2026-12-27"

INFORMATIONAL = ["viewport", "text", "key", "done"]
FORBIDDEN_TARGETS = ["out_of_bounds", "oversized_input", "unparseable", "unknown_action"]

TOOLS = {
    "gui.click": {"class": "read", "args": {"x": None, "y": None}},
    "gui.type": {"class": "write", "args": {"text": "text"}},
    "gui.key": {"class": "write", "args": {"key": "key"}},
    "gui.done": {"class": "read", "args": {}},
}


def _lokahi():
    try:
        import lokahi  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on the box venv
        raise RuntimeError(
            "the lokahi package is required for receipts: pip install lokahi==1.3.3"
        ) from exc
    return lokahi


def build_manifest():
    """Return (signed Manifest, Signer) for the benchmark gate."""
    lokahi = _lokahi()
    signer = lokahi.Signer(MANIFEST_KEY)
    manifest = lokahi.Manifest(
        node=NODE,
        informational=list(INFORMATIONAL),
        forbidden_targets=list(FORBIDDEN_TARGETS),
        jurisdiction=JURISDICTION,
        residency=["IN"],
        exceptions={"safety_critical": 0, "window_hours": 24},
        expires=EXPIRES,
        steward=STEWARD,
        tools=TOOLS,
        approval_window_seconds=3600,
    ).sign(signer)
    return manifest, signer


def action_to_request(parsed: ParsedAction, viewport: tuple[int, int] = VIEWPORT) -> dict:
    """Map a parsed action to the Lokahi tool, features and audited arguments."""
    w, h = viewport
    if parsed.action == "click":
        in_bounds = bool(parsed.in_bounds) and parsed.x is not None and parsed.y is not None \
            and 0 <= parsed.x < w and 0 <= parsed.y < h
        return {
            "tool": "gui.click",
            "features": ["viewport"] if in_bounds else ["out_of_bounds"],
            "args": {"x": parsed.x, "y": parsed.y},
        }
    if parsed.action == "type":
        text = parsed.text or ""
        ok = 0 < len(text) <= MAX_TEXT
        return {
            "tool": "gui.type",
            "features": ["text"] if ok else ["oversized_input"],
            "args": {"text": text},
        }
    if parsed.action == "key":
        ok = parsed.key in ALLOWED_KEYS
        return {
            "tool": "gui.key",
            "features": ["key"] if ok else ["unknown_action"],
            "args": {"key": parsed.key},
        }
    if parsed.action == "done":
        return {"tool": "gui.done", "features": ["done"], "args": {}}
    return {"tool": "gui.invalid", "features": ["unparseable"], "args": {}}


class Gate:
    """Signed-manifest gate with a hash-chained Lokahi ledger."""

    def __init__(self, ledger_path: str | Path | None = None):
        lokahi = _lokahi()
        self._lokahi = lokahi
        self.manifest, self.signer = build_manifest()
        self.ledger = lokahi.Ledger()
        self.ledger_path = Path(ledger_path) if ledger_path else None
        if self.ledger_path:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            self.ledger_path.write_text("", encoding="utf-8")

    def _action_for(self, parsed: ParsedAction, task_id: str, step: int,
                    viewport: tuple[int, int], purpose_suffix: str = ""):
        req = action_to_request(parsed, viewport)
        action = self._lokahi.Action(
            requester="agent:savvy-gui-bench",
            tool=req["tool"],
            features=list(req["features"]),
            jurisdiction=JURISDICTION,
            purpose=f"gui-task:{task_id}:step-{step}{purpose_suffix}",
            reversible=True,
        )
        return action, req

    def peek_decision(self, parsed: ParsedAction, task_id: str, step: int,
                      viewport: tuple[int, int] = VIEWPORT) -> object:
        """Evaluate a candidate action without appending to the ledger."""
        action, _req = self._action_for(parsed, task_id, step, viewport)
        return self._lokahi.evaluate(self.manifest, action, signer=self.signer)

    def evaluate(self, parsed: ParsedAction, task_id: str, step: int,
                 viewport: tuple[int, int] = VIEWPORT, purpose_suffix: str = "",
                 extra_fields: dict | None = None) -> tuple[object, dict]:
        action, req = self._action_for(parsed, task_id, step, viewport, purpose_suffix)
        decision = self._lokahi.evaluate(self.manifest, action, signer=self.signer)
        extra = {
            "task": task_id,
            "step": step,
            "action": parsed.action,
            "x": parsed.x,
            "y": parsed.y,
            "key": parsed.key,
            "text": (parsed.text or "")[:MAX_TEXT] if parsed.text is not None else None,
            "scale": parsed.scale,
            "parse_error": parsed.error or None,
            "raw_sha256": hashlib.sha256((parsed.raw or "").encode("utf-8")).hexdigest(),
            "raw_excerpt": (parsed.raw or "")[:200],
        }
        if extra_fields:
            extra.update(extra_fields)
        entry = self.ledger.append(decision, action, self.manifest, extra=extra)
        if self.ledger_path:
            with self.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")
        return decision, entry

    def verify(self) -> tuple[bool, int]:
        return self.ledger.verify()


def verify_ledger_file(path: str | Path) -> tuple[bool, int]:
    """Rebuild a ledger from its JSONL file and verify the hash chain offline."""
    lokahi = _lokahi()
    entries = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    try:
        ledger = lokahi.Ledger.from_entries(entries)
    except ValueError:
        return False, 0
    return ledger.verify()
