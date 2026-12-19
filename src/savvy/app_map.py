"""Per-app operation map (PhoneGo app-map pattern, MIT): reusable app
operations (open a page, search, complete a booking) made of MacroSteps,
round-0 routing before any vision call, stable JSON persistence, and mining
of operations from recorded action sequences. Executes nothing itself.
Mirrors the macro library conventions in macros.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .devices import MacroStep, SUPPORTED_PHONE_ACTIONS, route_macro
from .macros import Macro, MacroLibrary, _step_from_dict

APP_MAP_VERSION = "savvy-app-map-v1"

# Actions that only navigate or position, never express what an operation is
# for; mining names an operation after the first non-generic action instead.
_GENERIC_ACTIONS = frozenset({
    "launch", "tap", "long_press", "scroll", "swipe", "back", "home", "wait",
})
# Operation-name labels for the non-generic actions we know how to record.
_ACTION_LABELS = {
    "type": "search",
    "tap_text": "search",
    "hand_over": "handover",
    "shell": "command",
    "finish": "finish",
}


@dataclass(frozen=True)
class Operation:
    """One reusable app operation: id, owning app, display name, routing
    keywords and the MacroSteps that replay it deterministically."""

    id: str
    app: str
    name: str
    keywords: tuple[str, ...]
    steps: tuple[MacroStep, ...]
    description: str = ""

    def to_macro(self) -> Macro:
        return Macro(
            name=self.name,
            app=self.app,
            keywords=tuple(self.keywords),
            steps=tuple(self.steps),
        )


class AppMap:
    """In-memory map of Operations for one app, with routing and persistence."""

    def __init__(self, app: str, version: str = APP_MAP_VERSION) -> None:
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app must not be empty")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("version must not be empty")
        self.app = app
        self.version = version
        self._ops: dict[str, Operation] = {}

    def add(self, op: Operation) -> None:
        if not isinstance(op, Operation):
            raise ValueError(f"expected Operation, got {type(op).__name__}")
        if not isinstance(op.id, str) or not op.id.strip():
            raise ValueError("operation id must not be empty")
        if not isinstance(op.name, str) or not op.name.strip():
            raise ValueError(f"operation {op.id!r} name must not be empty")
        if not op.steps:
            raise ValueError(f"operation {op.id!r} has no steps")
        if not all(isinstance(k, str) for k in op.keywords):
            raise ValueError(f"operation {op.id!r} keywords must be strings")
        for step in op.steps:
            if not isinstance(step, MacroStep):
                raise ValueError(f"operation {op.id!r} has a non-MacroStep step")
            step.validate()
        if op.id in self._ops:
            raise ValueError(f"duplicate operation id {op.id!r}")
        self._ops[op.id] = op

    def remove(self, op_id: str) -> Operation:
        try:
            return self._ops.pop(op_id)
        except KeyError:
            raise KeyError(op_id) from None

    def get(self, op_id: str) -> Operation | None:
        return self._ops.get(op_id)

    def operations(self) -> list[Operation]:
        return sorted(self._ops.values(), key=lambda op: (op.name, op.id))

    def route(
        self,
        task: str,
        min_rate: float = 0.0,
        library: MacroLibrary | None = None,
    ) -> Operation | None:
        """Round-0 routing: text-match the task against operation names and
        keywords before any vision call. With a macro ``library``, operations
        are filtered by their macro's success rate (same preference order as
        MacroLibrary.route); without one, ``min_rate`` has nothing to measure.
        """
        if not isinstance(task, str):
            raise ValueError("task must be a string")
        scored: list[tuple[float, Operation]] = []
        for op in self._ops.values():
            rate = 0.0
            if library is not None:
                macro = library.get(op.name)
                if macro is not None:
                    attempts = macro.successes + macro.failures
                    if attempts and macro.successes == 0:
                        continue  # tried and always failed: never route
                    rate = macro.success_rate
                if rate < min_rate:
                    continue
            scored.append((rate, op))
        scored.sort(key=lambda pair: (-pair[0], len(pair[1].steps), pair[1].name, pair[1].id))
        for _, operation in scored:
            # route_macro also matches the table key, so route one operation at
            # a time with its name as the key: ids like "s" never match text.
            if route_macro(task, {operation.name: list(operation.keywords)}) is not None:
                return operation
        return None

    def to_macros(self) -> list[Macro]:
        return [op.to_macro() for op in self.operations()]

    def to_json(self) -> str:
        payload = {
            "version": self.version,
            "app": self.app,
            "operations": [
                _operation_to_dict(op)
                for op in sorted(self._ops.values(), key=lambda op: op.id)
            ],
        }
        return json.dumps(payload, indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str, version: str = APP_MAP_VERSION) -> "AppMap":
        try:
            payload = json.loads(text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid app map JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("app map must be a JSON object")
        if payload.get("version") != version:
            raise ValueError(f"unsupported app map version {payload.get('version')!r}")
        app = payload.get("app")
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app map 'app' must be a non-empty string")
        entries = payload.get("operations")
        if not isinstance(entries, list):
            raise ValueError("app map 'operations' must be a list")
        app_map = cls(app=app, version=payload["version"])
        for entry in entries:
            app_map.add(_operation_from_dict(entry))
        return app_map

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

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "AppMap":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))


def mine_operations(
    app: str,
    recorded: list[list[str]],
    min_support: int = 2,
) -> AppMap:
    """Mine an AppMap from recorded action sequences.

    ``recorded`` holds action-sequence lists such as
    ``["launch com.app", "tap 100 200", "type 'hello'"]``. Identical
    sequences are grouped by hash and kept only when their support is at
    least ``min_support``; each kept group becomes one Operation whose name
    is derived from the app and its most common non-generic action, whose
    keywords are the distinctive typed texts, and whose steps are the parsed
    actions. Ordering is deterministic (sorted sequence keys, then ids).
    """
    if not isinstance(app, str) or not app.strip():
        raise ValueError("app must not be empty")
    if isinstance(min_support, bool) or not isinstance(min_support, int) or min_support < 1:
        raise ValueError("min_support must be a positive integer")
    groups: Counter[tuple[str, ...]] = Counter()
    for sequence in recorded:
        if not isinstance(sequence, (list, tuple)) or not sequence:
            raise ValueError("each recorded sequence must be a non-empty list")
        if not all(isinstance(action, str) and action.strip() for action in sequence):
            raise ValueError("recorded actions must be non-empty strings")
        groups[tuple(sequence)] += 1

    app_map = AppMap(app)
    used_ids: set[str] = set()
    for sequence in sorted(key for key, support in groups.items() if support >= min_support):
        support = groups[sequence]
        steps = tuple(_parse_action(action) for action in sequence)
        name = _operation_name(app, steps)
        digest = hashlib.sha1("\x1f".join(sequence).encode("utf-8")).hexdigest()[:8]
        op_id = f"{name}-{digest}"
        suffix = 2
        while op_id in used_ids:
            op_id = f"{name}-{digest}-{suffix}"
            suffix += 1
        used_ids.add(op_id)
        keywords = tuple(dict.fromkeys(
            step.package for step in steps if step.action == "type" and step.package
        ))
        app_map.add(Operation(
            id=op_id,
            app=app,
            name=name,
            keywords=keywords,
            steps=steps,
            description=f"Mined from {support} recordings on {app}.",
        ))
    return app_map


def _operation_name(app: str, steps: tuple[MacroStep, ...]) -> str:
    counts = Counter(
        step.action for step in steps if step.action not in _GENERIC_ACTIONS
    )
    if counts:
        action = min(counts, key=lambda a: (-counts[a], a))
        label = _ACTION_LABELS.get(action, action)
    else:
        label = "open"
    return f"{app}-{label}"


def _parse_action(action: str) -> MacroStep:
    tokens = action.strip().split()
    verb, rest = tokens[0], tokens[1:]
    if verb not in SUPPORTED_PHONE_ACTIONS:
        raise ValueError(f"unsupported recorded action {action!r}")
    if verb == "launch":
        if not rest:
            raise ValueError(f"launch needs a package: {action!r}")
        step = MacroStep(action="launch", package=" ".join(rest))
    elif verb in ("tap", "long_press", "scroll", "tap_text") and len(rest) == 2 and _is_int(rest[0]) and _is_int(rest[1]):
        step = MacroStep(action=verb, x=int(rest[0]), y=int(rest[1]))
    elif verb == "swipe":
        if len(rest) < 4 or not all(_is_int(tok) for tok in rest[:4]):
            raise ValueError(f"swipe needs x1 y1 x2 y2: {action!r}")
        x1, y1, x2, y2 = (int(tok) for tok in rest[:4])
        wait_ms = int(rest[4]) if len(rest) > 4 and _is_int(rest[4]) else 0
        step = MacroStep(action="swipe", x=x1, y=y1, wait_ms=wait_ms, package=f"{x2} {y2}")
    elif verb == "type":
        text = _strip_quotes(" ".join(rest))
        if not text:
            raise ValueError(f"type needs text: {action!r}")
        step = MacroStep(action="type", package=text)
    elif verb == "wait":
        if len(rest) != 1 or not _is_int(rest[0]):
            raise ValueError(f"wait needs milliseconds: {action!r}")
        step = MacroStep(action="wait", wait_ms=int(rest[0]))
    elif rest:
        step = MacroStep(action=verb, package=_strip_quotes(" ".join(rest)))
    else:
        step = MacroStep(action=verb)
    step.validate()
    return step


def _is_int(token: str) -> bool:
    try:
        int(token)
    except ValueError:
        return False
    return True


def _strip_quotes(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def _operation_to_dict(op: Operation) -> dict:
    return {
        "id": op.id,
        "app": op.app,
        "name": op.name,
        "keywords": list(op.keywords),
        "description": op.description,
        "steps": [
            {
                "action": step.action,
                "package": step.package,
                "x": step.x,
                "y": step.y,
                "wait_ms": step.wait_ms,
            }
            for step in op.steps
        ],
    }


def _operation_from_dict(entry: object) -> Operation:
    if not isinstance(entry, dict):
        raise ValueError("each operation must be an object")
    allowed = {"id", "app", "name", "keywords", "description", "steps"}
    extra = set(entry) - allowed
    if extra:
        raise ValueError(f"unknown operation fields {sorted(extra)}")
    for field in ("id", "app", "name", "steps"):
        if field not in entry:
            raise ValueError(f"operation missing field {field!r}")
    op_id, app, name = entry["id"], entry["app"], entry["name"]
    if not all(isinstance(value, str) for value in (op_id, app, name)):
        raise ValueError("operation id/app/name must be strings")
    keywords = entry.get("keywords", [])
    if not isinstance(keywords, (list, tuple)) or not all(
        isinstance(k, str) for k in keywords
    ):
        raise ValueError("operation keywords must be a list of strings")
    description = entry.get("description", "")
    if not isinstance(description, str):
        raise ValueError("operation description must be a string")
    raw_steps = entry["steps"]
    if not isinstance(raw_steps, list):
        raise ValueError("operation steps must be a list")
    return Operation(
        id=op_id,
        app=app,
        name=name,
        keywords=tuple(keywords),
        steps=tuple(_step_from_dict(raw) for raw in raw_steps),
        description=description,
    )
