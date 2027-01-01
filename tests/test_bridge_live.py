"""Extension bridge live path tests: transport forwarding, CLI, socket roundtrip."""
import base64
import io
import json
import os
import socket
import struct
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import bridge_cli  # noqa: E402
from savvy.browser_cdp import CdpError  # noqa: E402
from savvy.browser_dom import DomDriver  # noqa: E402
from savvy.browser_extension import (  # noqa: E402
    ExtensionBridge, ExtensionCdpTransport, ExtensionCommandError,
    ExtensionNotConnected, ExtensionTimeout,
)

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
ELEMENTS = [
    {"role": "textbox", "name": "Savvy name", "value": ""},
    {"role": "button", "name": "Press Me"},
]
PAGE = {"url": "http://127.0.0.1:8000/fixture.html", "title": "Fixture",
        "readyState": "complete"}


def script_reply(method, params):
    """Answer the CDP commands DomDriver + the status probe send."""
    if method == "Runtime.evaluate":
        expression = str(params.get("expression", ""))
        if "document.readyState" in expression:
            return {"result": {"value": dict(PAGE)}}
        if "window.__savvy.snapshot()" in expression:
            return {"result": {"value": [dict(item) for item in ELEMENTS]}}
        if "window.__savvy.center(" in expression:
            return {"result": {"value": {"x": 12, "y": 34}}}
        if "window.__savvy.fill(" in expression:
            return {"result": {"value": {"value": "ada"}}}
        if "window.__savvy.frames = [];" in expression:
            return {"result": {"value": True}}
    if method in ("Input.dispatchMouseEvent", "Input.dispatchKeyEvent"):
        return {}
    if method == "Page.navigate":
        return {"frameId": "frame-1"}
    raise ExtensionCommandError(method, "unexpected command")


class FakeBridge:
    """In-process stand-in for ExtensionBridge used by the CLI tests."""

    def __init__(self, host="127.0.0.1", port=9223, request_timeout=10.0,
                 require_extension_origin=False):
        self.kwargs = {"host": host, "port": port, "request_timeout": request_timeout,
                       "require_extension_origin": require_extension_origin}
        self.port = port
        self.calls = []
        self.closed = False
        self.connected = True
        self.page = dict(PAGE)
        self.navigate_error = ""
        self.stale_reads = 0
        self._pending_url = None

    def connect(self, timeout_s=0):
        return self

    def send(self, method, params=None, *, timeout=None):
        self.calls.append((method, params))
        params = params or {}
        if method == "Runtime.evaluate" and "document.readyState" in str(
                params.get("expression", "")):
            if self.stale_reads > 0:
                self.stale_reads -= 1
            elif self._pending_url is not None:
                self.page["url"] = self._pending_url
                self._pending_url = None
            return {"result": {"value": dict(self.page)}}
        if method == "Page.navigate":
            if self.navigate_error:
                return {"errorText": self.navigate_error}
            self._pending_url = str(params.get("url", ""))
        return script_reply(method, params)

    def close(self):
        self.closed = True


class TransportTests(unittest.TestCase):
    def test_transport_forwards_domdriver_calls_through_bridge(self):
        bridge = FakeBridge()
        transport = ExtensionCdpTransport(bridge, timeout=5.0)
        driver = DomDriver(transport)
        elements = driver.snapshot()
        self.assertEqual([e["name"] for e in elements], ["Savvy name", "Press Me"])
        filled = driver.fill(elements[0]["ref"], "ada")
        self.assertEqual(filled["value"], "ada")
        clicked = driver.click(elements[1]["ref"])
        self.assertEqual(clicked["ok"], True)
        self.assertEqual(clicked["x"], 12)
        driver.press("Enter")
        transport.call("navigate", {"url": "https://example.test/next"})
        methods = [method for method, _ in bridge.calls]
        self.assertIn("Page.navigate", methods)
        self.assertIn("Input.dispatchMouseEvent", methods)
        self.assertIn("Input.dispatchKeyEvent", methods)

    def test_transport_enforces_egress_on_url_params(self):
        class DenyEgress:
            def __init__(self):
                self.checked = []

            def enforce(self, url):
                self.checked.append(url)
                raise RuntimeError("blocked host: " + url)

        guard = DenyEgress()
        bridge = FakeBridge()
        transport = ExtensionCdpTransport(bridge, egress=guard)
        with self.assertRaises(RuntimeError):
            transport.send_cdp("Page.navigate", {"url": "https://blocked.test/"})
        self.assertEqual(guard.checked, ["https://blocked.test/"])
        self.assertEqual(bridge.calls, [])

    def test_transport_wraps_socket_and_timeout_errors(self):
        script = ["boom", "timeout"]

        class FlakyBridge:
            def send(self, method, params=None, *, timeout=None):
                kind = script.pop(0)
                if kind == "boom":
                    raise ExtensionNotConnected("connection lost")
                raise ExtensionTimeout("no reply")

            def close(self):
                pass

        transport = ExtensionCdpTransport(FlakyBridge())
        for expected in ("connection lost", "no reply"):
            with self.assertRaises(CdpError) as ctx:
                transport.send_cdp("Runtime.evaluate", {"expression": "1"})
            self.assertIn(expected, str(ctx.exception))

    def test_transport_wraps_extension_errors_and_closes(self):
        class FailingBridge:
            def __init__(self):
                self.closed = False

            def send(self, method, params=None, *, timeout=None):
                raise ExtensionCommandError(method, "no active tab")

            def close(self):
                self.closed = True

        bridge = FailingBridge()
        transport = ExtensionCdpTransport(bridge)
        with self.assertRaises(CdpError) as ctx:
            transport.send_cdp("Runtime.evaluate", {"expression": "1"})
        self.assertIn("no active tab", str(ctx.exception))
        transport.close()
        self.assertTrue(bridge.closed)
        with self.assertRaises(CdpError):
            transport.send_cdp("Runtime.evaluate", {"expression": "1"})


