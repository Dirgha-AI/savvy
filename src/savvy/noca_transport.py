"""NOCA controller transport: injectable authenticated HTTPS with typed errors.

The NOCA (NVIDIA Open Computer Agent, Apache-2.0) target VM serves Computer,
Browser and Terminal controller binaries over HTTPS, authenticated with a
service token and a CA the target trusts. This module implements a compatible
transport *interface* clean-room -- no NOCA code is copied -- so Savvy can talk
to those controllers through a plug instead of forking anything.

The transport is the only network-touching piece here. It is injected
everywhere else, defaults to stdlib ``urllib`` when a caller explicitly builds
:class:`UrllibNocaTransport`, and never logs the bearer token: representations
mask it, error messages carry method/path/status only, and response headers are
sanitized before they are stored.

Typed errors fail closed:
``auth_denied`` (HTTP 401/403), ``not_found`` (HTTP 404), ``timeout``,
``unreachable`` and ``bad_response``. Every other HTTP status is *data* -- a
:class:`NocaResponse` with its status code and body -- because NOCA treats
tool-level error statuses as results, not command failures.
"""
from __future__ import annotations

import hashlib
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

DEFAULT_TIMEOUT_S = 10.0
MAX_TIMEOUT_S = 120.0
MAX_BODY_BYTES = 8 * 1024 * 1024
#: Request methods the NOCA Lite protocol documents.
LITE_METHODS = frozenset({"GET", "POST", "DELETE"})
#: Response headers that could carry credentials; dropped before storage.
SENSITIVE_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "x-auth-token", "x-service-token", "x-api-key",
})


class NocaTransportError(RuntimeError):
    """Base for transport failures; ``code`` is the typed, stable name."""

    code = "transport_error"

    def __init__(self, message: str, *, method: str = "", path: str = "",
                 status: int | None = None) -> None:
        self.method = method
        self.path = path
        self.status = status
        detail = message
        if method or path:
            detail = f"{method} {path}: {message}".strip()
        if status is not None:
            detail += f" (HTTP {status})"
        super().__init__(detail)


class NocaAuthError(NocaTransportError):
    """The service rejected the token (HTTP 401/403)."""

    code = "auth_denied"


class NocaNotFound(NocaTransportError):
    """The service has no such route (HTTP 404)."""

    code = "not_found"


class NocaTimeout(NocaTransportError):
    """The request exceeded the bounded timeout."""

    code = "timeout"


class NocaUnreachable(NocaTransportError):
    """The service could not be reached at all."""

    code = "unreachable"


class NocaProtocolError(NocaTransportError):
    """The service answered with something that is not a valid response."""

    code = "bad_response"


def _bounded_timeout(value: float) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"timeout must be a number, got {value!r}") from exc
    if not 0 < timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT_S}], got {timeout}")
    return timeout


def sanitize_headers(headers) -> dict[str, str]:
    """Copy headers, dropping credential-bearing names and capping sizes."""
    safe: dict[str, str] = {}
    for key, value in dict(headers or {}).items():
        name = str(key)
        if name.lower() in SENSITIVE_HEADERS:
            continue
        safe[name] = str(value)[:4096]
    return safe


@dataclass(frozen=True)
class NocaResponse:
    """One HTTP answer: status, sanitized headers and raw body bytes."""

    status_code: int
    headers: dict[str, str]
    body: bytes = b""

    def __post_init__(self) -> None:
        if not isinstance(self.status_code, int) or isinstance(self.status_code, bool):
            raise TypeError("status_code must be an int")
        if not isinstance(self.body, (bytes, bytearray)):
            raise TypeError("body must be bytes")
        object.__setattr__(self, "body", bytes(self.body))
        object.__setattr__(self, "headers", sanitize_headers(self.headers))

    @property
    def ok(self) -> bool:
        """True for a 2xx status."""
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        """Body decoded as UTF-8 with replacement (never raises)."""
        return self.body.decode("utf-8", "replace")

    @property
    def sha256(self) -> str:
        """Content address of the body."""
        return hashlib.sha256(self.body).hexdigest()

    def json(self):
        """Parsed JSON body; ``NocaProtocolError`` when it is not JSON."""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise NocaProtocolError(
                "response body is not JSON", status=self.status_code
            ) from exc


