"""Scoped app permissions with expiry for Savvy actions.

A scope grants one app a lease of limited duration with an access mode:
``read_only`` denies write-risk actions, and ``require_approval`` turns
write-risk actions into a human confirmation. The registry is human-authored
data validated at load time and bound to a canonical digest, following the
fail-closed pattern of :mod:`savvy.policy_manifest`: a missing, expired or
revoked scope denies, and an unknown key is rejected rather than ignored.

``check_action`` combines a scope decision with the deterministic gate
verdict. A scope can only tighten a verdict, never loosen it.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from .gate import Action, GateDecision, Risk

MAX_TTL_S = 24 * 3600.0
MIN_TTL_S = 1.0
SCOPE_KEYS = ("app", "until", "read_only", "require_approval")
_MUTATING_RISKS = (Risk.WRITE, Risk.DESTRUCTIVE, Risk.SPEND)
_DECISION_RANK = {"deny": 0, "confirm": 1, "allow": 2}


@dataclass(frozen=True)
class AppScope:
    """One app lease: the app may act until ``until`` under its access mode."""

    app: str
    until: float
    read_only: bool = False
    require_approval: bool = False
    granted_at: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.app, str) or not self.app.strip():
            raise ValueError("scope app must be a non-empty string")
        object.__setattr__(self, "app", self.app.strip().lower())
        if not isinstance(self.until, (int, float)) or not self.until > 0:
            raise ValueError("scope until must be a positive epoch timestamp")
        if not isinstance(self.granted_at, (int, float)) or self.granted_at < 0:
            raise ValueError("scope granted_at must be a non-negative timestamp")
        if self.granted_at and self.until - self.granted_at > MAX_TTL_S:
            raise ValueError(
                f"scope duration exceeds the {int(MAX_TTL_S)} second maximum"
            )
        if not isinstance(self.read_only, bool) or not isinstance(self.require_approval, bool):
            raise ValueError("scope read_only and require_approval must be booleans")
        if self.read_only and self.require_approval:
            raise ValueError("a read-only scope cannot also require approval")

    def remaining_s(self, now: float) -> float:
        return max(0.0, float(self.until) - float(now))

    def expired(self, now: float) -> bool:
        return float(now) >= float(self.until)

    def to_dict(self) -> dict:
        return {
            "app": self.app,
            "until": self.until,
            "read_only": self.read_only,
            "require_approval": self.require_approval,
        }


@dataclass(frozen=True)
class ScopeDecision:
    """Outcome of a scope check for one action."""

    decision: str
    app: str
    reason: str
    remaining_s: float = 0.0

    def to_dict(self) -> dict:
        return {
            "decision": self.decision,
            "app": self.app,
            "reason": self.reason,
            "remaining_s": round(self.remaining_s, 3),
        }


def _canonical(scopes: Iterable[AppScope]) -> str:
    rows = [s.to_dict() for s in sorted(scopes, key=lambda s: (s.app, s.until))]
    return json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_digest(scopes: Iterable[AppScope]) -> str:
    return hashlib.sha256(_canonical(scopes).encode("utf-8")).hexdigest()


class ScopeRegistry:
    """Grant, revoke and check app scopes. Anything unknown denies."""

    def __init__(self, scopes: Iterable[AppScope] = (), *, now: Callable[[], float] | None = None):
        self._now = now or time.time
        self._scopes: dict[str, AppScope] = {}
        for scope in scopes:
            if not isinstance(scope, AppScope):
                raise TypeError(f"scopes must be AppScope objects, got {type(scope).__name__}")
            if scope.app in self._scopes:
                raise ValueError(f"duplicate scope for app {scope.app!r}")
            self._scopes[scope.app] = scope

    @property
    def digest(self) -> str:
        return compute_digest(self._scopes.values())

    def scopes(self) -> tuple[AppScope, ...]:
        return tuple(sorted(self._scopes.values(), key=lambda s: s.app))

    def grant(
        self,
        app: str,
        ttl_s: float,
        *,
        read_only: bool = False,
        require_approval: bool = False,
        now: float | None = None,
    ) -> AppScope:
        if not isinstance(ttl_s, (int, float)) or ttl_s < MIN_TTL_S or ttl_s > MAX_TTL_S:
            raise ValueError(
                f"scope ttl must be between {int(MIN_TTL_S)} and {int(MAX_TTL_S)} seconds"
            )
        ts = float(self._now()) if now is None else float(now)
        scope = AppScope(
            app=app,
            until=ts + float(ttl_s),
            read_only=read_only,
            require_approval=require_approval,
            granted_at=ts,
        )
        self._scopes[scope.app] = scope
        return scope

    def revoke(self, app: str) -> bool:
        return self._scopes.pop(str(app).strip().lower(), None) is not None

    def get(self, app: str) -> AppScope | None:
        return self._scopes.get(str(app).strip().lower())

    def check(self, app: str, risk: Risk, *, now: float | None = None) -> ScopeDecision:
        if not isinstance(app, str) or not app.strip():
            return ScopeDecision("deny", "", "scope check requires an app name")
        name = app.strip().lower()
        scope = self._scopes.get(name)
        if scope is None:
            return ScopeDecision("deny", name, f"no scope for app {name!r}")
        ts = float(self._now()) if now is None else float(now)
        remaining = scope.remaining_s(ts)
        if scope.expired(ts):
            return ScopeDecision("deny", name, f"scope for app {name!r} expired", 0.0)
        mutating = risk in _MUTATING_RISKS
        if scope.read_only and mutating:
            return ScopeDecision("deny", name, f"app {name!r} is read-only under its scope", remaining)
        if scope.require_approval and mutating:
            return ScopeDecision("confirm", name,
                                 f"app {name!r} requires approval for {risk.value} actions", remaining)
        return ScopeDecision("allow", name, f"scope allows {risk.value} actions for app {name!r}", remaining)

    @classmethod
    def from_manifest(cls, data: dict, *, now: Callable[[], float] | None = None) -> "ScopeRegistry":
        if not isinstance(data, dict) or not isinstance(data.get("scopes"), list):
            raise ValueError("scope manifest must be an object with a 'scopes' list")
        unknown = set(data) - {"version", "scopes", "digest"}
        if unknown:
            raise ValueError(f"unknown scope manifest fields: {sorted(unknown)}")
        scopes: list[AppScope] = []
        for row in data["scopes"]:
            if not isinstance(row, dict):
                raise ValueError("each scope must be an object")
            key_unknown = set(row) - set(SCOPE_KEYS) - {"granted_at"}
            if key_unknown:
                raise ValueError(f"unknown scope fields: {sorted(key_unknown)}")
            scopes.append(AppScope(
                app=row.get("app"),
                until=row.get("until"),
                read_only=row.get("read_only", False),
                require_approval=row.get("require_approval", False),
                granted_at=row.get("granted_at", 0.0),
            ))
        registry = cls(scopes, now=now)
        declared = data.get("digest")
        if declared not in (None, "") and declared != registry.digest:
            raise ValueError("scope manifest digest mismatch: scopes do not match the declared digest")
        return registry

    def to_manifest(self) -> dict:
        return {
            "version": "savvy-app-scope-v1",
            "scopes": [s.to_dict() for s in self.scopes()],
            "digest": self.digest,
        }


def _gate_decision(value) -> str:
    if isinstance(value, GateDecision):
        return value.value
    text = str(value).strip().lower()
    return text.rsplit(".", 1)[-1]


def check_action(
    action: Action,
    app: str,
    registry: ScopeRegistry,
    *,
    classify: Callable[[Action], tuple[Risk, object, str]],
    now: float | None = None,
) -> tuple[Risk, GateDecision, str]:
    """Combine a scope verdict with the gate verdict; the stricter one wins."""
    risk, gate_decision, gate_reason = classify(action)
    decision = _gate_decision(gate_decision)
    try:
        gate_enum = GateDecision(decision)
    except ValueError:
        return risk, GateDecision.BLOCK, f"gate returned unknown decision {decision!r}"
    scope = registry.check(app, risk, now=now)
    if scope.decision == "deny":
        if gate_enum is GateDecision.BLOCK:
            return risk, gate_enum, f"{gate_reason}; {scope.reason}"
        return risk, GateDecision.BLOCK, scope.reason
    if scope.decision == "confirm":
        if gate_enum is GateDecision.CONFIRM:
            return risk, gate_enum, f"{gate_reason}; {scope.reason}"
        if gate_enum is GateDecision.ALLOW:
            return risk, GateDecision.CONFIRM, scope.reason
    return risk, gate_enum, gate_reason
