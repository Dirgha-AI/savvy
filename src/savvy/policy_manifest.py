"""Declarative, fail-closed policy manifests for Savvy actions.

Dirgha/Lokahi pattern: policy is human-authored data, not model output. A
manifest is versioned, validated at load time and bound to a canonical
digest, so a rule set cannot drift or be edited silently. The engine is
deterministic: matching rules are ordered by (-priority, decision rank, id)
and anything unmatched is denied.

``tool`` and ``kind`` both match :attr:`savvy.gate.Action.kind` (the action
verb/tool that produced the action); ``target_role`` matches ``Action.target``
and ``domain`` comes from the evaluation context.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .gate import Action

VERSION = "savvy-policy-v1"
DECISIONS = ("allow", "deny", "confirm")
MATCH_KEYS = ("tool", "kind", "text_regex", "target_role", "domain")

_DECISION_RANK = {"deny": 0, "confirm": 1, "allow": 2}
_LIST_MATCH_KEYS = {"tool", "kind"}
_RULE_FIELDS = {"id", "match", "decision", "priority", "reason"}
_MANIFEST_FIELDS = {"version", "name", "rules", "default", "digest"}


@dataclass
class Rule:
    """One policy rule: all provided match keys must match, then decision applies."""

    id: str
    match: dict
    decision: str
    priority: int = 0
    reason: str = ""

    def __post_init__(self) -> None:
        _validate_rule(self)


@dataclass
class Decision:
    """Outcome of evaluating one action: attributable to a rule or the default."""

    decision: str
    rule_id: str | None = None
    reason: str = ""


def _rule_payload(rule: Rule) -> dict:
    return {
        "id": rule.id,
        "match": rule.match,
        "decision": rule.decision,
        "priority": rule.priority,
        "reason": rule.reason,
    }


def canonical_json(rules: list[Rule]) -> str:
    """Canonical JSON for a rule list: sorted keys, tight separators, UTF-8 text."""
    return json.dumps(
        [_rule_payload(rule) for rule in rules],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def compute_digest(rules: list[Rule]) -> str:
    """SHA-256 over the canonical JSON of rules; stable across key order."""
    return hashlib.sha256(canonical_json(rules).encode("utf-8")).hexdigest()


@dataclass
class PolicyManifest:
    """A versioned rule set. ``default`` is fixed to deny: no allow-by-default."""

    version: str
    name: str
    rules: list[Rule] = field(default_factory=list)
    default: str = "deny"
    digest: str = ""

    def __post_init__(self) -> None:
        if self.version != VERSION:
            raise ValueError(
                f"unsupported policy version {self.version!r}; expected {VERSION!r}"
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("policy manifest name must be a non-empty string")
        if self.default != "deny":
            raise ValueError(
                "policy manifest default must be 'deny'; allow-by-default is forbidden"
            )
        if not isinstance(self.rules, list):
            raise ValueError("policy manifest rules must be a list")
        seen: set[str] = set()
        for rule in self.rules:
            if not isinstance(rule, Rule):
                raise ValueError(
                    f"policy manifest rules must be Rule objects, got {type(rule).__name__}"
                )
            if rule.id in seen:
                raise ValueError(f"duplicate rule id {rule.id!r}")
            seen.add(rule.id)
        expected = compute_digest(self.rules)
        if self.digest in ("", None):
            self.digest = expected
        elif not isinstance(self.digest, str):
            raise ValueError("policy manifest digest must be a string")
        elif self.digest != expected:
            raise ValueError(
                "policy manifest digest mismatch: rules do not match the declared digest"
            )


def _validate_rule(rule: Rule) -> None:
    if not isinstance(rule.id, str) or not rule.id:
        raise ValueError("rule id must be a non-empty string")
    if rule.decision not in DECISIONS:
        raise ValueError(
            f"rule {rule.id!r} decision must be one of {DECISIONS}, got {rule.decision!r}"
        )
    if isinstance(rule.priority, bool) or not isinstance(rule.priority, int):
        raise ValueError(f"rule {rule.id!r} priority must be an integer")
    if not isinstance(rule.reason, str):
        raise ValueError(f"rule {rule.id!r} reason must be a string")
    if not isinstance(rule.match, dict):
        raise ValueError(f"rule {rule.id!r} match must be an object")
    unknown = set(rule.match) - set(MATCH_KEYS)
    if unknown:
        raise ValueError(f"rule {rule.id!r} has unknown match keys: {sorted(unknown)}")
    for key, value in rule.match.items():
        if key in _LIST_MATCH_KEYS:
            if isinstance(value, str):
                continue
            if (
                isinstance(value, list)
                and value
                and all(isinstance(item, str) for item in value)
            ):
                continue
            raise ValueError(
                f"rule {rule.id!r} match[{key!r}] must be a string or non-empty list of strings"
            )
        if key == "text_regex":
            if not isinstance(value, str):
                raise ValueError(f"rule {rule.id!r} match['text_regex'] must be a string")
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(
                    f"rule {rule.id!r} has invalid text_regex: {exc}"
                ) from exc
        else:  # target_role, domain
            if not isinstance(value, str):
                raise ValueError(f"rule {rule.id!r} match[{key!r}] must be a string")


def _parse_rule(index: int, raw: object) -> Rule:
    if not isinstance(raw, dict):
        raise ValueError(f"rule {index} must be a JSON object")
    unknown = set(raw) - _RULE_FIELDS
    if unknown:
        raise ValueError(f"rule {index} has unknown fields: {sorted(unknown)}")
    try:
        return Rule(
            id=raw.get("id"),
            match=raw.get("match", {}),
            decision=raw.get("decision"),
            priority=raw.get("priority", 0),
            reason=raw.get("reason", ""),
        )
    except ValueError as exc:
        raise ValueError(f"rule {index}: {exc}") from exc


def load(path: str | Path) -> PolicyManifest:
    """Parse, validate and digest-check a JSON manifest; ValueError on any defect."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("policy manifest must be a JSON object")
    unknown = set(raw) - _MANIFEST_FIELDS
    if unknown:
        raise ValueError(f"policy manifest has unknown fields: {sorted(unknown)}")
    raw_rules = raw.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError("policy manifest rules must be a list")
    rules = [_parse_rule(index, item) for index, item in enumerate(raw_rules)]
    return PolicyManifest(
        version=raw.get("version"),
        name=raw.get("name"),
        rules=rules,
        default=raw.get("default", "deny"),
        digest=raw.get("digest", ""),
    )


