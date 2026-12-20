"""Accessibility-tree element table and selector-free target resolution.

The browser fast path numbers the accessibility tree into one element table
(``ref`` 1..N) and gives every entry a deterministic ``id`` derived from its
normalized role and name. A recorded action can cite that ``id`` plus the
human-readable label/role; replay resolves the target against a fresh snapshot
without ever sending a CSS or XPath selector to the page.

Fail closed: ambiguous labels raise ``AmbiguousTarget`` and a missing target
raises ``TargetNotFound`` instead of guessing a nearby element.
"""
from __future__ import annotations

import hashlib
from typing import Any

__all__ = [
    "AmbiguousTarget",
    "TargetNotFound",
    "TargetResolutionError",
    "a11y_element_id",
    "flatten_ax_nodes",
    "normalize_text",
    "number_elements",
    "resolve_element",
    "snapshot_contains",
]


class TargetResolutionError(ValueError):
    """Base failure for selector-free target lookup."""


class TargetNotFound(TargetResolutionError):
    """No element in the current snapshot matches the requested target."""


class AmbiguousTarget(TargetResolutionError):
    """More than one element matches; refuse to guess."""


def normalize_text(value: Any) -> str:
    """Collapse whitespace and case-fold for stable comparison."""
    return " ".join(str(value or "").split()).casefold()


def _scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return ""


def a11y_element_id(role: Any, name: Any, occurrence: int = 0) -> str:
    """Deterministic id for an element's role+name, unique per occurrence."""
    key = normalize_text(role) + "\x00" + normalize_text(name)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    base = f"a11y-{digest}"
    return base if occurrence <= 0 else f"{base}-{occurrence + 1}"


def number_elements(raw_elements: list[Any]) -> list[dict]:
    """Normalize rows into a numbered table with stable ids (1..N)."""
    out: list[dict] = []
    seen: dict[tuple[str, str], int] = {}
    if not isinstance(raw_elements, (list, tuple)):
        return out
    for raw in raw_elements:
        if not isinstance(raw, dict):
            continue
        role = _scalar(raw.get("role")).strip()
        if not role:
            continue
        name = " ".join(_scalar(raw.get("name")).split())
        value = _scalar(raw.get("value"))
        enabled = raw.get("enabled")
        if enabled is None:
            enabled = not bool(raw.get("disabled", False))
        key = (normalize_text(role), normalize_text(name))
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        element = {
            "ref": len(out) + 1,
            "id": a11y_element_id(role, name, occurrence),
            "role": role,
            "name": name,
            "value": value,
            "enabled": bool(enabled),
        }
        backend = raw.get("backend_node_id", raw.get("backendNodeId"))
        if isinstance(backend, int) and not isinstance(backend, bool):
            element["backend_node_id"] = backend
        out.append(element)
    return out


def _ax_text(node: dict, key: str) -> str:
    field = node.get(key)
    if isinstance(field, dict):
        field = field.get("value")
    if field is None or isinstance(field, (dict, list)):
        return ""
    return " ".join(str(field).split())


_SKIP_ROLES = frozenset({
    "none", "generic", "inlinetextbox", "statictext", "linebreak", "ignored",
})
_INTERESTING_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio",
    "listbox", "option", "slider", "spinbutton", "menuitem", "tab", "switch",
    "heading", "img", "listitem", "row", "cell", "columnheader", "dialog",
    "status", "alert", "form", "navigation", "main", "banner", "contentinfo",
    "article", "region",
})


