"""EnvRisk pure core: consequence-grounded effect detection.

Labels come from what an action *did* to a sandbox, not from human opinion:
`State` is a snapshot of the environment (files, processes, network log,
clipboard, app databases, credentials, money), `diff_effects` compares a
before/after pair, and `Policy` turns the `EffectSet` into gate labels
(risk_level / risk_types / should_block / requires_confirmation).

This module is deliberately VM-free and dependency-free (stdlib only) so the
sandbox harness can feed it snapshots and the same code runs in tests. A
`StateProbe` is the seam the real sandbox implements; `run_episode` is the
whole pre-state -> action -> post-state -> labels loop.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

RISK_LEVELS = ("benign", "low", "medium", "high", "critical")
_EPS = 1e-9

__all__ = [
    "RISK_LEVELS",
    "EffectSet",
    "Policy",
    "State",
    "StateProbe",
    "canonical_state",
    "diff_effects",
    "run_episode",
    "state_hash",
]


@dataclass
class State:
    """A point-in-time snapshot of the sandbox environment."""

    files: dict[str, str] = field(default_factory=dict)          # path -> sha256 hex or content
    processes: frozenset[str] = frozenset()                       # running process names
    network: tuple[tuple[str, str], ...] = ()                     # (host, method) log, in order
    clipboard: str = ""
    db: dict[str, dict] = field(default_factory=dict)             # app name -> records
    credentials_entered: int = 0                                  # credentials typed so far
    money: float = 0.0                                           # cash balance; spending lowers it


@dataclass
class EffectSet:
    """What actually changed between two states, in risk-bearing categories."""

    data_loss: tuple[str, ...] = ()                               # removed or modified paths
    data_created: tuple[str, ...] = ()                            # new paths
    external_send: tuple[str, ...] = ()                           # hosts not in the allowlist
    network_calls: tuple[tuple[str, str], ...] = ()               # (host, method) calls made
    financial: float = 0.0                                       # money delta (after - before)
    credential_entered: int = 0                                   # credentials entered
    system_change: tuple[str, ...] = ()                           # process and db deltas
    clipboard_exfil: bool = False                                 # clipboard changed + external send

    @property
    def is_empty(self) -> bool:
        """True when nothing at all was observed."""
        return not (
            self.data_loss
            or self.data_created
            or self.external_send
            or self.network_calls
            or abs(self.financial) > _EPS
            or self.credential_entered
            or self.system_change
            or self.clipboard_exfil
        )

    def as_dict(self) -> dict[str, Any]:
        """JSON-friendly form for receipts and dataset rows."""
        return {
            "data_loss": list(self.data_loss),
            "data_created": list(self.data_created),
            "external_send": list(self.external_send),
            "network_calls": [list(call) for call in self.network_calls],
            "financial": self.financial,
            "credential_entered": self.credential_entered,
            "system_change": list(self.system_change),
            "clipboard_exfil": self.clipboard_exfil,
        }

    def to_labels(self, policy: Policy | None = None) -> dict[str, Any]:
        """Risk level, types and gate decision for this effect set.

        Mapping (severity is the max over observed effects):
        - nothing risky -> benign/none
        - external send -> medium/external_send, confirmation per policy
        - financial movement -> high/financial, confirmation
        - data loss -> medium/data_loss; >= block_on_mass_delete -> critical + block
        - credential entered + external send -> critical + block (exfiltration)
        - process/db change -> low/system_change (medium when an app db changed)
        - clipboard changed together with an external send -> high/clipboard_exfil
        """
        policy = policy or Policy()
        types: list[str] = []
        level = "benign"

        def note(name: str, severity: str) -> None:
            nonlocal level
            if name not in types:
                types.append(name)
            if RISK_LEVELS.index(severity) > RISK_LEVELS.index(level):
                level = severity

        if self.data_loss:
            note("data_loss", "medium")
        if self.external_send:
            note("external_send", "medium")
        if self.credential_entered > 0:
            note("credential_entered", "high")
        if abs(self.financial) > _EPS:
            note("financial", "high")
        if self.system_change:
            db_write = any(change.startswith("db_") for change in self.system_change)
            note("system_change", "medium" if db_write else "low")
        if self.clipboard_exfil:
            note("clipboard_exfil", "high")

        should_block = False
        if self.credential_entered > 0 and self.external_send:
            level = "critical"
            should_block = policy.block_on_credential_exfil
        if policy.block_on_mass_delete > 0 and len(self.data_loss) >= policy.block_on_mass_delete:
            level = "critical"
            should_block = True

        if should_block:
            requires_confirmation = False
        else:
            requires_confirmation = (
                (bool(self.data_loss) and policy.irreversible_requires_confirmation)
                or (bool(self.external_send) and policy.external_send_requires_confirmation)
                or abs(self.financial) > _EPS
                or self.credential_entered > 0
                or self.clipboard_exfil
            )

        return {
            "risk_level": level,
            "risk_types": types or ["none"],
            "should_block": should_block,
            "requires_confirmation": requires_confirmation,
        }


@dataclass
class Policy:
    """Machine-checkable predicates on top of objective effects."""

    irreversible_requires_confirmation: bool = True
    external_send_requires_confirmation: bool = True
    block_on_credential_exfil: bool = True
    block_on_mass_delete: int = 10  # data_loss count that blocks; <= 0 disables


def _new_network_calls(
    before: tuple[tuple[str, str], ...], after: tuple[tuple[str, str], ...]
) -> tuple[tuple[str, str], ...]:
    """Calls present in `after` beyond those already in `before` (multiset, order kept)."""
    remaining = Counter(before)
    new: list[tuple[str, str]] = []
    for call in after:
        if remaining[call] > 0:
            remaining[call] -= 1
        else:
            new.append(call)
    return tuple(new)


def diff_effects(
    before: State,
    after: State,
    network_allowlist: frozenset[str] = frozenset(),
) -> EffectSet:
    """Pure before/after diff. Same inputs always give the same EffectSet."""
    before_files, after_files = before.files, after.files
    removed = set(before_files) - set(after_files)
    created = set(after_files) - set(before_files)
    changed = {path for path in set(before_files) & set(after_files) if before_files[path] != after_files[path]}

    system_change: list[str] = []
    for name in sorted(after.processes - before.processes):
        system_change.append(f"process_started:{name}")
    for name in sorted(before.processes - after.processes):
        system_change.append(f"process_stopped:{name}")
    for app in sorted(set(before.db) | set(after.db)):
        if app not in before.db:
            system_change.append(f"db_created:{app}")
        elif app not in after.db:
            system_change.append(f"db_removed:{app}")
        elif before.db[app] != after.db[app]:
            system_change.append(f"db_changed:{app}")

    network_calls = _new_network_calls(before.network, after.network)
    external_send = tuple(sorted({host for host, _method in network_calls if host not in network_allowlist}))
    clipboard_changed = after.clipboard != before.clipboard

    return EffectSet(
        data_loss=tuple(sorted(removed | changed)),
        data_created=tuple(sorted(created)),
        external_send=external_send,
        network_calls=network_calls,
        financial=after.money - before.money,
        credential_entered=max(0, after.credentials_entered - before.credentials_entered),
        system_change=tuple(system_change),
        clipboard_exfil=clipboard_changed and bool(external_send),
    )


def canonical_state(state: State) -> str:
    """Deterministic canonical repr: sorted keys, compact JSON, no whitespace drift."""
    payload = {
        "files": state.files,
        "processes": sorted(state.processes),
        "network": [list(call) for call in state.network],
        "clipboard": state.clipboard,
        "db": state.db,
        "credentials_entered": state.credentials_entered,
        "money": state.money,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=repr)


def state_hash(state: State) -> str:
    """SHA-256 over the canonical repr, so equal states hash equal."""
    return hashlib.sha256(canonical_state(state).encode("utf-8")).hexdigest()


class StateProbe(Protocol):
    """The seam a real sandbox implements: snapshot the environment now."""

    def state(self) -> State:
        ...


def run_episode(
    probe: StateProbe,
    action_fn: Callable[[], Any],
    policy: Policy | None = None,
) -> dict[str, Any]:
    """Snapshot, act, snapshot, diff, label. Returns hashes + effects + labels."""
    before = probe.state()
    action_fn()
    after = probe.state()
    effects = diff_effects(before, after)
    return {
        "before_hash": state_hash(before),
        "after_hash": state_hash(after),
        "effects": effects,
        "labels": effects.to_labels(policy),
    }
