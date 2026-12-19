"""Persistent macro library (PhoneGo macro-first loop, MIT): named app
workflows made of MacroSteps, with validation, routing, success statistics,
stable JSON persistence and safe replay planning. Executes nothing itself.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .devices import MacroStep, route_macro

MACRO_LIBRARY_VERSION = "savvy-macros-v1"


@dataclass
class Macro:
    name: str
    app: str
    keywords: tuple[str, ...]
    steps: tuple[MacroStep, ...]
    successes: int = 0
    failures: int = 0

    @property
    def success_rate(self) -> float:
        attempts = self.successes + self.failures
        return self.successes / attempts if attempts else 0.0


class MacroLibrary:
    def __init__(self) -> None:
        self._macros: dict[str, Macro] = {}
        self._saved: set[str] = set()

    def get(self, name: str) -> Macro | None:
        return self._macros.get(name)

    def add(self, macro: Macro) -> None:
        if not isinstance(macro, Macro):
            raise ValueError(f"expected Macro, got {type(macro).__name__}")
        if not macro.name or not macro.name.strip():
            raise ValueError("macro name must not be empty")
        if not macro.steps:
            raise ValueError(f"macro {macro.name!r} has no steps")
        for step in macro.steps:
            if not isinstance(step, MacroStep):
                raise ValueError(f"macro {macro.name!r} has a non-MacroStep step")
            step.validate()
        if macro.name in self._macros:
            raise ValueError(f"duplicate macro name {macro.name!r}")
        self._macros[macro.name] = macro

    def route(self, task: str, min_rate: float = 0.0) -> Macro | None:
        # Same text-match semantics as devices.route_macro, restricted to
        # eligible macros and tried in deterministic preference order.
        eligible = [
            m for m in self._macros.values()
            if m.success_rate >= min_rate
            and (m.successes > 0 or m.successes + m.failures == 0)
        ]
        eligible.sort(key=lambda m: (-m.success_rate, len(m.steps), m.name))
        library = {m.name: list(m.keywords) for m in eligible}
        hit = route_macro(task, library)
        return self._macros[hit] if hit is not None else None

    def record(self, name: str, ok: bool) -> None:
        macro = self._macros.get(name)
        if macro is None:
            raise KeyError(name)
        if ok:
            macro.successes += 1
        else:
            macro.failures += 1

    def to_json(self) -> str:
        payload = {
            "version": MACRO_LIBRARY_VERSION,
            "macros": [
                _macro_to_dict(m)
                for m in sorted(self._macros.values(), key=lambda m: m.name)
            ],
        }
        return json.dumps(payload, indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "MacroLibrary":
        try:
            payload = json.loads(text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid macro library JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("macro library must be a JSON object")
        if payload.get("version") != MACRO_LIBRARY_VERSION:
            raise ValueError(
                f"unsupported macro library version {payload.get('version')!r}"
            )
        entries = payload.get("macros")
        if not isinstance(entries, list):
            raise ValueError("macro library 'macros' must be a list")
        library = cls()
        for entry in entries:
            library.add(_macro_from_dict(entry))
        return library

    def save(self, path: str | os.PathLike[str]) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = self.to_json()
        fd, tmp_name = tempfile.mkstemp(
            prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        self._saved.update(self._macros)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "MacroLibrary":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    def prune(self, min_attempts: int = 5, min_rate: float = 0.3) -> list[str]:
        removed = [
            name
            for name, macro in sorted(self._macros.items())
            if name not in self._saved
            and macro.successes + macro.failures >= min_attempts
            and macro.success_rate < min_rate
        ]
        for name in removed:
            del self._macros[name]
        return removed


def _macro_to_dict(macro: Macro) -> dict:
    return {
        "name": macro.name,
        "app": macro.app,
        "keywords": list(macro.keywords),
        "steps": [
            {
                "action": step.action,
                "package": step.package,
                "x": step.x,
                "y": step.y,
                "wait_ms": step.wait_ms,
            }
            for step in macro.steps
        ],
        "successes": macro.successes,
        "failures": macro.failures,
    }


def _macro_from_dict(entry: object) -> Macro:
    if not isinstance(entry, dict):
        raise ValueError("each macro must be an object")
    for field in ("name", "app", "steps"):
        if field not in entry:
            raise ValueError(f"macro missing field {field!r}")
    name, app, raw_steps = entry["name"], entry["app"], entry["steps"]
    if not isinstance(name, str) or not isinstance(app, str):
        raise ValueError("macro name and app must be strings")
    keywords = entry.get("keywords", [])
    if not isinstance(keywords, (list, tuple)) or not all(
        isinstance(k, str) for k in keywords
    ):
        raise ValueError("macro keywords must be a list of strings")
    if not isinstance(raw_steps, list):
        raise ValueError("macro steps must be a list")
    steps = tuple(_step_from_dict(raw) for raw in raw_steps)
    successes = entry.get("successes", 0)
    failures = entry.get("failures", 0)
    for value in (successes, failures):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("macro successes/failures must be non-negative integers")
    return Macro(
        name=name,
        app=app,
        keywords=tuple(keywords),
        steps=steps,
        successes=successes,
        failures=failures,
    )


def _step_from_dict(raw: object) -> MacroStep:
    if not isinstance(raw, dict):
        raise ValueError("each macro step must be an object")
    allowed = {"action", "package", "x", "y", "wait_ms"}
    extra = set(raw) - allowed
    if extra:
        raise ValueError(f"unknown macro step fields {sorted(extra)}")
    action = raw.get("action")
    package = raw.get("package", "")
    if not isinstance(action, str) or not isinstance(package, str):
        raise ValueError("macro step action/package must be strings")
    coords = {}
    for field in ("x", "y", "wait_ms"):
        value = raw.get(field, 0)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"macro step {field} must be an integer")
        coords[field] = value
    step = MacroStep(action=action, package=package, **coords)
    step.validate()
    return step


def plan_replay(macro: Macro) -> list[str]:
    lines: list[str] = []
    for step in macro.steps:
        step.validate()
        lines.append(_step_line(step))
    return lines


def _step_line(step: MacroStep) -> str:
    if step.action in ("tap", "long_press", "scroll"):
        return f"{step.action} {step.x} {step.y}"
    if step.action == "swipe":
        return f"swipe {step.x} {step.y} {step.wait_ms}ms"
    if step.action == "wait":
        return f"wait {step.wait_ms}ms"
    if step.action in ("back", "home", "finish"):
        return step.action
    if step.package:
        return f"{step.action} {step.package}"
    return step.action