def _matches_value(expected: str | list[str], actual: str) -> bool:
    if isinstance(expected, str):
        return expected == actual
    return actual in expected


class PolicyEngine:
    """Evaluate actions against a manifest with deterministic precedence.

    Rules are pre-ordered once by (-priority, deny > confirm > allow, id), so
    evaluation is a single pass and independent of manifest order. No match
    is always a deny: the engine never raises for a valid manifest.
    """

    def __init__(self, manifest: PolicyManifest) -> None:
        if not isinstance(manifest, PolicyManifest):
            raise ValueError("PolicyEngine requires a PolicyManifest")
        self.manifest = manifest
        self._ordered: tuple[Rule, ...] = tuple(
            sorted(
                manifest.rules,
                key=lambda rule: (
                    -rule.priority,
                    _DECISION_RANK[rule.decision],
                    rule.id,
                ),
            )
        )
        self._regex: dict[str, re.Pattern[str]] = {
            rule.id: re.compile(rule.match["text_regex"])
            for rule in manifest.rules
            if "text_regex" in rule.match
        }

    def evaluate(self, action: Action, context: dict | None = None) -> Decision:
        kind = getattr(action, "kind", "")
        if not isinstance(kind, str):
            kind = str(kind)
        text = getattr(action, "text", "")
        if not isinstance(text, str):
            # Fail closed on malformed text: treat it literally, never raise.
            text = "" if text is None else str(text)
        target = getattr(action, "target", "")
        if not isinstance(target, str):
            target = str(target)
        ctx = context if isinstance(context, dict) else {}
        domain = ctx.get("domain")
        for rule in self._ordered:
            if self._matches(rule, kind=kind, text=text, target=target, domain=domain):
                return Decision(rule.decision, rule.id, rule.reason)
        return Decision("deny", None, "default deny")

    def _matches(
        self, rule: Rule, *, kind: str, text: str, target: str, domain: object
    ) -> bool:
        for key, expected in rule.match.items():
            if key in _LIST_MATCH_KEYS:
                if not _matches_value(expected, kind):
                    return False
            elif key == "text_regex":
                if self._regex[rule.id].search(text) is None:
                    return False
            elif key == "target_role":
                if expected != target:
                    return False
            elif key == "domain":
                if expected != domain:
                    return False
        return True


def example_manifest() -> PolicyManifest:
    """A small coherent policy: deny sudo scripts, confirm mutations, allow reads."""
    return PolicyManifest(
        version=VERSION,
        name="savvy-example",
        rules=[
            Rule(
                id="deny-sudo-script",
                match={"kind": "script", "text_regex": r"\bsudo\b"},
                decision="deny",
                priority=100,
                reason="sudo is never allowed from an agent",
            ),
            Rule(
                id="confirm-destructive",
                match={
                    "text_regex": r"\b(delete|remove|send|spend|pay|purchase|transfer|wire)\b"
                },
                decision="confirm",
                priority=50,
                reason="destructive/send/spend actions need a human",
            ),
            Rule(
                id="allow-read",
                match={"kind": ["click", "scroll"]},
                decision="allow",
                priority=10,
                reason="read-only navigation",
            ),
        ],
    )
