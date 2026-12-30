"""Savvy side of the Savvy Browser Bridge Chrome extension.

The extension (``extension/``) is an optional alternative to the plain CDP
path: its service worker dials ``ws://127.0.0.1:9223`` and forwards JSON
``{id, method, params}`` messages to ``chrome.debugger.sendCommand`` on the
active tab, streaming CDP events back as ``{id: null, event, params, tabId}``.

Because the extension dials out, Savvy listens: ``connect(timeout_s)`` binds
``host:port`` (default ``127.0.0.1:9223``, ``port=0`` picks a free port) and
accepts exactly one WebSocket connection. ``role="client"`` flips it for
deployments where something else already serves the extension's socket
(Savvy dials instead). Either way this module is a minimal RFC 6455
implementation - stdlib only, text frames, no compression - plus id-matched
request/reply correlation.

``ExtensionBridge`` also satisfies ``browser_dom.Transport`` through
``call(method, params)``, so it can be injected into ``DomDriver``; mapping
CDP commands to the driver's ``snapshot``/``click``/``fill`` vocabulary is the
embedding product's job.

Fail closed: every failure is an ``ExtensionError`` subtype naming the
method or the connection, and nothing is retried behind the caller's back.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
from collections import deque
from typing import TYPE_CHECKING, Iterator

from .browser_cdp import CdpError, CdpTransport

__all__ = [
    "ExtensionBridge",
    "ExtensionCdpTransport",
    "ExtensionCommandError",
    "ExtensionError",
    "ExtensionNotConnected",
    "ExtensionTimeout",
]

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA
_MAX_HEADER = 65536

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from .egress import EgressGuard


class ExtensionError(RuntimeError):
    """Base failure for the extension bridge."""


class ExtensionNotConnected(ExtensionError):
    """No live connection to the Savvy Browser Bridge extension."""


class ExtensionTimeout(ExtensionError, TimeoutError):
    """The extension did not answer a request in time."""


class ExtensionCommandError(ExtensionError):
    """The extension answered a command with ``{id, error}``."""

    def __init__(self, method: str, error: str) -> None:
        self.method = method
        self.error = str(error)
        super().__init__(f"extension command {method!r} failed: {self.error}")


def _headers(lines: list[str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in lines:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    return headers


def _read_http_head(sock: socket.socket) -> tuple[bytes, bytes]:
    """Read one HTTP handshake head; returns (head, bytes after it)."""
    data = bytearray()
    while b"\r\n\r\n" not in data:
        if len(data) > _MAX_HEADER:
            raise ExtensionNotConnected("WebSocket handshake header too large")
        chunk = sock.recv(4096)
        if not chunk:
            raise ExtensionNotConnected("peer closed during the WebSocket handshake")
        data += chunk
    head, _, rest = bytes(data).partition(b"\r\n\r\n")
    return head, rest


def _accept_handshake(sock: socket.socket, require_extension_origin: bool = False) -> bytes:
    """Server side: read the extension's upgrade request, answer 101."""
    head, rest = _read_http_head(sock)
    lines = head.decode("latin-1").split("\r\n")
    request = lines[0] if lines else ""
    if not request.startswith("GET "):
        raise ExtensionNotConnected(f"unexpected WebSocket request line {request!r}")
    headers = _headers(lines[1:])
    if require_extension_origin:
        origin = headers.get("origin", "")
        if not origin.startswith("chrome-extension://"):
            raise ExtensionNotConnected(
                f"rejected WebSocket client: Origin {origin or '(none)'!r} "
                "is not a Chrome extension")
    if headers.get("upgrade", "").lower() != "websocket":
        raise ExtensionNotConnected("extension did not ask to upgrade to WebSocket")
    version = headers.get("sec-websocket-version")
    if version and version != "13":
        raise ExtensionNotConnected(f"unsupported WebSocket version {version!r}")
    key = headers.get("sec-websocket-key")
    if not key:
        raise ExtensionNotConnected("extension handshake is missing Sec-WebSocket-Key")
    accept = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
    sock.sendall(
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n"
        b"Sec-WebSocket-Accept: " + accept.encode("ascii") + b"\r\n\r\n")
    return rest


