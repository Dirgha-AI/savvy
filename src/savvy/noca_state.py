"""Observation binding for NOCA-style targets: route templates + state epochs.

Two fail-closed primitives shared by the Lite client and the Savvy adapter:

* :func:`resolve_pattern` resolves an exact catalog route first, then a
  ``{param}`` template route whose captured value must be 1-128 of
  ``[A-Za-z0-9_.:-]`` (``invalid_path`` otherwise, ``unknown_route`` when no
  template matches);
* :class:`StateIdTracker` issues a new epoch on every view/screenshot and
  accepts only the state_id from the current epoch for screen actions -- an
  older or never-issued id is refused as ``stale_state_id``.
"""
from __future__ import annotations

import re

from .noca_controllers import (
    InvalidPath,
    NocaControlError,
    Route,
    RouteCatalog,
    StateIdRequired,
    UnknownRoute,
    validate_method,
    validate_path,
)

#: NOCA path parameter values: 1-128 letters, digits, _, ., : or -.
PARAM_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class LiteError(NocaControlError):
    """Base for Lite session refusals."""

    code = "lite_error"


class SessionRunning(LiteError):
    code = "session_running"


class SessionExists(LiteError):
    code = "session_exists"


class NoSession(LiteError):
    code = "no_session"


class SessionTerminated(LiteError):
    code = "session_terminated"


class InvalidSessionId(LiteError):
    code = "invalid_session_id"


class StaleStateId(LiteError):
    """The state_id is older than the latest view (or never issued)."""

    code = "stale_state_id"


def resolve_pattern(catalog: RouteCatalog, service: str, method: str,
                    path: str) -> tuple[Route, dict[str, str]]:
    """Resolve an exact route first, then a ``{param}`` template route."""
    verb = validate_method(method)
    path = validate_path(path)
    try:
        return catalog.resolve(service, verb, path), {}
    except UnknownRoute:
        pass
    wanted = path.split("/")
    for route in catalog.for_service(service):
        if route.method != verb or "{" not in route.path:
            continue
        pattern = route.path.split("/")
        if len(pattern) != len(wanted):
            continue
        captured: dict[str, str] = {}
        matched = True
        for expected, actual in zip(pattern, wanted):
            if expected.startswith("{") and expected.endswith("}") and len(expected) > 2:
                captured[expected[1:-1]] = actual
            elif expected != actual:
                matched = False
                break
        if not matched:
            continue
        for name, value in captured.items():
            if not PARAM_RE.match(value):
                raise InvalidPath(
                    f"path parameter {name!r} must be 1-128 of [A-Za-z0-9_.:-]")
        return route, captured
    raise UnknownRoute(f"route not in catalog: {service} {verb} {path}")


class StateIdTracker:
    """Freshness epochs for state ids issued by views/screenshots.

    Every ``issue`` bumps the epoch; only the state_id issued at the current
    epoch is fresh. An id never issued in this session, or one superseded by
    a newer view, fails :meth:`check` with :class:`StaleStateId`.
    """

    def __init__(self) -> None:
        self._epoch = 0
        self._latest: str | None = None
        self._issued: dict[str, int] = {}

    @property
    def latest(self) -> str | None:
        return self._latest

    @property
    def epoch(self) -> int:
        return self._epoch

    def issue(self, state_id: str) -> int:
        if not isinstance(state_id, str) or not state_id.strip():
            raise ValueError("state_id must be a non-empty string")
        self._epoch += 1
        self._latest = state_id
        self._issued[state_id] = self._epoch
        return self._epoch

    def check(self, state_id: str | None) -> str:
        """Return the id when fresh, else raise a typed refusal."""
        if not isinstance(state_id, str) or not state_id.strip():
            raise StateIdRequired("screen action needs a state_id from a fresh view")
        epoch = self._issued.get(state_id)
        if epoch is None:
            raise StaleStateId(
                "state_id was not issued by a view in this session; capture one first")
        if epoch != self._epoch:
            raise StaleStateId(
                f"state_id is stale (epoch {epoch}, latest {self._epoch}); "
                "capture a fresh view first")
        return state_id
