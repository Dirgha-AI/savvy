"""Catalog-driven NOCA controller clients: computer, browser and terminal.

The NOCA agent enforces a strict route allowlist from the target's tool
catalog (``{"version": 2, "tools": [{name, service, method, path, mutating,
available, description}]}``). This module implements that contract clean-room
(Apache-2.0 interface studied, no NOCA code copied):

* :class:`RouteCatalog` parses the catalog, rejects duplicate routes and
  resolves exactly one ``(service, method, path)`` entry.
* :func:`validate_path` rejects traversal and smuggling (``..`` segments,
  encoded separators, ``//``, backslashes, query strings, control characters)
  *before* anything is dispatched.
* :class:`NocaController` dispatches only catalog-listed routes, tags mutating
  routes, refuses them without explicit approval, requires a ``state_id`` for
  computer screen actions, and content-addresses response/screenshot
  artifacts with SHA-256.
* :class:`ArtifactStore` writes artifacts under their digest (atomic replace,
  deduplicated) so a receipt can name evidence by hash only.

Fail closed: an unknown route, an unavailable route, a bad path or a missing
``state_id`` raises a typed :class:`NocaControlError` and the injected
transport is never called.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .noca_transport import NocaResponse, NocaTransport

SERVICES = ("computer", "browser", "terminal")
LITE_METHODS = frozenset({"GET", "POST", "DELETE"})
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_KEYS = ("screenshot", "image", "png", "data")


def health_paths(service: str) -> tuple[str, ...]:
    """The documented health routes: computer has live+ready, others one."""
    if service not in SERVICES:
        raise ValueError(f"service must be one of {SERVICES}, got {service!r}")
    if service == "computer":
        return ("/health/live", "/health/ready")
    return ("/health",)


class NocaControlError(RuntimeError):
    """Base for controller refusals; ``code`` is the stable typed name."""

    code = "control_error"


class CatalogError(NocaControlError):
    """The tool catalog is malformed or ambiguous."""

    code = "invalid_catalog"


class InvalidPath(NocaControlError):
    """The path is not a plain service-relative route."""

    code = "invalid_path"


class InvalidMethod(NocaControlError):
    """The method is not one the NOCA Lite protocol documents."""

    code = "invalid_method"


class UnknownRoute(NocaControlError):
    """No catalog entry matches this service/method/path."""

    code = "unknown_route"


class RouteUnavailable(NocaControlError):
    """The catalog lists the route but marks it unavailable."""

    code = "route_unavailable"


class MutatingRouteDenied(NocaControlError):
    """A mutating route was requested without explicit approval."""

    code = "mutating_requires_approval"


class StateIdRequired(NocaControlError):
    """A computer screen action needs the ``state_id`` from a fresh view."""

    code = "state_id_required"


class ArtifactError(NocaControlError):
    """An artifact could not be stored or read back safely."""

    code = "artifact_error"


# -- path and method validation ---------------------------------------------

def validate_path(path: str) -> str:
    """Return ``path`` unchanged when it is safe, else raise :class:`InvalidPath`.

    A NOCA service path is a plain absolute route (``/v1/computer/state``).
    Anything that could address a different resource after normalization --
    traversal segments, encoded separators or dots, duplicate slashes,
    backslashes, query/fragment text, control characters -- is rejected here,
    before the allowlist is even consulted.
    """
    if not isinstance(path, str) or not path:
        raise InvalidPath("path must be a non-empty string")
    if not path.startswith("/"):
        raise InvalidPath("path must start with '/'")
    if path.startswith("//"):
        raise InvalidPath("path must not start with '//'")
    if "\\" in path:
        raise InvalidPath("path must not contain a backslash")
    if "?" in path or "#" in path:
        raise InvalidPath("path must not carry a query or fragment; pass params instead")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path):
        raise InvalidPath("path must not contain control characters")
    lowered = path.lower()
    for encoded in ("%2e", "%2f", "%5c", "%00"):
        if encoded in lowered:
            raise InvalidPath(f"path must not contain encoded separator or dot ({encoded})")
    unquoted = urllib.parse.unquote(path)
    if "\\" in unquoted or "//" in unquoted or "://" in unquoted:
        raise InvalidPath("path normalizes to a forbidden form")
    if any(segment in (".", "..") for segment in unquoted.split("/")):
        raise InvalidPath("path must not contain '.' or '..' segments")
    return path


def validate_method(method: str) -> str:
    """Upper-case a documented Lite method or raise :class:`InvalidMethod`."""
    verb = str(method or "").strip().upper()
    if verb not in LITE_METHODS:
        raise InvalidMethod(f"method must be one of {sorted(LITE_METHODS)}, got {method!r}")
    return verb


# -- catalog ---------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    """One catalog tool: the only routes a controller may dispatch."""

    name: str
    service: str
    method: str
    path: str
    mutating: bool = False
    available: bool = True
    description: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise CatalogError("route name must be a non-empty string")
        if not isinstance(self.service, str) or not self.service.strip():
            raise CatalogError(f"route {self.name!r}: service must be a non-empty string")
        object.__setattr__(self, "method", validate_method(self.method))
        validate_path(self.path)
        if not isinstance(self.mutating, bool):
            raise CatalogError(f"route {self.name!r}: mutating must be a bool")
        if not isinstance(self.available, bool):
            raise CatalogError(f"route {self.name!r}: available must be a bool")


class RouteCatalog:
    """The parsed allowlist. Resolution is exact and never falls back."""

    VERSION = 2

    def __init__(self, tools: Iterable[Mapping[str, Any]], version: int = VERSION) -> None:
        if version != self.VERSION:
            raise CatalogError(f"unsupported catalog version {version!r}; expected {self.VERSION}")
        if isinstance(tools, (str, bytes, Mapping)):
            raise CatalogError("tools must be an iterable of tool objects")
        routes: list[Route] = []
        by_key: dict[tuple[str, str, str], Route] = {}
        by_name: dict[str, Route] = {}
        for entry in tools:
            if not isinstance(entry, Mapping):
                raise CatalogError(f"tool entries must be objects, got {type(entry).__name__}")
            missing = [key for key in ("name", "service", "method", "path") if key not in entry]
            if missing:
                raise CatalogError(f"tool entry missing {missing}: {dict(entry)!r}")
            route = Route(
                name=str(entry["name"]),
                service=str(entry["service"]),
                method=str(entry["method"]),
                path=str(entry["path"]),
                mutating=bool(entry.get("mutating", False)),
                available=bool(entry.get("available", True)),
                description=str(entry.get("description", "")),
                raw=dict(entry),
            )
            key = (route.service, route.method, route.path)
            if key in by_key:
                raise CatalogError(f"duplicate route {route.service} {route.method} {route.path}")
            if route.name in by_name:
                raise CatalogError(f"duplicate route name {route.name!r}")
            by_key[key] = route
            by_name[route.name] = route
            routes.append(route)
        self.version = version
        self._routes = tuple(routes)
        self._by_key = by_key
        self._by_name = by_name

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "RouteCatalog":
        """Parse the ``sandbox tools`` payload (``{"version", "tools"}``)."""
        if not isinstance(payload, Mapping):
            raise CatalogError(f"catalog payload must be an object, got {type(payload).__name__}")
        if "tools" not in payload:
            raise CatalogError("catalog payload has no 'tools'")
        return cls(payload["tools"], version=payload.get("version", cls.VERSION))

    @property
    def routes(self) -> tuple[Route, ...]:
        return self._routes

    def for_service(self, service: str) -> tuple[Route, ...]:
        return tuple(route for route in self._routes if route.service == service)

    def by_name(self, name: str) -> Route:
        try:
            return self._by_name[name]
        except KeyError:
            raise UnknownRoute(f"no catalog route named {name!r}") from None

    def resolve(self, service: str, method: str, path: str) -> Route:
        """Exactly one catalog entry for the triple, else ``UnknownRoute``."""
        verb = validate_method(method)
        path = validate_path(path)
        try:
            return self._by_key[(service, verb, path)]
        except KeyError:
            raise UnknownRoute(
                f"route not in catalog: {service} {verb} {path}"
            ) from None


# -- content-addressed artifacts -------------------------------------------

@dataclass(frozen=True)
class Artifact:
    """Evidence stored by content address: digest, size, media type, path."""

    digest: str
    size: int
    media_type: str
    path: str


class ArtifactStore:
    """Content-addressed artifact directory: ``<root>/<aa>/<sha256>``.

    Identical bytes are written once (deduplicated); writes are atomic
    (temp file in the same directory, then ``os.replace``) so a crash never
    leaves a partial artifact under a digest.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, data: bytes, media_type: str = "application/octet-stream") -> Artifact:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("artifact data must be bytes")
        payload = bytes(data)
        if len(payload) > MAX_ARTIFACT_BYTES:
            raise ArtifactError(
                f"artifact is {len(payload)} bytes; limit is {MAX_ARTIFACT_BYTES}")
        digest = hashlib.sha256(payload).hexdigest()
        target = self.root / digest[:2] / digest
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(payload)
                os.replace(temporary, target)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        return Artifact(digest=digest, size=len(payload), media_type=media_type,
                        path=str(target))

    def get(self, digest: str) -> bytes:
        if not isinstance(digest, str) or not _DIGEST.match(digest):
            raise ArtifactError(f"not a SHA-256 digest: {digest!r}")
        path = self.root / digest[:2] / digest
        try:
            return path.read_bytes()
        except OSError as exc:
            raise ArtifactError(f"artifact {digest} is not stored") from exc


