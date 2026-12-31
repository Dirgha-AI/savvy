"""iOS driver over the WebDriverAgent (WDA) HTTP API (PhoneGo patterns, MIT).

WebDriverAgent is a JSON-over-HTTP server that Xcode launches on the phone
(``http://localhost:8100`` by default). This module speaks that dialect
through an injectable :class:`HttpTransport`, so importing it opens no socket
and tests never touch a network.

Two coordinate spaces, kept apart on purpose:

* **Logical points** - what WDA reports in ``window/size`` and expects in
  every gesture endpoint (e.g. 390x844 on an iPhone).
* **Physical pixels** - what a screenshot actually contains (e.g. 1170x2532
  on the same phone, i.e. 3x). :meth:`WdaClient.screenshot_size` reads the
  PNG header and :meth:`WdaClient.to_physical` converts points to pixels.

Phone actions carry normalized 0-1000 coordinates (see ``savvy.devices``);
:meth:`WdaClient.tap` and :meth:`WdaClient.swipe` map them onto logical points
with the same integer formula ``PhoneAction.to_adb`` uses for Android.

Fail closed: the stdlib :class:`UrllibTransport` exists but is only built when
a caller explicitly constructs it.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import struct
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Protocol, runtime_checkable

DEFAULT_BASE_URL = "http://localhost:8100"
DEFAULT_TIMEOUT_S = 10.0
NORMALIZED_MAX = 1000
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9][A-Za-z0-9_-]*)+$")


class WdaError(RuntimeError):
    """A WDA request failed; carries the endpoint path and HTTP status."""

    def __init__(self, method: str, path: str, status: int | None = None,
                 detail: str = ""):
        self.method = method
        self.path = path
        self.status = status
        self.detail = detail
        message = f"{method} {path} failed"
        if status is not None:
            message += f" (HTTP {status})"
        if detail:
            message += f": {detail}"
        super().__init__(message)


class WdaNotReady(WdaError):
    """WDA is unreachable or its ``/status`` reports a missing/not-ready server."""


@runtime_checkable
class HttpTransport(Protocol):
    """Minimal JSON transport: method + absolute path + optional body -> dict."""

    def request(self, method: str, path: str,
                json_body: dict | None = None) -> dict:
        ...


class UrllibTransport:
    """Stdlib HTTP transport (10 s timeout). Only built when asked for."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL,
                 timeout_s: float = DEFAULT_TIMEOUT_S):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def request(self, method: str, path: str,
                json_body: dict | None = None) -> dict:
        url = self.base_url + (path if path.startswith("/") else "/" + path)
        headers = {"Accept": "application/json"}
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read() or b""
            detail = body.decode("utf-8", "replace")[:500]
            raise WdaError(method, path, exc.code, detail) from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise WdaNotReady(method, path, None,
                              f"WDA unreachable: {reason}") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WdaError(method, path, None, f"invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise WdaError(method, path, None,
                           f"expected JSON object, got {type(payload).__name__}")
        return payload


