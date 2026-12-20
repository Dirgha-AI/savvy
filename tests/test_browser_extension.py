"""Browser extension bridge tests: manifest, stdlib WebSocket, ids, timeout, close.

No browser and no network beyond 127.0.0.1: the fake peers below speak the
minimal RFC 6455 handshake plus text frames, so the bridge is exercised end to
end against a socket that behaves like the extension (server role) or like a
relay (client role).
"""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_dom import Transport  # noqa: E402
from savvy.browser_extension import (  # noqa: E402
    ExtensionBridge, ExtensionCommandError, ExtensionNotConnected, ExtensionTimeout,
)

ROOT = Path(__file__).resolve().parents[1]
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# -- minimal RFC 6455 peers --------------------------------------------------

def _recv_exact(conn: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            raise ConnectionError("peer closed")
        data += chunk
    return data


def read_frame(conn: socket.socket) -> tuple[int, bytes]:
    header = _recv_exact(conn, 2)
    opcode = header[0] & 0x0F
    masked = bool(header[1] & 0x80)
    length = header[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
    mask = _recv_exact(conn, 4) if masked else None
    payload = _recv_exact(conn, length) if length else b""
    if mask:
        payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    return opcode, payload


def send_text(conn: socket.socket, value, mask: bool) -> None:
    payload = (value if isinstance(value, str) else json.dumps(value)).encode()
    header = bytearray([0x81])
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
    conn.sendall(bytes(header) + payload)


def _http_head(conn: socket.socket) -> list[str]:
    # Read byte by byte: a chunked recv can swallow the first WebSocket frame
    # if the peer sends it right after the handshake response, and those bytes
    # cannot be pushed back into the socket.
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(1)
        if not chunk:
            raise ConnectionError("peer closed during handshake")
        data += chunk
    return data.split(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")


def fake_extension_handshake(conn: socket.socket) -> None:
    """Client side of the handshake: what the extension's service worker does."""
    key = base64.b64encode(os.urandom(16)).decode()
    conn.sendall(
        f"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n".encode())
    lines = _http_head(conn)
    assert lines[0].startswith("HTTP/1.1 101"), lines[0]
    expected = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    assert any(line.lower() == f"sec-websocket-accept: {expected}".lower()
               for line in lines[1:]), lines


def fake_server_handshake(conn: socket.socket) -> None:
    """Server side of the handshake, for the client-role tests."""
    lines = _http_head(conn)
    key = ""
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "sec-websocket-key":
            key = value.strip()
    assert key, lines
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    conn.sendall(
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
        b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n")


class FakeExtension(threading.Thread):
    """Pretends to be the extension: dials the bridge, then runs ``script``."""

    def __init__(self, port: int, script) -> None:
        super().__init__(daemon=True)
        self.port = port
        self.script = script
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            conn = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            conn.settimeout(5)
            try:
                fake_extension_handshake(conn)
                self.script(conn)
            finally:
                conn.close()
        except BaseException as exc:  # surfaced by the test, not swallowed
            self.error = exc


class FakeServer(threading.Thread):
    """Pretends to be a relay: listens, then runs ``script`` after the handshake."""

    def __init__(self, script) -> None:
        super().__init__(daemon=True)
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self.port = self._listener.getsockname()[1]
        self.script = script
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            conn, _ = self._listener.accept()
            conn.settimeout(5)
            try:
                fake_server_handshake(conn)
                self.script(conn)
            finally:
                conn.close()
        except BaseException as exc:
            self.error = exc
        finally:
            self._listener.close()


# -- scaffolding ------------------------------------------------------------

def _start_connect(bridge: ExtensionBridge, timeout: float = 5.0):
    """Run bridge.connect in a thread; returns (thread, errors)."""
    errors: list[BaseException] = []

    def run() -> None:
        try:
            bridge.connect(timeout)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, errors


def _wait_port(bridge: ExtensionBridge, deadline_s: float = 3.0) -> int:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if bridge.port:
            return bridge.port
        time.sleep(0.01)
    raise AssertionError("bridge never bound a port")


class BridgeTest(unittest.TestCase):
    """Base: connect the bridge (server role) to a fake extension."""

    request_timeout = 2.0

    def setUp(self) -> None:
        self.bridge = ExtensionBridge(port=0, request_timeout=self.request_timeout)
        self.fake = None
        self.connect_errors: list[BaseException] = []

    def connect_with(self, script) -> None:
        thread, self.connect_errors = _start_connect(self.bridge)
        self.fake = FakeExtension(_wait_port(self.bridge), script)
        self.fake.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "connect() hung")
        self.assertFalse(self.connect_errors, self.connect_errors)
        self.assertTrue(self.bridge.connected)

    def tearDown(self) -> None:
        self.bridge.close()
        if self.fake is not None:
            self.fake.join(5)
            self.assertIsNone(self.fake.error)


# -- manifest ---------------------------------------------------------------

class ManifestTests(unittest.TestCase):
    def test_manifest_is_valid_v3(self) -> None:
        manifest = json.loads(
            (ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["name"], "Savvy Browser Bridge")
        self.assertTrue(manifest["description"])
        for permission in ("debugger", "tabs", "activeTab"):
            self.assertIn(permission, manifest["permissions"])
        self.assertIn("<all_urls>", manifest["host_permissions"])
        self.assertEqual(manifest["background"]["service_worker"], "background.js")
        self.assertEqual(manifest["action"]["default_popup"], "popup.html")

    def test_popup_and_worker_exist(self) -> None:
        popup = (ROOT / "extension" / "popup.html").read_text(encoding="utf-8")
        self.assertLessEqual(len(popup.splitlines()), 20, "popup must stay <= 20 lines")
        self.assertTrue((ROOT / "extension" / "background.js").is_file())
        self.assertTrue((ROOT / "extension" / "README.md").is_file())


# -- bridge behaviour -------------------------------------------------------

class RoundTripTests(BridgeTest):
    def test_one_json_roundtrip(self) -> None:
        seen: list[dict] = []

        def script(conn):
            opcode, payload = read_frame(conn)
            self.assertEqual(opcode, 0x1)
            message = json.loads(payload)
            seen.append(message)
            send_text(conn, {"id": message["id"], "result": {"nodes": [1, 2]}}, mask=False)

        self.connect_with(script)
        self.assertEqual(self.bridge.send("Accessibility.getFullAXTree", {}),
                         {"nodes": [1, 2]})
        self.assertEqual(seen[0]["method"], "Accessibility.getFullAXTree")
        self.assertEqual(seen[0]["params"], {})

    def test_call_is_the_transport_interface(self) -> None:
        self.assertIsInstance(ExtensionBridge(), Transport)

        def script(conn):
            _, payload = read_frame(conn)
            message = json.loads(payload)
            send_text(conn, {"id": message["id"], "result": {"ok": True}}, mask=False)

        self.connect_with(script)
        self.assertEqual(self.bridge.call("Page.enable", {}), {"ok": True})

    def test_non_dict_result_is_wrapped(self) -> None:
        def script(conn):
            _, payload = read_frame(conn)
            message = json.loads(payload)
            send_text(conn, {"id": message["id"], "result": 7}, mask=False)

        self.connect_with(script)
        self.assertEqual(self.bridge.send("Runtime.evaluate"), {"value": 7})


class OrderingTests(BridgeTest):
    def test_id_matching_skips_events_and_foreign_ids(self) -> None:
        def script(conn):
            _, payload = read_frame(conn)
            message_id = json.loads(payload)["id"]
            send_text(conn, {"id": None, "event": "Page.loadEventFired",
                             "params": {"ts": 1}}, mask=False)
            send_text(conn, {"id": message_id + 41, "result": {"stale": True}},
                      mask=False)
            send_text(conn, {"id": message_id, "result": {"fresh": True}}, mask=False)
            send_text(conn, {"id": None, "event": "Network.loadingFinished",
                             "params": {"ts": 2}}, mask=False)

        self.connect_with(script)
        self.assertEqual(self.bridge.send("Page.enable"), {"fresh": True})
        events = self.bridge.events(idle_timeout=1.0)
        self.assertEqual(next(events)["event"], "Page.loadEventFired")
        self.assertEqual(next(events)["event"], "Network.loadingFinished")
        events.close()


class FailureTests(BridgeTest):
    request_timeout = 0.2

    def test_request_timeout(self) -> None:
        release = threading.Event()

        def script(conn):
            read_frame(conn)
            release.wait(2)

        self.connect_with(script)
        try:
            with self.assertRaises(ExtensionTimeout) as ctx:
                self.bridge.send("Page.enable")
            self.assertIsInstance(ctx.exception, TimeoutError)
            self.assertIn("Page.enable", str(ctx.exception))
        finally:
            release.set()

    def test_error_reply_raises_command_error(self) -> None:
        def script(conn):
            _, payload = read_frame(conn)
            message_id = json.loads(payload)["id"]
            send_text(conn, {"id": message_id,
                             "error": "attach failed: no active tab"}, mask=False)

        self.connect_with(script)
        with self.assertRaises(ExtensionCommandError) as ctx:
            self.bridge.send("Page.enable")
        self.assertEqual(ctx.exception.method, "Page.enable")
        self.assertIn("no active tab", ctx.exception.error)

    def test_close_then_send_is_not_connected(self) -> None:
        def script(conn):
            while conn.recv(1024):  # wait for the bridge's close frame / EOF
                pass

        self.connect_with(script)
        self.bridge.close()
        with self.assertRaises(ExtensionNotConnected) as ctx:
            self.bridge.send("Page.enable")
        self.assertIn("connect()", str(ctx.exception))

    def test_send_without_connect_is_not_connected(self) -> None:
        with self.assertRaises(ExtensionNotConnected) as ctx:
            ExtensionBridge().send("Page.enable")
        self.assertIn("connect()", str(ctx.exception))

    def test_connect_times_out_when_extension_never_dials(self) -> None:
        bridge = ExtensionBridge(port=0, request_timeout=1.0)
        started = time.monotonic()
        with self.assertRaises(ExtensionNotConnected) as ctx:
            bridge.connect(0.2)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertIn("did not connect", str(ctx.exception))
        bridge.close()


class ClientRoleTests(unittest.TestCase):
    def test_client_role_dials_a_server(self) -> None:
        def script(conn):
            _, payload = read_frame(conn)
            message = json.loads(payload)
            self.assertTrue(message["method"])
            send_text(conn, {"id": message["id"], "result": {"driven": True}},
                      mask=False)

        server = FakeServer(script)
        server.start()
        bridge = ExtensionBridge(port=server.port, role="client", request_timeout=2.0)
        try:
            bridge.connect(2.0)
            self.assertEqual(bridge.send("Page.navigate", {"url": "about:blank"}),
                             {"driven": True})
        finally:
            bridge.close()
            server.join(5)
        self.assertIsNone(server.error)


if __name__ == "__main__":
    unittest.main()