@runtime_checkable
class NocaTransport(Protocol):
    """The injectable seam: one request -> one :class:`NocaResponse`."""

    def request(self, method: str, path: str, *,
                json_body: dict | None = None,
                params: dict[str, str] | None = None) -> NocaResponse:
        ...

    def close(self) -> None:
        ...


class UrllibNocaTransport:
    """Stdlib ``urllib`` transport; only built when a caller asks for it.

    ``base_url`` must be http(s) with no embedded credentials. The bearer token
    goes in the ``Authorization`` header only -- never in the URL, never in an
    error message -- and ``ca_path`` supplies the CA bundle for HTTPS
    verification (system CAs when omitted).
    """

    def __init__(self, base_url: str, token: str = "", ca_path: str | None = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        parts = urllib.parse.urlsplit(str(base_url))
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"base_url must be an absolute http(s) URL, got {base_url!r}")
        if parts.username is not None or parts.password is not None:
            raise ValueError("base_url must not embed credentials; pass token= instead")
        if parts.query or parts.fragment:
            raise ValueError("base_url must not carry a query or fragment")
        if ca_path is not None and parts.scheme != "https":
            raise ValueError("ca_path requires an https base_url")
        self.base_url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")
        )
        self.ca_path = ca_path
        self.timeout_s = _bounded_timeout(timeout_s)
        self._token = str(token or "")

    def __repr__(self) -> str:
        auth = "set" if self._token else "unset"
        ca = "custom" if self.ca_path else "system"
        return (f"UrllibNocaTransport(base_url={self.base_url!r}, auth={auth}, "
                f"ca={ca}, timeout_s={self.timeout_s})")

    __str__ = __repr__

    def _ssl_context(self) -> ssl.SSLContext:
        if self.ca_path:
            return ssl.create_default_context(cafile=self.ca_path)
        return ssl.create_default_context()

    def _url(self, path: str, params: dict[str, str] | None) -> str:
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError(f"path must start with '/', got {path!r}")
        if "\r" in path or "\n" in path:
            raise ValueError("path must not contain line breaks")
        url = self.base_url + path
        if params:
            if not isinstance(params, dict):
                raise TypeError("params must be a dict of strings")
            url += "?" + urllib.parse.urlencode({str(k): str(v) for k, v in params.items()})
        return url

    def request(self, method: str, path: str, *,
                json_body: dict | None = None,
                params: dict[str, str] | None = None) -> NocaResponse:
        verb = str(method or "").strip().upper()
        if verb not in LITE_METHODS:
            raise ValueError(f"method must be one of {sorted(LITE_METHODS)}, got {method!r}")
        url = self._url(path, params)
        headers = {"Accept": "application/json", "User-Agent": "savvy-noca/1"}
        data = None
        if json_body is not None:
            if not isinstance(json_body, dict):
                raise TypeError("json_body must be a dict")
            data = json.dumps(json_body, sort_keys=True).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(url, data=data, headers=headers, method=verb)
        context = self._ssl_context() if url.startswith("https://") else None
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout_s, context=context
            ) as response:
                body = response.read(MAX_BODY_BYTES)
                return NocaResponse(int(response.status), dict(response.headers), body)
        except urllib.error.HTTPError as exc:
            body = exc.read(MAX_BODY_BYTES) or b""
            status = int(exc.code)
            if status in (401, 403):
                raise NocaAuthError("service rejected the token", method=verb,
                                    path=path, status=status) from exc
            if status == 404:
                raise NocaNotFound("route not found", method=verb, path=path,
                                   status=status) from exc
            # Every other HTTP status is data: the tool answered, possibly badly.
            return NocaResponse(status, sanitize_headers(exc.headers), body)
        except (socket.timeout, TimeoutError) as exc:
            raise NocaTimeout("request timed out", method=verb, path=path) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise NocaTimeout("request timed out", method=verb, path=path) from exc
            raise NocaUnreachable("service unreachable", method=verb, path=path) from exc
        except OSError as exc:
            raise NocaUnreachable("service unreachable", method=verb, path=path) from exc

    def close(self) -> None:
        """No pooled connection to release; present for the Transport protocol."""