def _dial_handshake(sock: socket.socket, host: str, port: int) -> bytes:
    """Client side: send the upgrade request, verify the 101 answer."""
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
    sock.sendall(request.encode("latin-1"))
    head, rest = _read_http_head(sock)
    lines = head.decode("latin-1").split("\r\n")
    status = lines[0] if lines else ""
    parts = status.split()
    if len(parts) < 2 or parts[1] != "101":
        raise ExtensionNotConnected(f"WebSocket server refused the handshake: {status!r}")
    headers = _headers(lines[1:])
    expected = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
    if headers.get("sec-websocket-accept") != expected:
        raise ExtensionNotConnected("WebSocket server sent a bad Sec-WebSocket-Accept")
    return rest


def _write_frame(sock: socket.socket, opcode: int, payload: bytes, mask: bool) -> None:
    """Write one unfragmented frame; clients mask, servers do not (RFC 6455)."""
    header = bytearray([0x80 | opcode])
    length = len(payload)
    flag = 0x80 if mask else 0
    if length < 126:
        header.append(flag | length)
    elif length < 65536:
        header.append(flag | 126)
        header += struct.pack("!H", length)
    else:
        header.append(flag | 127)
        header += struct.pack("!Q", length)
    if mask:
        key = os.urandom(4)
        header += key
        payload = bytes(byte ^ key[i % 4] for i, byte in enumerate(payload))
    sock.sendall(bytes(header) + payload)