def flatten_ax_nodes(nodes: list[Any]) -> list[dict]:
    """Flatten CDP ``Accessibility.getFullAXTree`` nodes into a numbered table."""
    if not isinstance(nodes, list):
        return []
    by_id: dict[str, dict] = {}
    ordered: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        ordered.append(node)
        node_id = str(node.get("nodeId", ""))
        if node_id and node_id not in by_id:
            by_id[node_id] = node

    children: dict[str, list[str]] = {}
    child_ids: set[str] = set()
    for node in ordered:
        node_id = str(node.get("nodeId", ""))
        raw_children = node.get("childIds")
        if isinstance(raw_children, list):
            for child in raw_children:
                child_id = str(child)
                if child_id in by_id and child_id != node_id:
                    children.setdefault(node_id, []).append(child_id)
                    child_ids.add(child_id)
        parent = node.get("parentId")
        if parent is not None:
            parent_id = str(parent)
            if parent_id in by_id and parent_id != node_id and not isinstance(raw_children, list):
                children.setdefault(parent_id, []).append(node_id)
                child_ids.add(node_id)

    roots = [str(node.get("nodeId", "")) for node in ordered
             if str(node.get("nodeId", "")) not in child_ids]
    raw_out: list[dict] = []
    visited: set[str] = set()

    def emit(node: dict) -> None:
        if node.get("ignored") is True:
            return
        role = _ax_text(node, "role")
        if not role:
            return
        low = role.casefold()
        if low in _SKIP_ROLES:
            return
        name = _ax_text(node, "name")
        value = _ax_text(node, "value")
        if not name and not value and low not in _INTERESTING_ROLES:
            return
        enabled = True
        for prop in node.get("properties") or []:
            if not isinstance(prop, dict):
                continue
            pname = str(prop.get("name", "")).casefold()
            if pname in ("disabled", "aria-disabled"):
                pval = prop.get("value")
                if isinstance(pval, dict):
                    pval = pval.get("value")
                if pval is True or str(pval).casefold() == "true":
                    enabled = False
        row = {"role": role, "name": name, "value": value, "enabled": enabled}
        backend = node.get("backendDOMNodeId", node.get("backendNodeId"))
        if isinstance(backend, int) and not isinstance(backend, bool):
            row["backend_node_id"] = backend
        raw_out.append(row)

    def visit(node_id: str) -> None:
        if not node_id or node_id in visited:
            return
        visited.add(node_id)
        node = by_id.get(node_id)
        if node is None:
            return
        emit(node)
        for child_id in children.get(node_id, []):
            visit(child_id)

    for node_id in roots:
        visit(node_id)
    for node in ordered:
        node_id = str(node.get("nodeId", ""))
        if node_id:
            visit(node_id)
        else:
            emit(node)
    return number_elements(raw_out)


def resolve_element(elements: list[dict], *, a11y_id: str | None = None,
                    role: str | None = None, label: str | None = None) -> dict:
    """Resolve a selector-free target against a numbered element table."""
    rows = [row for row in elements if isinstance(row, dict)]
    if a11y_id:
        matches = [row for row in rows if row.get("id") == a11y_id]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise AmbiguousTarget(f"a11y id {a11y_id!r} matched {len(matches)} elements")
        if label is None and role is None:
            raise TargetNotFound(f"a11y id {a11y_id!r} is not in the current snapshot")
    if label is None and role is None:
        if a11y_id:
            raise TargetNotFound(f"a11y id {a11y_id!r} is not in the current snapshot")
        raise TargetNotFound("target needs an a11y id or label")
    want_role = normalize_text(role) if role is not None else None
    want_label = normalize_text(label) if label is not None else None
    matches = []
    for row in rows:
        if want_role is not None and normalize_text(row.get("role")) != want_role:
            continue
        if want_label is not None and normalize_text(row.get("name")) != want_label:
            continue
        matches.append(row)
    if not matches:
        detail = []
        if role is not None:
            detail.append(f"role={role!r}")
        if label is not None:
            detail.append(f"label={label!r}")
        raise TargetNotFound("no element matches " + ", ".join(detail or ["target"]))
    if len(matches) > 1:
        raise AmbiguousTarget(
            f"{len(matches)} elements match role={role!r}, label={label!r}; cite an a11y id")
    return matches[0]


def snapshot_contains(elements: list[dict], text: str, present: bool = True) -> bool:
    """True when ``text`` occurs (case-insensitive) in any name, value or role."""
    needle = normalize_text(text)
    found = False
    for row in elements:
        if not isinstance(row, dict):
            continue
        haystack = " ".join(
            str(row.get(key, "")) for key in ("role", "name", "value")).casefold()
        if needle and needle in haystack:
            found = True
            break
    return found if present else not found
