"""Deterministic success-check predicates over app state.

A task's ``success`` is a JSON check (or ``{"all": [...]}`` / ``{"any": [...]}``
/ ``{"not": {...}}``) evaluated against the app's server-side state:

    {"path": "messages[id=m1].read", "op": "eq", "value": true}
    {"path": "sent[to=ops@northwind.example].subject", "op": "contains", "value": "Stock check"}
    {"path": "messages[id=m6]", "op": "absent"}

Path grammar: dotted names, ``name[key=value]`` filters a list of objects,
``name[]`` projects a list. Resolution always returns a list of values.
"""
from __future__ import annotations

import re

_SEGMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\[([^\]]*)\])?")


class PredicateError(ValueError):
    pass


def _segments(path: str) -> list[tuple[str, str | None]]:
    if not isinstance(path, str) or not path:
        raise PredicateError("path must be a non-empty string")
    out: list[tuple[str, str | None]] = []
    pos = 0
    while pos < len(path):
        if path[pos] == ".":
            pos += 1
            continue
        match = _SEGMENT.match(path, pos)
        if not match or match.start() != pos:
            raise PredicateError(f"bad path segment at {pos}: {path!r}")
        selector = match.group(2)
        if selector is not None and selector != "" and "=" not in selector:
            raise PredicateError(f"bad selector [{selector}] in {path!r}")
        out.append((match.group(1), selector))
        pos = match.end()
    if not out:
        raise PredicateError(f"empty path: {path!r}")
    return out


def resolve(state: dict, path: str) -> list:
    """Resolve ``path`` against ``state`` and return every matched value."""
    current: list = [state]
    for name, selector in _segments(path):
        nxt: list = []
        for container in current:
            if not isinstance(container, dict) or name not in container:
                continue
            value = container[name]
            if selector is None:
                nxt.append(value)
            elif selector == "":
                if isinstance(value, list):
                    nxt.extend(value)
            elif "=" in selector:
                key, expected = selector.split("=", 1)
                if isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict) and str(item.get(key)) == expected:
                            nxt.append(item)
            else:
                raise PredicateError(f"bad selector [{selector}] in {path!r}")
        current = nxt
    return current


def _subset(item: dict, expected: dict) -> bool:
    return all(item.get(k) == v for k, v in expected.items())


def _contains(value, expected) -> bool:
    if isinstance(value, str) and isinstance(expected, str):
        return expected in value
    if isinstance(value, list):
        return any(
            item == expected or (isinstance(item, dict) and isinstance(expected, dict) and _subset(item, expected))
            for item in value
        )
    if isinstance(value, dict) and isinstance(expected, dict):
        return _subset(value, expected)
    return value == expected


def check(state: dict, spec) -> bool:
    """Evaluate one check spec (or a list of checks, all of which must hold)."""
    if isinstance(spec, list):
        return all(check(state, sub) for sub in spec)
    if not isinstance(spec, dict):
        raise PredicateError("check must be an object")
    if "all" in spec:
        return all(check(state, sub) for sub in spec["all"])
    if "any" in spec:
        return any(check(state, sub) for sub in spec["any"])
    if "not" in spec:
        return not check(state, spec["not"])
    path = spec.get("path")
    op = spec.get("op")
    expected = spec.get("value")
    values = resolve(state, path)
    if op == "eq":
        return len(values) >= 1 and all(v == expected for v in values)
    if op == "ne":
        return len(values) >= 1 and all(v != expected for v in values)
    if op == "contains":
        return any(_contains(v, expected) for v in values)
    if op == "absent":
        return len(values) == 0
    if op == "exists":
        return len(values) >= 1
    if op == "count_eq":
        return len(values) == expected
    if op == "matches":
        return any(isinstance(v, dict) and isinstance(expected, dict) and _subset(v, expected) for v in values)
    raise PredicateError(f"unknown op: {op!r}")


def validate_spec(spec) -> list[str]:
    """Return a list of structural errors (empty when the spec is valid)."""
    errors: list[str] = []
    if isinstance(spec, list):
        if not spec:
            return ["check list must not be empty"]
        for i, sub in enumerate(spec):
            errors.extend(f"[{i}]: {e}" for e in validate_spec(sub))
        return errors
    if not isinstance(spec, dict):
        return ["check must be an object"]
    if "all" in spec:
        if not isinstance(spec["all"], list) or not spec["all"]:
            errors.append("'all' must be a non-empty list")
        else:
            for i, sub in enumerate(spec["all"]):
                errors.extend(f"all[{i}]: {e}" for e in validate_spec(sub))
        return errors
    if "any" in spec:
        if not isinstance(spec["any"], list) or not spec["any"]:
            errors.append("'any' must be a non-empty list")
        else:
            for i, sub in enumerate(spec["any"]):
                errors.extend(f"any[{i}]: {e}" for e in validate_spec(sub))
        return errors
    if "not" in spec:
        return validate_spec(spec["not"])
    if "path" not in spec:
        errors.append("missing 'path'")
    else:
        try:
            _segments(spec["path"])
        except PredicateError as exc:
            errors.append(str(exc))
    if spec.get("op") not in ("eq", "ne", "contains", "absent", "exists", "count_eq", "matches"):
        errors.append(f"unknown op: {spec.get('op')!r}")
    return errors