class CliTests(unittest.TestCase):
    def test_dry_run_is_default(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = bridge_cli.main(["snapshot"])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())
        self.assertIn("ws://127.0.0.1:9223", out.getvalue())

    def test_live_verbs(self):
        made = []

        def factory(**kwargs):
            bridge = FakeBridge(**kwargs)
            made.append(bridge)
            return bridge

        with mock.patch.object(bridge_cli, "ExtensionBridge", factory):
            out = io.StringIO()
            with redirect_stdout(out):
                code = bridge_cli.main(["status", "--live", "--json"])
            self.assertEqual(code, 0)
            status = json.loads(out.getvalue())
            self.assertEqual(status["title"], "Fixture")
            self.assertTrue(status["connected"])
            self.assertEqual(made[0].kwargs["port"], 9223)
            self.assertEqual(made[0].kwargs["request_timeout"], 10.0)
            self.assertTrue(made[0].kwargs["require_extension_origin"])

            out = io.StringIO()
            with redirect_stdout(out):
                code = bridge_cli.main(["snapshot", "--live", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["count"], 2)
            self.assertEqual(payload["elements"][1]["name"], "Press Me")

            out = io.StringIO()
            with redirect_stdout(out):
                code = bridge_cli.main(["fill", "1", "ada", "--live"])
            self.assertEqual(code, 0)
            self.assertIn("fill ok", out.getvalue())

            out = io.StringIO()
            with redirect_stdout(out):
                code = bridge_cli.main(["click", "2", "--live"])
            self.assertEqual(code, 0)
            self.assertIn("click ok", out.getvalue())

            out = io.StringIO()
            with redirect_stdout(out):
                code = bridge_cli.main(["navigate", "https://example.test", "--live"])
            self.assertEqual(code, 0)
            self.assertIn("navigated", out.getvalue())

            out = io.StringIO()
            with redirect_stdout(out):
                code = bridge_cli.main(["press", "Enter", "--live"])
            self.assertEqual(code, 0)
            self.assertIn("press ok", out.getvalue())

    def test_non_loopback_host_is_refused(self):
        err = io.StringIO()
        from contextlib import redirect_stderr
        with redirect_stderr(err):
            with self.assertRaises(SystemExit):
                bridge_cli.main(["status", "--live", "--host", "0.0.0.0"])
        self.assertIn("loopback", err.getvalue())

    def test_navigation_failure_and_bad_scheme_exit_nonzero(self):
        class RefusingBridge(FakeBridge):
            def send(self, method, params=None, *, timeout=None):
                if method == "Page.navigate":
                    raise ExtensionCommandError(method, "net::ERR_NAME_NOT_RESOLVED")
                return super().send(method, params, timeout=timeout)

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(bridge_cli, "ExtensionBridge",
                                                     RefusingBridge):
            code = bridge_cli.main(["navigate", "https://nope.invalid", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("bridge failed", err.getvalue())
        self.assertIn("ERR_NAME_NOT_RESOLVED", err.getvalue())

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(bridge_cli, "ExtensionBridge",
                                                     FakeBridge):
            code = bridge_cli.main(["navigate", "file:///etc/passwd", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("unsupported URL scheme", err.getvalue())

    def test_cdp_navigate_error_text_exits_nonzero(self):
        class ErrorBridge(FakeBridge):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.navigate_error = "net::ERR_NAME_NOT_RESOLVED"

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(bridge_cli, "ExtensionBridge",
                                                     ErrorBridge):
            code = bridge_cli.main(["navigate", "https://nope.invalid", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("ERR_NAME_NOT_RESOLVED", err.getvalue())

    def test_navigate_waits_for_settled_document(self):
        class SlowBridge(FakeBridge):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.stale_reads = 2

        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(bridge_cli, "ExtensionBridge",
                                                     SlowBridge):
            code = bridge_cli.main(["navigate", "https://example.test/next", "--live"])
        self.assertEqual(code, 0)
        self.assertIn("https://example.test/next", out.getvalue())

        class StuckBridge(FakeBridge):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.stale_reads = 99

            def send(self, method, params=None, *, timeout=None):
                if method == "Runtime.evaluate" and "document.readyState" in str(
                        (params or {}).get("expression", "")):
                    self.stale_reads += 1
                    return {"result": {"value": dict(PAGE)}}
                return super().send(method, params, timeout=timeout)

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(bridge_cli, "ExtensionBridge", StuckBridge):
            with mock.patch.object(bridge_cli, "NAV_TIMEOUT_S", 0.0):
                code = bridge_cli.main(["navigate", "https://example.test/next", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("did not settle", err.getvalue())

    def test_malformed_url_is_a_clean_error(self):
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(bridge_cli, "ExtensionBridge", FakeBridge):
            code = bridge_cli.main(["navigate", "http://[::1", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("bridge failed", err.getvalue())

    def test_ipv6_loopback_endpoint_is_bracketed(self):
        self.assertEqual(bridge_cli._endpoint("::1", 9223), "ws://[::1]:9223")
        self.assertEqual(bridge_cli._endpoint("127.0.0.1", 9223), "ws://127.0.0.1:9223")
        out = io.StringIO()
        with redirect_stdout(out):
            code = bridge_cli.main(["status", "--host", "::1"])
        self.assertEqual(code, 0)
        self.assertIn("ws://[::1]:9223", out.getvalue())

    def test_connect_failure_exits_nonzero(self):
        class Never:
            def __init__(self, **kwargs):
                self.port = 9223

            def connect(self, timeout_s=0):
                raise ExtensionNotConnected("the extension did not connect")

            def close(self):
                pass

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(bridge_cli, "ExtensionBridge", Never):
            code = bridge_cli.main(["status", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("bridge failed", err.getvalue())
        self.assertIn("did not connect", err.getvalue())

    def test_cli_dispatch(self):
        from savvy import cli

        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["bridge", "status"])
        self.assertEqual(code, 0)
        self.assertIn("bridge status", out.getvalue())


# -- real loopback socket roundtrip -----------------------------------------

def _recv_exact(conn, count):
    data = b""
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def _read_frame(conn):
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


def _write_text(conn, payload):
    data = payload.encode("utf-8")
    assert len(data) < 65536
    mask = os.urandom(4)
    masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
    conn.sendall(bytes([0x81, 0x80 | 126]) + struct.pack("!H", len(data)) + mask + masked)


def fake_extension(port, stop):
    """Dial the bridge like the MV3 service worker and answer CDP commands."""
    deadline = time.time() + 10
    conn = None
    while time.time() < deadline:
        try:
            conn = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            break
        except OSError:
            time.sleep(0.02)
    if conn is None:
        return
    with conn:
        conn.settimeout(5.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        conn.sendall((f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                      "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Origin: chrome-extension://savvytest\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            chunk = conn.recv(1)
            if not chunk:
                return
            head += chunk
        while not stop.is_set():
            try:
                opcode, payload = _read_frame(conn)
            except (OSError, ConnectionError):
                return
            if opcode == 0x8:
                return
            if opcode != 0x1:
                continue
            message = json.loads(payload.decode("utf-8"))
            try:
                result = script_reply(message.get("method", ""), message.get("params") or {})
                reply = {"id": message["id"], "result": result}
            except ExtensionCommandError as exc:
                reply = {"id": message["id"], "error": str(exc)}
            _write_text(conn, json.dumps(reply))


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class OriginTests(unittest.TestCase):
    def test_origin_check_rejects_a_web_page_client(self):
        port = _free_port()
        result = {}

        def client():
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    conn = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                    break
                except OSError:
                    time.sleep(0.02)
            else:
                return
            with conn:
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                conn.sendall((f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                              "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                              "Origin: https://evil.test\r\n"
                              f"Sec-WebSocket-Key: {key}\r\n"
                              "Sec-WebSocket-Version: 13\r\n\r\n").encode())
                try:
                    result["head"] = conn.recv(64)
                except OSError:
                    result["head"] = b""

        thread = threading.Thread(target=client, daemon=True)
        thread.start()
        bridge = ExtensionBridge(port=port, require_extension_origin=True)
        with self.assertRaises(ExtensionNotConnected) as ctx:
            bridge.connect(timeout_s=5)
        self.assertIn("Origin", str(ctx.exception))
        self.assertIn("evil.test", str(ctx.exception))
        thread.join(timeout=5)
        self.assertFalse(result.get("head", b"").startswith(b"HTTP/1.1 101"))


class SocketRoundTripTests(unittest.TestCase):
    def test_cli_snapshot_over_a_real_loopback_socket(self):
        port = _free_port()
        stop = threading.Event()
        thread = threading.Thread(target=fake_extension, args=(port, stop), daemon=True)
        thread.start()
        out = io.StringIO()
        with redirect_stdout(out):
            code = bridge_cli.main(["snapshot", "--live", "--port", str(port),
                                    "--wait", "5", "--json"])
        stop.set()
        thread.join(timeout=5)
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["page_url"], PAGE["url"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual([e["name"] for e in payload["elements"]],
                         ["Savvy name", "Press Me"])


if __name__ == "__main__":
    unittest.main()