# -- dispatch result -------------------------------------------------------

@dataclass(frozen=True)
class NocaResult:
    """One dispatched controller call: envelope metadata plus evidence hashes."""

    service: str
    method: str
    path: str
    route: str
    mutating: bool
    status_code: int
    headers: Mapping[str, str]
    body: bytes
    body_sha256: str
    session_id: str = ""
    seq: int | None = None
    response_artifact: Artifact | None = None
    screen_artifact: Artifact | None = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        """Parsed JSON body (raises ``ValueError`` when it is not JSON)."""
        return json.loads(self.body.decode("utf-8"))

    @property
    def envelope(self) -> dict[str, Any] | None:
        """The NOCA response envelope when the body is a JSON object."""
        try:
            payload = self.json()
        except (UnicodeDecodeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None


def _envelope_meta(body: bytes) -> tuple[str, int | None]:
    """``session_id``/``seq`` from a NOCA envelope body, else defaults."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "", None
    if not isinstance(payload, dict):
        return "", None
    session_id = payload.get("session_id")
    seq = payload.get("seq")
    return (
        session_id if isinstance(session_id, str) else "",
        seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
    )


def decode_image_payload(value: str) -> bytes | None:
    """Base64 (optionally a data URL) image payload -> PNG bytes, else None."""
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("data:"):
        _, _, value = value.partition(",")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise NocaControlError("image payload is not valid base64") from exc
    return raw if raw.startswith(PNG_SIGNATURE) else None


def extract_image(response: NocaResponse) -> bytes | None:
    """The PNG carried by a response: raw body or a JSON image field."""
    if response.body.startswith(PNG_SIGNATURE):
        return response.body
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    candidates = [payload]
    for wrapper in ("body", "result", "data"):
        nested = payload.get(wrapper)
        if isinstance(nested, dict):
            candidates.append(nested)
    for candidate in candidates:
        for key in _IMAGE_KEYS:
            image = decode_image_payload(candidate.get(key))
            if image is not None:
                return image
    return None


# -- controller ------------------------------------------------------------

class NocaController:
    """One NOCA service (computer/browser/terminal) over an injected transport.

    Every dispatch goes through the catalog allowlist, the mutating-route tag
    and (for computer screen actions) the ``state_id`` requirement. Responses
    are evidence: the body hash is always computed and, when an
    :class:`ArtifactStore` is injected, the response and any screenshot are
    stored by content address.
    """

    def __init__(self, service: str, transport: NocaTransport,
                 catalog: RouteCatalog, artifacts: ArtifactStore | None = None) -> None:
        if service not in SERVICES:
            raise ValueError(f"service must be one of {SERVICES}, got {service!r}")
        if not isinstance(catalog, RouteCatalog):
            raise TypeError("catalog must be a RouteCatalog")
        self.service = service
        self.transport = transport
        self.catalog = catalog
        self.artifacts = artifacts

    def __repr__(self) -> str:
        return (f"NocaController(service={self.service!r}, "
                f"routes={len(self.catalog.for_service(self.service))}, "
                f"artifacts={'on' if self.artifacts else 'off'})")

    def routes(self) -> tuple[Route, ...]:
        return self.catalog.for_service(self.service)

    def health_paths(self) -> tuple[str, ...]:
        """The documented health routes for this service."""
        return health_paths(self.service)

    def health(self) -> dict[str, Any]:
        """One attempt per health route (never a retry storm)."""
        checks: list[dict[str, Any]] = []
        for path in self.health_paths():
            try:
                response = self.transport.request("GET", path)
            except Exception as exc:  # a health probe reports, never raises
                code = getattr(exc, "code", type(exc).__name__)
                checks.append({"path": path, "ok": False, "error": code})
                continue
            checks.append({"path": path, "ok": response.ok,
                           "status": response.status_code})
        return {"service": self.service,
                "ok": all(check["ok"] for check in checks),
                "checks": checks}

    def requires_state_id(self, route: Route) -> bool:
        """Screen actions need a state_id: catalog flag, else computer mutators."""
        flag = route.raw.get("requires_state_id")
        if isinstance(flag, bool):
            return flag
        return self.service == "computer" and route.mutating

    def send(self, method: str, path: str, *,
             json_body: Mapping[str, Any] | None = None,
             params: Mapping[str, str] | None = None,
             state_id: str | None = None,
             approved: bool = False) -> NocaResult:
        """Dispatch one allowlisted route or raise before touching the network."""
        verb = validate_method(method)
        path = validate_path(path)
        route = self.catalog.resolve(self.service, verb, path)
        if not route.available:
            raise RouteUnavailable(f"route {route.name!r} is marked unavailable")
        if route.mutating and not approved:
            raise MutatingRouteDenied(
                f"route {route.name!r} mutates state; pass approved=True after the gate")
        body: dict[str, Any] | None = None
        if json_body is not None:
            if not isinstance(json_body, Mapping):
                raise TypeError("json_body must be a mapping")
            body = dict(json_body)
        if state_id is not None:
            if not isinstance(state_id, str) or not state_id.strip():
                raise ValueError("state_id must be a non-empty string")
            if body is not None and "state_id" in body and body["state_id"] != state_id:
                raise ValueError("state_id argument conflicts with the body's state_id")
            body = {**(body or {}), "state_id": state_id}
        if self.requires_state_id(route) and not (body or {}).get("state_id"):
            raise StateIdRequired(
                f"route {route.name!r} is a screen action; fetch a state_id first")
        response = self.transport.request(
            verb, path, json_body=body,
            params={str(k): str(v) for k, v in params.items()} if params else None,
        )
        response_artifact = screen_artifact = None
        if self.artifacts is not None:
            if response.body:
                response_artifact = self.artifacts.put(response.body, "application/json")
            image = extract_image(response)
            if image is not None:
                screen_artifact = self.artifacts.put(image, "image/png")
        session_id, seq = _envelope_meta(response.body)
        return NocaResult(
            service=self.service,
            method=verb,
            path=path,
            route=route.name,
            mutating=route.mutating,
            status_code=response.status_code,
            headers=dict(response.headers),
            body=response.body,
            body_sha256=response.sha256,
            session_id=session_id,
            seq=seq,
            response_artifact=response_artifact,
            screen_artifact=screen_artifact,
        )
