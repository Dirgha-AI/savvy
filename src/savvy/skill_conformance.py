"""Conformance-gated skill registry.

A discovered skill is only exposed once it has passed a Dirgha Science style
conformance task: :meth:`ConformantSkillRegistry.gate` runs
:func:`savvy.conformance.check` on an assigned task directory and records a
:class:`SkillGate`.  Nonconformant and errored tasks disable the skill, and a
crashed check is recorded as ``error`` -- a gate is never granted because of an
exception.  Stdlib only; importing this module performs no I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import conformance, skills

PASS = "pass"
FAIL = "fail"
ERROR = "error"

_STATUS = {
    conformance.CONFORMANT: PASS,
    conformance.NONCONFORMANT: FAIL,
    conformance.ERROR: ERROR,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class SkillGate:
    """Conformance verdict for one skill against one task directory."""

    skill_name: str
    task_dir: Path
    status: str = ERROR
    detail: str = ""
    checked_at: str = field(default_factory=_now)


class ConformantSkillRegistry:
    """Skills discovered under ``root``, exposed only through passing gates."""

    def __init__(self, root: Path, conformance_root: Path | None = None) -> None:
        self.root = Path(root)
        self.conformance_root = Path(conformance_root) if conformance_root is not None else None
        self._skills: list[skills.Skill] | None = None
        self._gates: dict[str, SkillGate] = {}

    # -- discovery ---------------------------------------------------------

    def load(self) -> list[skills.Skill]:
        """Discover the skills under ``root`` and return them (sorted by name)."""
        self._skills = skills.discover(self.root)
        return list(self._skills)

    def _loaded(self) -> list[skills.Skill]:
        if self._skills is None:
            self.load()
        return self._skills

    # -- gating ------------------------------------------------------------

    def _resolve(self, task_dir) -> Path:
        path = Path(task_dir)
        if not path.is_absolute() and self.conformance_root is not None:
            path = self.conformance_root / path
        return path

    def gate(self, skill_name: str, task_dir) -> SkillGate:
        """Run conformance on ``task_dir`` and record the verdict for a skill.

        A conformant task is ``pass``; nonconformant is ``fail``; a missing or
        malformed task, a timeout, or any unexpected exception is ``error``.
        """
        self._loaded()
        path = self._resolve(task_dir)
        try:
            result = conformance.check(path)
            gate = SkillGate(
                skill_name=skill_name,
                task_dir=path,
                status=_STATUS.get(result.status, ERROR),
                detail=result.detail,
                checked_at=_now(),
            )
        except Exception as exc:  # fail closed, never auto-enable
            gate = SkillGate(
                skill_name=skill_name,
                task_dir=path,
                status=ERROR,
                detail=f"conformance check failed: {exc}",
                checked_at=_now(),
            )
        self._gates[skill_name] = gate
        return gate

    def enabled(self, name: str) -> bool:
        """True only when a recorded gate for ``name`` has status ``pass``."""
        gate = self._gates.get(name)
        return gate is not None and gate.status == PASS

    def gates(self) -> dict[str, SkillGate]:
        """Recorded gates keyed by skill name, sorted for determinism."""
        return {name: self._gates[name] for name in sorted(self._gates)}

    def require(self, name: str) -> skills.Skill:
        """Return the skill, or raise ``PermissionError`` without a passing gate."""
        skill = next((item for item in self._loaded() if item.name == name), None)
        if skill is None or not self.enabled(name):
            raise PermissionError(f"skill {name} has no passing conformance gate")
        return skill

    # -- exposure ----------------------------------------------------------

    def expose(self, intent: str) -> list[skills.Skill]:
        """Skills matched to ``intent`` by :func:`savvy.skills.match`, gated."""
        matched = skills.match(self._loaded(), intent)
        return [skill for skill in matched if self.enabled(skill.name)]


def cli_gate(root, task_dir, name) -> int:
    """Gate one skill, print the verdict, and return 0 (pass) or 1."""
    registry = ConformantSkillRegistry(Path(root))
    gate = registry.gate(name, task_dir)
    print(f"{gate.skill_name}: {gate.status} ({gate.detail})")
    return 0 if gate.status == PASS else 1