class ExtensionBridge:
    """JSON-over-WebSocket transport for the Savvy Browser Bridge extension.

    ``role="server"`` (default) listens for the extension on ``host:port``;
    ``role="client"`` dials an existing server instead. One bridge is one
    connection and is not thread-safe: call it from one thread at a time.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 9223,
                 request_timeout: float = 10.0, role: str = "server",
                 egress: "EgressGuard | None" = None,
                 require_extension_origin: bool = False) -> None:
        if not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError(f"port must be 0-65535, got {port!r}")
        if role not in ("server", "client"):
            raise ValueError(f"role must be 'server' or 'client', got {role!r}")
        if role == "client" and port == 0:
            raise ValueError("client role needs a concrete port")
        if request_timeout <= 0:
            raise ValueError("request_timeout must be > 0")
        self.egress = egress
        self.require_extension_origin = bool(require_extension_origin)
        self.host = host
        self.port = port
        self.request_timeout = float(request_timeout)
        self.role = role
        self._sock: socket.socket | None = None
        self._server: socket.socket | None = None
        self._buffer = bytearray()
        self._mask_outgoing = role == "client"
        self._next_id = 0
        self._events: deque[dict] = deque()
        self._replies: dict[int, dict] = {}
        self._closed = True

    # -- lifecycle ----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._sock is not None and not self._closed

    def connect(self, timeout_s: float = 5.0) -> "ExtensionBridge":
        """Establish the bridge connection within ``timeout_s``.

        Server role: bind ``host:port`` (``port=0`` resolves to a free port on
        ``self.port``), accept one extension connection, complete the
        handshake. Client role: dial ``host:port`` and complete the handshake.
        Raises ``ExtensionNotConnected`` when nothing connects in time.
        """
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        self.close()
        if self.role == "server":
            self._connect_server(timeout_s)
        else:
            self._connect_client(timeout_s)
        return self

    def _connect_server(self, timeout_s: float) -> None:
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((self.host, self.port))
            server.listen(1)
        except OSError as exc:
            raise ExtensionNotConnected(
                f"cannot listen on ws://{self.host}:{self.port}: {exc}") from exc
        self._server = server
        self.port = server.getsockname()[1]
        server.settimeout(timeout_s)
        try:
            sock, _peer = server.accept()
        except OSError as exc:  # includes socket.timeout
            self.close()
            raise ExtensionNotConnected(
                f"the Savvy Browser Bridge extension did not connect to "
                f"ws://{self.host}:{self.port} within {timeout_s:g}s ({exc}); load "
                f"extension/ unpacked in Chrome and check the popup port"
            ) from exc
        self._server = None
        server.close()
        try:
            sock.settimeout(timeout_s)
            leftover = _accept_handshake(sock, self.require_extension_origin)
        except (ExtensionError, OSError):
            sock.close()
            raise
        self._adopt(sock, leftover)

    def _connect_client(self, timeout_s: float) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout_s)
        except OSError as exc:
            raise ExtensionNotConnected(
                f"cannot reach a WebSocket server at ws://{self.host}:{self.port}: {exc}"
            ) from exc
        try:
            leftover = _dial_handshake(sock, self.host, self.port)
        except (ExtensionError, OSError):
            sock.close()
            raise
        self._adopt(sock, leftover)

    def _adopt(self, sock: socket.socket, leftover: bytes) -> None:
        sock.settimeout(self.request_timeout)
        self._sock = sock
        self._buffer = bytearray(leftover)
        self._next_id = 0
        self._events.clear()
        self._replies.clear()
        self._closed = False

    def close(self) -> None:
        """Send a close frame (best effort) and release every socket."""
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        sock, self._sock = self._sock, None
        self._closed = True
        if sock is None:
            return
        try:
            _write_frame(sock, _OP_CLOSE, struct.pack("!H", 1000), self._mask_outgoing)
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        self._buffer = bytearray()
        self._replies.clear()

    def __enter__(self) -> "ExtensionBridge":
        return self

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False

    # -- transport interface ------------------------------------------------
    def send(self, method: str, params: dict | None = None, *,
             timeout: float | None = None) -> dict:
        """Send one command and return its id-matched ``result`` object.

        Events that arrive while waiting are queued for ``events()``; a reply
        for a different id is kept for a later send. ``{id, error}`` raises
        ``ExtensionCommandError``; silence past the timeout raises
        ``ExtensionTimeout``.
        """
        if not isinstance(method, str) or not method:
            raise ValueError("method must be a non-empty string")
        self._check_egress(params)
        self._require_connected()
        wait = self.request_timeout if timeout is None else float(timeout)
        if wait <= 0:
            raise ValueError("timeout must be > 0")
        self._next_id += 1
        message_id = self._next_id
        payload = {"id": message_id, "method": method, "params": dict(params or {})}
        self._send_text(json.dumps(payload, separators=(",", ":")))
        deadline = time.monotonic() + wait
        while True:
            if message_id in self._replies:
                return self._unwrap(method, self._replies.pop(message_id))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExtensionTimeout(
                    f"no reply to {method!r} within {wait:g}s "
                    f"(extension connected but silent)")
            try:
                message = self._recv_message(remaining)
            except ExtensionTimeout as exc:
                raise ExtensionTimeout(
                    f"no reply to {method!r} within {wait:g}s ({exc})") from exc
            if message.get("id") == message_id:
                return self._unwrap(method, message)
            if "event" in message:
                self._events.append(message)
            elif message.get("id") is not None:
                self._replies[message["id"]] = message

    def call(self, method: str, params: dict) -> dict:
        """``browser_dom.Transport`` adapter: one RPC-shaped call."""
        return self.send(method, params)

    def events(self, idle_timeout: float | None = None) -> Iterator[dict]:
        """Yield CDP events streamed by the extension.

        Queued events come first, then live ones; iteration ends when the
        bridge closes or ``idle_timeout`` seconds pass with no new event
        (default: ``request_timeout``).
        """
        wait = self.request_timeout if idle_timeout is None else float(idle_timeout)
        while True:
            while self._events:
                yield self._events.popleft()
            if not self.connected:
                return
            try:
                message = self._recv_message(wait)
            except (ExtensionTimeout, ExtensionNotConnected):
                return
            if "event" in message:
                yield message
            elif message.get("id") is not None:
                self._replies[message["id"]] = message

    # -- internals ----------------------------------------------------------
    def _check_egress(self, params: dict | None) -> None:
        """Refuse any command carrying a URL the session guard does not allow.

        The extension executes the page action in the browser, so the check has
        to happen before the command leaves this process; a blocked host raises
        and nothing is sent.
        """
        if self.egress is None:
            return
        url = (params or {}).get("url")
        if isinstance(url, str) and url.strip():
            self.egress.enforce(url.strip())

    def _require_connected(self) -> None:
        if not self.connected:
            raise ExtensionNotConnected(
                "not connected to the Savvy Browser Bridge extension; call "
                "connect() first (is the extension loaded and Savvy listening?)")

    @staticmethod
    def _unwrap(method: str, message: dict) -> dict:
        error = message.get("error")
        if error:
            raise ExtensionCommandError(method, str(error))
        result = message.get("result")
        if isinstance(result, dict):
            return result
        if result is None:
            return {}
        return {"value": result}

    def _send_text(self, text: str) -> None:
        sock = self._sock
        if sock is None:
            self._require_connected()
            return
        try:
            _write_frame(sock, _OP_TEXT, text.encode("utf-8"), self._mask_outgoing)
        except OSError as exc:
            self._fail_connection(f"sending to the extension failed: {exc}", exc)

    def _send_pong(self, payload: bytes) -> None:
        if self._sock is None:
            return
        try:
            _write_frame(self._sock, _OP_PONG, payload, self._mask_outgoing)
        except OSError:
            pass

    def _recv_message(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        payload = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExtensionTimeout(
                    f"timed out after {timeout:g}s waiting for the extension")
            opcode, chunk, fin = self._recv_frame(remaining)
            if opcode == _OP_CLOSE:
                self._handle_close(chunk)
                raise ExtensionNotConnected(
                    "the extension closed the WebSocket connection")
            if opcode == _OP_PING:
                self._send_pong(chunk)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode not in (_OP_TEXT, _OP_CONT):
                raise ExtensionError(
                    f"unexpected WebSocket opcode {opcode:#x} from the extension")
            payload += chunk
            if fin:
                break
        try:
            message = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExtensionError(f"malformed JSON from the extension: {exc}") from exc
        if not isinstance(message, dict):
            raise ExtensionError(
                f"extension sent {type(message).__name__}, expected a JSON object")
        return message

    def _recv_frame(self, timeout: float) -> tuple[int, bytes, bool]:
        header = self._recv_exact(2, timeout)
        fin = bool(header[0] & 0x80)
        opcode = header[0] & 0x0F
        masked = bool(header[1] & 0x80)
        length = header[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2, timeout))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8, timeout))[0]
        mask = self._recv_exact(4, timeout) if masked else None
        payload = self._recv_exact(length, timeout) if length else b""
        if mask is not None:
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        return opcode, payload, fin

    def _recv_exact(self, count: int, timeout: float) -> bytes:
        sock = self._sock
        if sock is None:
            self._require_connected()
            raise ExtensionNotConnected("connection lost")
        deadline = time.monotonic() + timeout
        while len(self._buffer) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExtensionTimeout(
                    f"timed out after {timeout:g}s waiting for the extension")
            sock.settimeout(remaining)
            try:
                chunk = sock.recv(max(4096, count - len(self._buffer)))
            except socket.timeout as exc:
                raise ExtensionTimeout(
                    f"timed out after {timeout:g}s waiting for the extension") from exc
            except OSError as exc:
                self._fail_connection(
                    f"connection to the extension failed: {exc}", exc)
            if not chunk:
                self._fail_connection("the extension closed the WebSocket connection")
            self._buffer += chunk
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    def _handle_close(self, payload: bytes) -> None:
        sock, self._sock = self._sock, None
        self._closed = True
        if sock is None:
            return
        try:
            _write_frame(sock, _OP_CLOSE, payload[:2], self._mask_outgoing)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _fail_connection(self, message: str, cause: BaseException | None = None) -> None:
        sock, self._sock = self._sock, None
        self._closed = True
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        error = ExtensionNotConnected(message)
        if cause is not None:
            raise error from cause
        raise error


class ExtensionCdpTransport(CdpTransport):
    """``DomDriver`` transport that forwards CDP through the extension bridge.

    The extension runs ``chrome.debugger.sendCommand`` on the active tab, so the
    full CDP vocabulary ``CdpTransport`` already speaks (``snapshot``,
    ``click``, ``fill``, ``press``, ``navigate``, a11y, screenshot) works
    through it unchanged: only ``send_cdp`` is rerouted to the bridge.
    """

    def __init__(self, bridge: ExtensionBridge, *, timeout: float = 10.0,
                 egress: "EgressGuard | None" = None) -> None:
        super().__init__(timeout=timeout, egress=egress)
        self.bridge = bridge

    def send_cdp(self, method: str, params: dict | None = None) -> dict:
        if self._closed:
            raise CdpError(method, "transport is closed")
        data = dict(params or {})
        if self.egress is not None:
            url = data.get("url")
            if isinstance(url, str) and url.strip():
                self.egress.enforce(url.strip())
        try:
            result = self.bridge.send(method, data, timeout=self.timeout)
        except ExtensionError as exc:
            raise CdpError(method, str(exc)) from exc
        return result if isinstance(result, dict) else {"value": result}

    def close(self) -> None:
        self._closed = True
        try:
            self.bridge.close()
        except Exception:
            pass
