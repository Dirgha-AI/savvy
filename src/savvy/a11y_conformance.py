"""Shared conformance suite for cross-platform accessibility adapters.

Every adapter is run through the same canonical checks on its own
platform-shaped fixture: tree normalization, semantic role/name lookup,
stable refs/ids, honest unavailable behavior, bounded tree size, and the
observe-only gate-first session. Stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .a11y import (
    A11yAdapter,
    CanonicalTree,
    JsonTextTransport,
    ObserveOnlySession,
)
from .gate import GateDecision, Risk

EXPECTED_NODES: dict[str, str] = {
    "Documents": "window",
    "Save": "button",
    "Search": "input",
    "Status": "text",
    "Docs": "link",
    "Remember": "checkbox",
    "Disabled": "button",
    "Hidden": "text",
}
EXPECTED_BOUNDS: dict[str, tuple[int, int, int, int]] = {
    "Documents": (0, 0, 800, 600),
    "Save": (10, 10, 80, 24),
    "Search": (100, 10, 200, 24),
    "Status": (100, 40, 200, 20),
    "Docs": (10, 40, 80, 20),
    "Remember": (10, 70, 20, 20),
    "Disabled": (10, 100, 80, 24),
    "Hidden": (10, 130, 80, 20),
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one canonical adapter conformance check."""

    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class ConformanceReport:
    """All checks for one adapter/fixture pair."""

    adapter: str
    checks: tuple[CheckResult, ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(check for check in self.checks if not check.passed)

    def summary(self) -> str:
        passed = sum(1 for check in self.checks if check.passed)
        status = "PASS" if self.ok else "FAIL"
        lines = [f"{self.adapter}: {status} ({passed}/{len(self.checks)})"]
        for check in self.checks:
            mark = "ok" if check.passed else "FAIL"
            lines.append(f"  [{mark}] {check.name}: {check.detail}")
        return "\n".join(lines)


def _check_normalization(factory: Callable[..., A11yAdapter], fixture: object) -> str:
    adapter = factory(transport=JsonTextTransport(fixture))
    tree = adapter.snapshot()
    _require(isinstance(tree, CanonicalTree), "snapshot did not return CanonicalTree")
    _require(tree.available, f"tree unavailable: {tree.reason}")
    _require(tree.root is not None, "available tree has no root")
    _require(tree.node_count == len(EXPECTED_NODES),
             f"node_count {tree.node_count} != {len(EXPECTED_NODES)}")
    _require(tree.app == "Documents", f"app {tree.app!r} != 'Documents'")
    _require(tree.window == "Documents", f"window {tree.window!r} != 'Documents'")
    nodes = {node.name: node for node in tree.nodes()}
    _require(set(nodes) == set(EXPECTED_NODES),
             f"node names {sorted(nodes)} != {sorted(EXPECTED_NODES)}")
    for name, role in EXPECTED_NODES.items():
        node = nodes[name]
        _require(node.role == role, f"{name}: role {node.role!r} != {role!r}")
        _require(node.bounds == EXPECTED_BOUNDS[name],
                 f"{name}: bounds {node.bounds} != {EXPECTED_BOUNDS[name]}")
    _require({"visible", "enabled"} <= nodes["Save"].states,
             f"Save states missing visible/enabled: {nodes['Save'].states}")
    _require(nodes["Save"].actions == ("click",),
             f"Save actions {nodes['Save'].actions} != ('click',)")
    _require(nodes["Search"].value == "report",
             f"Search value {nodes['Search'].value!r} != 'report'")
    _require(set(nodes["Search"].actions) == {"focus", "set_value"},
             f"Search actions {nodes['Search'].actions}")
    _require(nodes["Status"].actions == (),
             f"Status actions {nodes['Status'].actions} != ()")
    _require(nodes["Remember"].actions == ("toggle",),
             f"Remember actions {nodes['Remember'].actions} != ('toggle',)")
    _require(nodes["Docs"].actions == ("click",),
             f"Docs actions {nodes['Docs'].actions} != ('click',)")
    _require("disabled" in nodes["Disabled"].states
             and "enabled" not in nodes["Disabled"].states,
             f"Disabled states {nodes['Disabled'].states}")
    _require("offscreen" in nodes["Hidden"].states
             and "visible" not in nodes["Hidden"].states,
             f"Hidden states {nodes['Hidden'].states}")
    for node in tree.nodes():
        for state in node.states:
            _require(state == state.casefold(), f"non-canonical state {state!r}")
        for action in node.actions:
            _require(action == action.casefold(), f"non-canonical action {action!r}")
    return f"{tree.node_count} nodes, roles/states/actions normalized"


def _check_lookup(factory: Callable[..., A11yAdapter], fixture: object) -> str:
    tree = factory(transport=JsonTextTransport(fixture)).snapshot()
    _require(tree.available, f"tree unavailable: {tree.reason}")
    _require(tree.find("save") is not None, "find('save') missed")
    _require(tree.find("  SAVE ").name == "Save", "find whitespace/casefold failed")
    search = tree.find("search", role="input")
    _require(search is not None and search.name == "Search",
             "role+name lookup failed for input/Search")
    _require(tree.find("Save", role="link") is None,
             "role filter matched wrong role")
    _require(tree.find("Disabled") is None,
             "disabled node should be hidden by default")
    _require(tree.find("Disabled", include_hidden=True).name == "Disabled",
             "include_hidden should find disabled node")
    _require(tree.find("Hidden") is None,
             "offscreen node should be hidden by default")
    _require(tree.find("Hidden", include_hidden=True).name == "Hidden",
             "include_hidden should find offscreen node")
    _require(tree.find("missing") is None, "missing name matched")
    _require(tree.find("") is None, "empty name matched")
    _require(tree.find("report") is not None
             and tree.find("report").name == "Search",
             "value fallback lookup failed")
    _require(tree.find_contains("stat") is not None
             and tree.find_contains("stat").name == "Status",
             "substring lookup failed")
    _require(tree.find_by_role("checkbox").name == "Remember",
             "find_by_role failed")
    return "exact name, value fallback, role filter, substring, hidden skip"


def _check_stable_refs(factory: Callable[..., A11yAdapter], fixture: object) -> str:
    adapter = factory(transport=JsonTextTransport(fixture))
    first = adapter.snapshot()
    second = adapter.snapshot()
    _require(first.available and second.available, "tree unavailable")
    sig1 = [(node.ref, node.id, node.role, node.name) for node in first.nodes()]
    sig2 = [(node.ref, node.id, node.role, node.name) for node in second.nodes()]
    _require(sig1 == sig2, "refs/ids changed between snapshots")
    refs = [node.ref for node in first.nodes()]
    _require(refs == list(range(1, len(refs) + 1)),
             f"refs not contiguous 1..N: {refs}")
    ids = [node.id for node in first.nodes()]
    _require(len(set(ids)) == len(ids), "duplicate node ids")
    fresh = factory(transport=JsonTextTransport(fixture)).snapshot()
    sig3 = [(node.ref, node.id, node.role, node.name) for node in fresh.nodes()]
    _require(sig1 == sig3, "refs/ids differ for a fresh adapter on same fixture")
    _require(adapter.reads == 2, f"expected 2 reads, got {adapter.reads}")
    return f"{len(refs)} stable refs/ids"


def _check_unavailable(factory: Callable[..., A11yAdapter], fixture: object) -> str:
    absent = factory(transport=None).snapshot()
    _require(not absent.available, "absent backend reported available")
    _require(absent.root is None and absent.node_count == 0,
             "absent backend invented nodes")
    _require("unavailable" in absent.reason, f"reason lacks unavailable: {absent.reason!r}")
    _require(absent.nodes() == (), "unavailable tree has nodes")
    _require(absent.find("Save") is None, "unavailable tree lookup returned node")
    _require(absent.ref(1) is None, "unavailable tree ref returned node")
    _require("unavailable" in absent.summary(), "unavailable summary not honest")

    failed = factory(
        transport=JsonTextTransport(error=RuntimeError("bus down"))
    ).snapshot()
    _require(not failed.available, "transport error reported available")
    _require("bus down" in failed.reason, f"transport error lost: {failed.reason!r}")

    malformed = factory(transport=JsonTextTransport("not json")).snapshot()
    _require(not malformed.available, "malformed payload reported available")
    _require("malformed" in malformed.reason,
             f"malformed reason missing: {malformed.reason!r}")
    return "absent/error/malformed all honestly unavailable"


def _check_bounded(factory: Callable[..., A11yAdapter], fixture: object,
                   oversized_fixture: object) -> str:
    bounded = factory(
        transport=JsonTextTransport(oversized_fixture), max_nodes=3
    ).snapshot()
    _require(bounded.available, f"bounded tree unavailable: {bounded.reason}")
    _require(bounded.truncated, "max_nodes truncation not recorded")
    _require(bounded.node_count == 3, f"node_count {bounded.node_count} != 3")
    _require(len(bounded.nodes()) == 3, "nodes() exceeded max_nodes")
    _require([node.ref for node in bounded.nodes()] == [1, 2, 3],
             "bounded refs not 1..max_nodes")
    _require(any("max_nodes" in warning for warning in bounded.warnings),
             f"missing max_nodes warning: {bounded.warnings}")

    shallow = factory(
        transport=JsonTextTransport(fixture), max_depth=0
    ).snapshot()
    _require(shallow.available, f"shallow tree unavailable: {shallow.reason}")
    _require(shallow.truncated, "max_depth truncation not recorded")
    _require(shallow.node_count == 1, f"max_depth=0 count {shallow.node_count} != 1")
    _require(any("max_depth" in warning for warning in shallow.warnings),
             f"missing max_depth warning: {shallow.warnings}")
    return "max_nodes=3 -> 3 nodes; max_depth=0 -> root only"


def _check_observe_only(factory: Callable[..., A11yAdapter], fixture: object) -> str:
    transport = JsonTextTransport(fixture)
    adapter = factory(transport=transport)
    session = ObserveOnlySession(adapter)
    tree = session.observe()
    _require(tree.available, f"tree unavailable: {tree.reason}")
    _require(transport.calls == 1, f"observe calls {transport.calls} != 1")
    _require(session.find("Save") is not None, "session find failed")
    proposal = session.propose("click", ref=2)
    _require(proposal.executed is False, "proposal marked executed")
    _require(proposal.risk is Risk.WRITE, f"click risk {proposal.risk}")
    _require(proposal.decision is GateDecision.ALLOW,
             f"click decision {proposal.decision}")
    blocked = session.propose("type", text="password: hunter2")
    _require(blocked.executed is False, "blocked proposal marked executed")
    _require(blocked.decision is GateDecision.BLOCK,
             f"credential decision {blocked.decision}")
    confirm = session.propose("click", text="delete file")
    _require(confirm.executed is False, "confirm proposal marked executed")
    _require(confirm.decision is GateDecision.CONFIRM,
             f"destructive click decision {confirm.decision}")
    _require(transport.calls == 1, "propose unexpectedly read transport")
    for method in ("click", "type", "press", "invoke", "perform", "act"):
        _require(not hasattr(adapter, method),
                 f"adapter unexpectedly exposes actuation method {method!r}")
        _require(not hasattr(session, method),
                 f"session unexpectedly exposes actuation method {method!r}")
    return "gate-first proposals, executed=False, no actuation methods"


def run_conformance(adapter_factory: Callable[..., A11yAdapter],
                    fixture: object,
                    oversized_fixture: object, *,
                    expected_source: str | None = None) -> ConformanceReport:
    """Run the same canonical checks against one adapter/fixture pair."""
    adapter_name = expected_source or getattr(
        adapter_factory, "name",
        getattr(adapter_factory, "__name__", "adapter"),
    )
    checks: list[CheckResult] = []
    runners: tuple[tuple[str, Callable[[], str]], ...] = (
        ("normalization", lambda: _check_normalization(adapter_factory, fixture)),
        ("role_name_lookup", lambda: _check_lookup(adapter_factory, fixture)),
        ("stable_refs_ids", lambda: _check_stable_refs(adapter_factory, fixture)),
        ("absent_backend_unavailable",
         lambda: _check_unavailable(adapter_factory, fixture)),
        ("bounded_tree_size",
         lambda: _check_bounded(adapter_factory, fixture, oversized_fixture)),
        ("observe_only_gate_first",
         lambda: _check_observe_only(adapter_factory, fixture)),
    )
    for name, runner in runners:
        try:
            detail = runner()
            checks.append(CheckResult(name=name, passed=True, detail=detail))
        except Exception as exc:  # record every check; never abort the report
            checks.append(CheckResult(
                name=name,
                passed=False,
                detail=f"{type(exc).__name__}: {exc}",
            ))
    return ConformanceReport(adapter=adapter_name, checks=tuple(checks))