def _png_size(data: bytes) -> tuple[int, int]:
    """Width/height from a PNG IHDR chunk (physical pixels)."""
    if (len(data) < 24 or data[:8] != _PNG_SIGNATURE
            or data[12:16] != b"IHDR"):
        raise ValueError("not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def parse_source_elements(xml: str) -> list[dict]:
    """Flatten WDA page source XML into ref-addressable logical-point elements.

    Nodes without numeric x/y/width/height are skipped, as are nodes marked
    ``visible="false"``. Bounds are ``[x, y, width, height]`` in logical points
    (the same space WDA gestures use), matching the Android element schema.
    """
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise WdaError("GET", "source", None, f"malformed page source XML: {exc}") from exc
    out: list[dict] = []
    for node in root.iter():
        if str(node.get("visible", "true")).strip().lower() == "false":
            continue
        try:
            x = int(node.get("x", ""))
            y = int(node.get("y", ""))
            width = int(node.get("width", ""))
            height = int(node.get("height", ""))
        except ValueError:
            continue
        if width <= 0 or height <= 0:
            continue
        raw_type = node.get("type") or node.tag
        role = raw_type[len("XCUIElementType"):] if raw_type.startswith("XCUIElementType") else raw_type
        name = (node.get("label") or node.get("name") or node.get("value") or "")
        out.append({
            "ref": len(out) + 1,
            "role": role,
            "name": name,
            "bounds": [x, y, width, height],
            "enabled": str(node.get("enabled", "true")).strip().lower() == "true",
        })
    return out


class WdaClient:
    """WDA session client: gestures in logical points, screenshots in pixels."""

    def __init__(self, transport: HttpTransport, base_session_id: str):
        self._transport = transport
        self.base_session_id = base_session_id

    # -- plumbing ---------------------------------------------------------
    def _session_path(self, suffix: str) -> str:
        return f"/session/{self.base_session_id}/{suffix.lstrip('/')}"

    def _request(self, method: str, path: str,
                 json_body: dict | None = None) -> dict:
        return self._transport.request(method, path, json_body)

    @staticmethod
    def _check_error(method: str, path: str, value: object) -> None:
        if isinstance(value, dict) and value.get("error"):
            detail = str(value.get("error"))
            message = value.get("message")
            if message:
                detail += f": {message}"
            raise WdaError(method, path, None, detail)

    def _value(self, method: str, path: str,
               json_body: dict | None = None) -> object:
        """Read an endpoint's ``value``; error payloads and null raise."""
        response = self._request(method, path, json_body)
        value = response.get("value")
        self._check_error(method, path, value)
        if value is None:
            raise WdaError(method, path, None, "response has no 'value'")
        return value

    def _action(self, method: str, path: str,
                json_body: dict | None = None) -> None:
        """Run an action endpoint; success may return a null/empty value."""
        response = self._request(method, path, json_body)
        self._check_error(method, path, response.get("value"))

    # -- server -----------------------------------------------------------
    def status(self) -> dict:
        """GET /status; the server's value object, or WdaNotReady."""
        response = self._request("GET", "/status")
        value = response.get("value")
        if not isinstance(value, dict):
            raise WdaNotReady("GET", "/status", None,
                              "status response has no value object")
        if value.get("ready") is False or value.get("state") == "failure":
            raise WdaNotReady("GET", "/status", None,
                              f"WDA not ready: {value.get('state', 'unknown')}")
        return value

    # -- reads ------------------------------------------------------------
    def window_size(self) -> tuple[int, int]:
        """Logical points, e.g. (390, 844) - not screenshot pixels."""
        path = self._session_path("window/size")
        value = self._value("GET", path)
        try:
            return int(value["width"]), int(value["height"])  # type: ignore[index]
        except (KeyError, TypeError, ValueError) as exc:
            raise WdaError("GET", path, None,
                           "window/size missing width/height") from exc

    def screenshot(self) -> bytes:
        """Raw PNG bytes at the device's physical resolution."""
        path = self._session_path("screenshot")
        value = self._value("GET", path)
        if not isinstance(value, str):
            raise WdaError("GET", path, None, "screenshot value is not base64 text")
        try:
            return base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WdaError("GET", path, None, f"bad base64 screenshot: {exc}") from exc

    def screenshot_size(self) -> tuple[int, int]:
        """Physical pixels of the last screenshot (e.g. (1170, 2532))."""
        return _png_size(self.screenshot())

    def scale_factor(self) -> float:
        """Physical pixels per logical point (mean of both axes; 3.0 on Retina)."""
        width, height = self.window_size()
        pixel_width, pixel_height = self.screenshot_size()
        if width <= 0 or height <= 0:
            return 1.0
        return ((pixel_width / width) + (pixel_height / height)) / 2.0

    def to_physical(self, x: int, y: int) -> tuple[int, int]:
        """Logical point -> physical screenshot pixel."""
        width, height = self.window_size()
        pixel_width, pixel_height = self.screenshot_size()
        fx = pixel_width / width if width > 0 else 1.0
        fy = pixel_height / height if height > 0 else 1.0
        return int(round(x * fx)), int(round(y * fy))

    def source(self) -> str:
        """Page source XML for the current screen."""
        path = self._session_path("source")
        value = self._value("GET", path)
        if not isinstance(value, str):
            raise WdaError("GET", path, None, "source value is not text")
        return value

    # -- gestures (normalized 0-1000 in, logical points out) ---------------
    @staticmethod
    def _to_points(normalized: int, dimension: int) -> int:
        if dimension <= 0:
            return 0
        return max(0, min(dimension - 1,
                          int(normalized) * dimension // NORMALIZED_MAX))

    def tap(self, rx: int, ry: int) -> None:
        width, height = self.window_size()
        self._action("POST", self._session_path("wda/tap/0"), {
            "x": self._to_points(rx, width),
            "y": self._to_points(ry, height),
        })

    def tap_point(self, x: int, y: int) -> None:
        """Tap absolute logical points (for element bounds centers)."""
        for label, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative integer, got {value!r}")
        self._action("POST", self._session_path("wda/tap/0"), {"x": x, "y": y})

    def long_press(self, rx: int, ry: int, duration_ms: int = 600) -> None:
        """Long-press normalized (0-1000) coordinates through W3C touch actions."""
        width, height = self.window_size()
        self._hold(self._to_points(rx, width), self._to_points(ry, height),
                   duration_ms)

    def long_press_point(self, x: int, y: int, duration_ms: int = 600) -> None:
        """Long-press absolute logical points (for element bounds centers)."""
        for label, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative integer, got {value!r}")
        self._hold(x, y, duration_ms)

    def _hold(self, x: int, y: int, duration_ms: int) -> None:
        if (isinstance(duration_ms, bool) or not isinstance(duration_ms, int)
                or not 1 <= duration_ms <= 10_000):
            raise ValueError(
                f"duration_ms must be an integer in 1..10000, got {duration_ms!r}")
        self._action("POST", self._session_path("actions"), {
            "actions": [{
                "type": "pointer",
                "id": "finger1",
                "parameters": {"pointerType": "touch"},
                "actions": [
                    {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                    {"type": "pointerDown", "button": 0},
                    {"type": "pause", "duration": duration_ms},
                    {"type": "pointerUp", "button": 0},
                ],
            }],
        })

    def swipe(self, rx1: int, ry1: int, rx2: int, ry2: int,
              duration_ms: int = 300) -> None:
        width, height = self.window_size()
        self._action("POST", self._session_path("wda/dragfromandto"), {
            "fromX": self._to_points(rx1, width),
            "fromY": self._to_points(ry1, height),
            "toX": self._to_points(rx2, width),
            "toY": self._to_points(ry2, height),
            # WDA's drag endpoint takes seconds, phone actions carry ms.
            "duration": max(0, int(duration_ms)) / 1000.0,
        })

    def type_text(self, text: str) -> None:
        self._action("POST", self._session_path("wda/keys"),
                     {"value": [str(text)]})

    def launch_app(self, bundle_id: str) -> None:
        """Launch an installed app by bare bundle id (validated)."""
        if not isinstance(bundle_id, str) or not _BUNDLE_RE.match(bundle_id):
            raise ValueError(f"unsafe bundle id {bundle_id!r}")
        self._action("POST", self._session_path("wda/apps/launch"),
                     {"bundleId": bundle_id})

    def home(self) -> None:
        """Press the home button. WDA 10+ has no /wda/homescreen route."""
        self._action("POST", self._session_path("wda/pressButton"),
                     {"name": "home"})

    def back(self) -> None:
        """iOS has no back button: perform the interactive-pop edge swipe."""
        width, height = self.window_size()
        self._action("POST", self._session_path("wda/dragfromandto"), {
            "fromX": 1,
            "fromY": height // 2,
            "toX": max(1, width // 2),
            "toY": height // 2,
            "duration": 0.3,
        })
