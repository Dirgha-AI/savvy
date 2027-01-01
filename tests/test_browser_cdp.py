"""CDP transport tests: frame codec, handshake, discovery, session, dispatch.

No network beyond loopback: a scripted fake Chrome answers ``/json/list`` and
speaks the WebSocket upgrade on the same port. The fake decodes client frames
with its own parser, so a masking bug in the client fails the round trip.
"""
import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_cdp import (  # noqa: E402
    OPCODE_CLOSE,
    OPCODE_CONT,
    OPCODE_PING,
    OPCODE_PONG,
    OPCODE_TEXT,
    CdpError,
    CdpTransport,
    ChromiumProcess,
    WebSocket,
    accept_key,
    decode_frame,
    encode_frame,
    find_chromium,
    key_payload,
    launch_chromium,
)
from savvy.browser_dom import DomDriver, DomError  # noqa: E402


def wait_for(predicate, timeout=3.0):
    """Poll ``predicate`` until true; loopback threads need a moment."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def free_port():
    """A port nothing is listening on right now."""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class Reader:
    """Independent server-side frame reader (unmasks client frames)."""

    def __init__(self, conn):
        self.conn = conn
        self.buffer = bytearray()

    def read_until(self, marker):
        while marker not in self.buffer:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise EOFError("closed")
            self.buffer.extend(chunk)
        end = self.buffer.index(marker) + len(marker)
        out = bytes(self.buffer[:end])
        del self.buffer[:end]
        return out

    def read_exact(self, count):
        while len(self.buffer) < count:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise EOFError("closed")
            self.buffer.extend(chunk)
        out = bytes(self.buffer[:count])
        del self.buffer[:count]
        return out

    def read_frame(self):
        head = self.read_exact(2)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self.read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self.read_exact(8))[0]
        key = self.read_exact(4) if masked else b""
        payload = self.read_exact(length) if length else b""
        if masked:
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        return opcode, payload, masked


class FakeChrome:
    """Loopback HTTP + WebSocket server that scripts CDP replies."""

    def __init__(self, elements=None, targets=None, *, accept=None,
                 status_line="101 Switching Protocols", reply_hook=None):
        self.elements = list(elements or [])
        self.targets = targets
        self.accept_override = accept
        self.status_line = status_line
        self.reply_hook = reply_hook
        self.requests = []
        self.evaluations = []
        self.frames = []
        self.pongs = []
        self.pings = []
        self.errors = []
        self.masked_flags = []
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.05)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    # -- plumbing -----------------------------------------------------------
    def targets_payload(self):
        if self.targets is not None:
            return self.targets
        return [{
            "id": "PAGE1",
            "type": "page",
            "title": "Fake",
            "url": "data:text/html,<button>Go</button>",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/PAGE1",
        }]

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(5.0)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            reader = Reader(conn)
            request = reader.read_until(b"\r\n\r\n").decode("latin-1")
            if "upgrade: websocket" not in request.lower():
                body = json.dumps(self.targets_payload()).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n" + body)
                return
            key = ""
            for line in request.split("\r\n")[1:]:
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            token = self.accept_override or accept_key(key)
            conn.sendall((
                f"HTTP/1.1 {self.status_line}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {token}\r\n\r\n").encode("latin-1"))
            if not self.status_line.startswith("101"):
                return
            self._pump(conn, reader)
        except (OSError, EOFError) as exc:
            self.errors.append(exc)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _pump(self, conn, reader):
        while not self._stop.is_set():
            try:
                opcode, payload, masked = reader.read_frame()
            except (OSError, EOFError):
                return
            self.masked_flags.append(masked)
            if opcode == OPCODE_CLOSE:
                try:
                    conn.sendall(encode_frame(b"", OPCODE_CLOSE, mask=False))
                except OSError:
                    pass
                return
            if opcode == OPCODE_PONG:
                self.pongs.append(payload)
                continue
            if opcode == OPCODE_PING:
                self.pings.append(payload)
                conn.sendall(encode_frame(payload, OPCODE_PONG, mask=False))
                continue
            if opcode != OPCODE_TEXT:
                continue
            message = json.loads(payload.decode("utf-8"))
            self.frames.append(payload)
            self.requests.append(message)
            for out in self._replies(message):
                conn.sendall(out)

    def _replies(self, message):
        if self.reply_hook is not None:
            produced = self.reply_hook(self, message)
            if produced is not None:
                return produced
        method = message.get("method")
        params = message.get("params") or {}
        value = {}
        if method == "Runtime.evaluate":
            expression = str(params.get("expression", ""))
            self.evaluations.append(expression)
            if "window.__savvy.fill(" in expression:
                value = {"ok": True, "value": "filled-by-fake"}
            elif "window.__savvy.center(" in expression:
                value = {"x": 40, "y": 25, "width": 20, "height": 10}
            elif "window.__savvy.snapshot()" in expression:
                value = self.elements
            else:
                value = True
        reply = {"id": message.get("id"), "result": {"result": {"value": value}}}
        return [encode_frame(json.dumps(reply).encode(), OPCODE_TEXT, mask=False)]

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


ELEMENTS = [
    {"ref": 1, "role": "button", "name": "Submit order", "value": "",
     "enabled": True, "visible": True, "left": 30, "top": 20, "width": 20, "height": 10},
    {"ref": 2, "role": "textbox", "name": "Email", "value": "",
     "enabled": True, "visible": True, "left": 10, "top": 60, "width": 200, "height": 24},
    {"ref": 3, "role": "link", "name": "Home", "value": "",
     "enabled": True, "visible": True, "left": 5, "top": 100, "width": 40, "height": 16},
]


# -- frame codec -------------------------------------------------------------


class FrameCodecTests(unittest.TestCase):
    def test_accept_key_matches_rfc6455_vector(self):
        self.assertEqual(accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
                         "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_encode_small_frame_is_masked_text(self):
        data = encode_frame("hi", mask_key=b"\x01\x02\x03\x04")
        self.assertEqual(data[0], 0x81)          # FIN + text
        self.assertEqual(data[1], 0x80 | 2)      # masked + length 2
        self.assertEqual(data[2:6], b"\x01\x02\x03\x04")
        self.assertEqual(data[6:], bytes([ord("h") ^ 1, ord("i") ^ 2]))

    def test_encode_medium_frame_uses_16_bit_length(self):
        payload = b"x" * 200
        data = encode_frame(payload, mask_key=b"\x00\x00\x00\x00")
        self.assertEqual(data[1], 0x80 | 126)
        self.assertEqual(struct.unpack("!H", data[2:4])[0], 200)
        self.assertEqual(data[4:8], b"\x00\x00\x00\x00")  # mask key
        self.assertEqual(data[8:], payload)

    def test_encode_large_frame_uses_64_bit_length(self):
        payload = b"y" * 70000
        data = encode_frame(payload, mask_key=b"\x00\x00\x00\x00")
        self.assertEqual(data[1], 0x80 | 127)
        self.assertEqual(struct.unpack("!Q", data[2:10])[0], 70000)
        self.assertEqual(len(data), 2 + 8 + 4 + 70000)

    def test_encode_unmasked_frame_has_no_key(self):
        data = encode_frame(b"ok", mask=False)
        self.assertEqual(data, b"\x81\x02ok")

    def test_encode_fin_false_sets_first_bit_clear(self):
        data = encode_frame(b"ab", mask=False, fin=False)
        self.assertEqual(data[0], 0x01)

    def test_decode_unmasked_small_frame(self):
        frame = decode_frame(b"\x81\x05hello")
        self.assertTrue(frame.fin)
        self.assertEqual(frame.opcode, OPCODE_TEXT)
        self.assertEqual(frame.payload, b"hello")
        self.assertEqual(frame.rest, b"")

    def test_decode_medium_length_form(self):
        body = b"z" * 300
        raw = b"\x81\x7e" + struct.pack("!H", 300) + body
        self.assertEqual(decode_frame(raw).payload, body)

    def test_decode_large_length_form(self):
        body = b"q" * 70000
        raw = b"\x81\x7f" + struct.pack("!Q", 70000) + body
        self.assertEqual(len(decode_frame(raw).payload), 70000)

    def test_decode_masked_frame_unmasks(self):
        raw = encode_frame(b"secret", mask=True, mask_key=b"\x0a\x0b\x0c\x0d")
        self.assertEqual(decode_frame(raw).payload, b"secret")

    def test_decode_keeps_trailing_bytes_in_rest(self):
        raw = encode_frame(b"one", mask=False) + encode_frame(b"two", mask=False)
        first = decode_frame(raw)
        self.assertEqual(first.payload, b"one")
        self.assertEqual(decode_frame(first.rest).payload, b"two")

    def test_decode_incomplete_frame_raises(self):
        with self.assertRaises(CdpError) as caught:
            decode_frame(b"\x81\x05hel")
        self.assertEqual(caught.exception.method, "websocket")

    def test_encode_rejects_bad_mask_key(self):
        with self.assertRaises(ValueError):
            encode_frame(b"x", mask_key=b"\x00\x00")


# -- handshake ---------------------------------------------------------------


class HandshakeTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeChrome()
        self.addCleanup(self.server.stop)

    def test_handshake_completes_and_verifies_accept(self):
        ws = WebSocket("127.0.0.1", self.server.port, "/devtools/page/PAGE1", timeout=3.0)
        self.addCleanup(ws.close)
        ws.connect()
        self.assertEqual(ws.accept, accept_key(ws.key))
        ws.send_text(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {}}))
        reply = json.loads(ws.recv_message())
        self.assertEqual(reply["id"], 1)

    def test_handshake_wrong_accept_raises(self):
        server = FakeChrome(accept="not-the-right-token")
        self.addCleanup(server.stop)
        ws = WebSocket("127.0.0.1", server.port, "/devtools/page/PAGE1", timeout=3.0)
        with self.assertRaises(CdpError) as caught:
            ws.connect()
        self.assertIn("accept mismatch", str(caught.exception))

    def test_handshake_non_101_raises(self):
        server = FakeChrome(status_line="403 Forbidden")
        self.addCleanup(server.stop)
        ws = WebSocket("127.0.0.1", server.port, "/devtools/page/PAGE1", timeout=3.0)
        with self.assertRaises(CdpError) as caught:
            ws.connect()
        self.assertIn("403", str(caught.exception))

    def test_handshake_unreachable_port_names_chrome(self):
        ws = WebSocket("127.0.0.1", free_port(), "/devtools/page/X", timeout=1.0)
        with self.assertRaises(CdpError) as caught:
            ws.connect()
        self.assertIn("--remote-debugging-port", str(caught.exception))

    def test_client_frames_are_masked_on_the_wire(self):
        transport = CdpTransport(port=self.server.port, timeout=3.0)
        self.addCleanup(transport.close)
        transport.send_cdp("Runtime.evaluate", {"expression": "window.__savvy.snapshot()"})
        self.assertTrue(wait_for(lambda: self.server.masked_flags))
        self.assertTrue(all(self.server.masked_flags))


# -- discovery ---------------------------------------------------------------


class DiscoverTests(unittest.TestCase):
    def test_discover_picks_page_target(self):
        server = FakeChrome()
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        url = transport.discover()
        self.assertEqual(url, f"ws://127.0.0.1:{server.port}/devtools/page/PAGE1")
        self.assertIn("data:text/html", transport.page_url)

    def test_discover_prefers_matching_target_url(self):
        server = FakeChrome(targets=[
            {"type": "page", "url": "https://one.example/",
             "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/ONE"},
            {"type": "page", "url": "https://two.example/checkout",
             "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/TWO"},
        ])
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, target_url="two.example", timeout=3.0)
        self.assertTrue(transport.discover().endswith("/TWO"))
        self.assertEqual(transport.page_url, "https://two.example/checkout")

    def test_discover_falls_back_when_target_url_missing(self):
        server = FakeChrome()
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, target_url="nowhere", timeout=3.0)
        self.assertTrue(transport.discover().endswith("/PAGE1"))

    def test_discover_without_page_target_raises_with_hint(self):
        server = FakeChrome(targets=[
            {"type": "service_worker", "url": "https://x/sw.js",
             "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/SW"},
        ])
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        with self.assertRaises(CdpError) as caught:
            transport.discover()
        text = str(caught.exception)
        self.assertIn("no page target", text)
        self.assertIn("--remote-debugging-port", text)

    def test_discover_unreachable_port_raises_with_hint(self):
        transport = CdpTransport(port=free_port(), timeout=1.0)
        with self.assertRaises(CdpError) as caught:
            transport.discover()
        self.assertEqual(caught.exception.method, "discover")
        self.assertIn("--remote-debugging-port", str(caught.exception))

    def test_discover_target_without_websocket_url_raises(self):
        server = FakeChrome(targets=[{"type": "page", "url": "about:blank"}])
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        with self.assertRaises(CdpError) as caught:
            transport.discover()
        self.assertIn("webSocketDebuggerUrl", str(caught.exception))


# -- CDP session -------------------------------------------------------------


class SessionTests(unittest.TestCase):
    def make(self, **kwargs):
        server = FakeChrome(**kwargs)
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        self.addCleanup(transport.close)
        return server, transport

    def test_send_cdp_returns_result(self):
        server, transport = self.make()
        result = transport.send_cdp("Runtime.evaluate", {"expression": "1 + 1"})
        self.assertEqual(result["result"]["value"], True)
        self.assertTrue(wait_for(lambda: server.requests))
        self.assertEqual(server.requests[0]["method"], "Runtime.evaluate")

    def test_ids_increase_per_command(self):
        server, transport = self.make()
        transport.send_cdp("Runtime.evaluate", {"expression": "1"})
        transport.send_cdp("Runtime.evaluate", {"expression": "2"})
        self.assertTrue(wait_for(lambda: len(server.requests) >= 2))
        self.assertEqual([r["id"] for r in server.requests], [1, 2])

    def test_events_before_reply_are_skipped_and_stored(self):
        def hook(server, message):
            reply = {"id": message["id"], "result": {"result": {"value": 7}}}
            return [
                encode_frame(json.dumps({"method": "Page.loadEventFired",
                                         "params": {"timestamp": 1}}).encode(),
                             OPCODE_TEXT, mask=False),
                encode_frame(json.dumps({"method": "Network.requestWillBeSent",
                                         "params": {}}).encode(),
                             OPCODE_TEXT, mask=False),
                encode_frame(json.dumps(reply).encode(), OPCODE_TEXT, mask=False),
            ]

        server, transport = self.make(reply_hook=hook)
        result = transport.send_cdp("Runtime.evaluate", {"expression": "x"})
        self.assertEqual(result["result"]["value"], 7)
        self.assertEqual([e["method"] for e in transport.events],
                         ["Page.loadEventFired", "Network.requestWillBeSent"])

    def test_error_reply_raises_with_message(self):
        def hook(server, message):
            reply = {"id": message["id"],
                     "error": {"code": -32601, "message": "'Nope.method' wasn't found"}}
            return [encode_frame(json.dumps(reply).encode(), OPCODE_TEXT, mask=False)]

        server, transport = self.make(reply_hook=hook)
        with self.assertRaises(CdpError) as caught:
            transport.send_cdp("Nope.method", {})
        self.assertEqual(caught.exception.method, "Nope.method")
        self.assertIn("wasn't found", str(caught.exception))
        self.assertIn("-32601", str(caught.exception))

    def test_ping_is_answered_with_pong(self):
        def hook(server, message):
            reply = {"id": message["id"], "result": {"result": {"value": 1}}}
            return [
                encode_frame(b"keepalive", OPCODE_PING, mask=False),
                encode_frame(json.dumps(reply).encode(), OPCODE_TEXT, mask=False),
            ]

        server, transport = self.make(reply_hook=hook)
        transport.send_cdp("Runtime.evaluate", {"expression": "x"})
        self.assertTrue(wait_for(lambda: b"keepalive" in server.pongs))

    def test_fragmented_reply_is_reassembled(self):
        def hook(server, message):
            body = json.dumps({"id": message["id"],
                               "result": {"result": {"value": "split"}}}).encode()
            return [
                encode_frame(body[:10], OPCODE_TEXT, mask=False, fin=False),
                encode_frame(body[10:], OPCODE_CONT, mask=False, fin=True),
            ]

        server, transport = self.make(reply_hook=hook)
        result = transport.send_cdp("Runtime.evaluate", {"expression": "x"})
        self.assertEqual(result["result"]["value"], "split")

    def test_close_frame_mid_call_raises(self):
        def hook(server, message):
            return [encode_frame(b"", OPCODE_CLOSE, mask=False)]

        server, transport = self.make(reply_hook=hook)
        with self.assertRaises(CdpError) as caught:
            transport.send_cdp("Runtime.evaluate", {"expression": "x"})
        self.assertEqual(caught.exception.method, "Runtime.evaluate")
        self.assertIn("closed", str(caught.exception))

    def test_evaluate_exception_details_raise(self):
        def hook(server, message):
            reply = {"id": message["id"], "result": {
                "result": {"type": "object", "subtype": "error"},
                "exceptionDetails": {
                    "text": "Uncaught",
                    "exception": {"description": "SyntaxError: unexpected token"},
                },
            }}
            return [encode_frame(json.dumps(reply).encode(), OPCODE_TEXT, mask=False)]

        server, transport = self.make(reply_hook=hook)
        with self.assertRaises(CdpError) as caught:
            transport.call("snapshot", {})
        self.assertIn("SyntaxError", str(caught.exception))

    def test_connection_is_reused_across_calls(self):
        server, transport = self.make()
        transport.send_cdp("Runtime.evaluate", {"expression": "1"})
        first = transport._ws
        transport.send_cdp("Runtime.evaluate", {"expression": "2"})
        self.assertIs(transport._ws, first)


# -- call dispatch -----------------------------------------------------------


class CallDispatchTests(unittest.TestCase):
    def make(self, elements=None):
        server = FakeChrome(elements=ELEMENTS if elements is None else elements)
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        self.addCleanup(transport.close)
        return server, transport

    def test_unknown_method_is_refused_without_connecting(self):
        transport = CdpTransport(port=free_port(), timeout=1.0)
        with self.assertRaises(CdpError) as caught:
            transport.call("hover", {"ref": 1})
        self.assertEqual(caught.exception.method, "hover")
        self.assertIn("unknown transport method", str(caught.exception))
        self.assertIsNone(transport._ws)

    def test_snapshot_returns_element_list(self):
        server, transport = self.make()
        payload = transport.call("snapshot", {})
        self.assertEqual(len(payload["elements"]), 3)
        first = payload["elements"][0]
        self.assertEqual(first["role"], "button")
        self.assertEqual(first["name"], "Submit order")
        self.assertIn("left", first)
        self.assertIn("top", first)

    def test_snapshot_sends_return_by_value(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        request = server.requests[0]
        self.assertEqual(request["method"], "Runtime.evaluate")
        self.assertTrue(request["params"]["returnByValue"])
        self.assertIn("__savvy", request["params"]["expression"])

    def test_click_dispatches_pressed_and_released_at_center(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        result = transport.call("click", {"ref": 1})
        self.assertEqual(result, {"ok": True, "ref": 1, "x": 40, "y": 25})
        self.assertTrue(wait_for(
            lambda: len([r for r in server.requests
                         if r["method"] == "Input.dispatchMouseEvent"]) == 2))
        events = [r for r in server.requests if r["method"] == "Input.dispatchMouseEvent"]
        self.assertEqual([e["params"]["type"] for e in events],
                         ["mousePressed", "mouseReleased"])
        for event in events:
            self.assertEqual(event["params"]["button"], "left")
            self.assertEqual(event["params"]["clickCount"], 1)
            self.assertEqual((event["params"]["x"], event["params"]["y"]), (40, 25))

    def test_click_scrolls_before_measuring(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        transport.call("click", {"ref": 2})
        centers = [e for e in server.evaluations if "window.__savvy.center(" in e]
        self.assertEqual(len(centers), 1)
        self.assertIn("window.__savvy.center(2)", centers[0])

    def test_fill_sends_text_and_returns_value(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        result = transport.call("fill", {"ref": 2, "text": "a@b.c"})
        self.assertEqual(result, {"ok": True, "ref": 2, "value": "filled-by-fake"})
        fill_js = [e for e in server.evaluations if "window.__savvy.fill(" in e]
        self.assertEqual(len(fill_js), 1)
        self.assertIn(json.dumps("a@b.c"), fill_js[0])

    def test_fill_escapes_quotes_in_text(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        transport.call("fill", {"ref": 2, "text": 'he said "hi"\n'})
        fill_js = [e for e in server.evaluations if "window.__savvy.fill(" in e]
        self.assertIn(json.dumps('he said "hi"\n'), fill_js[0])

    def test_press_maps_enter_to_key_events(self):
        server, transport = self.make()
        transport.call("press", {"key": "Enter"})
        self.assertTrue(wait_for(
            lambda: len([r for r in server.requests
                         if r["method"] == "Input.dispatchKeyEvent"]) == 2))
        events = [r for r in server.requests if r["method"] == "Input.dispatchKeyEvent"]
        self.assertEqual(events[0]["params"]["type"], "keyDown")
        self.assertEqual(events[0]["params"]["key"], "Enter")
        self.assertEqual(events[0]["params"]["windowsVirtualKeyCode"], 13)
        self.assertEqual(events[1]["params"]["type"], "keyUp")
        self.assertNotIn("text", events[1]["params"])

    def test_press_accepts_single_character(self):
        server, transport = self.make()
        transport.call("press", {"key": "a"})
        self.assertTrue(wait_for(lambda: len(server.requests) >= 2))
        self.assertEqual(server.requests[0]["params"]["text"], "a")
        self.assertEqual(server.requests[0]["params"]["code"], "KeyA")

    def test_press_unknown_key_raises(self):
        transport = CdpTransport(port=free_port(), timeout=1.0)
        with self.assertRaises(CdpError) as caught:
            transport.call("press", {"key": "HyperKey"})
        self.assertEqual(caught.exception.method, "press")
        self.assertIn("unknown key", str(caught.exception))

    def test_key_payload_covers_arrows_and_tab(self):
        self.assertEqual(key_payload("Tab")["windowsVirtualKeyCode"], 9)
        self.assertEqual(key_payload("ArrowDown")["windowsVirtualKeyCode"], 40)
        self.assertEqual(key_payload("Escape")["windowsVirtualKeyCode"], 27)

    def test_click_ref_out_of_range_raises(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        with self.assertRaises(CdpError) as caught:
            transport.call("click", {"ref": 9})
        self.assertIn("out of range", str(caught.exception))

    def test_click_without_snapshot_raises(self):
        transport = CdpTransport(port=free_port(), timeout=1.0)
        with self.assertRaises(CdpError) as caught:
            transport.call("click", {"ref": 1})
        self.assertIn("call snapshot() first", str(caught.exception))

    def test_click_ref_must_be_int(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        with self.assertRaises(CdpError) as caught:
            transport.call("click", {"ref": "1"})
        self.assertIn("ref must be an int", str(caught.exception))

    def test_stale_ref_after_navigation_raises(self):
        def hook(server, message):
            expression = str((message.get("params") or {}).get("expression", ""))
            if "window.__savvy.center(" in expression:
                value = None
            else:
                value = server.elements
            return [encode_frame(json.dumps(
                {"id": message["id"], "result": {"result": {"value": value}}}
            ).encode(), OPCODE_TEXT, mask=False)]

        server = FakeChrome(elements=ELEMENTS, reply_hook=hook)
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        self.addCleanup(transport.close)
        transport.call("snapshot", {})
        with self.assertRaises(CdpError) as caught:
            transport.call("click", {"ref": 1})
        self.assertIn("call snapshot() again", str(caught.exception))

    def test_close_then_call_raises(self):
        server, transport = self.make()
        transport.call("snapshot", {})
        transport.close()
        transport.close()  # idempotent
        with self.assertRaises(CdpError) as caught:
            transport.call("snapshot", {})
        self.assertIn("closed", str(caught.exception))


# -- driver integration ------------------------------------------------------


class DriverIntegrationTests(unittest.TestCase):
    def make(self, elements=None):
        server = FakeChrome(elements=ELEMENTS if elements is None else elements)
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=3.0)
        self.addCleanup(transport.close)
        return server, DomDriver(transport)

    def test_snapshot_flows_through_driver(self):
        server, driver = self.make()
        elements = driver.snapshot()
        self.assertEqual([e["ref"] for e in elements], [1, 2, 3])
        self.assertEqual(elements[0]["role"], "button")
        self.assertEqual(elements[0]["name"], "Submit order")
        self.assertTrue(elements[0]["enabled"])
        self.assertEqual(elements[1]["value"], "")
        self.assertEqual(driver.to_element_table(), {1, 2, 3})

    def test_assert_text_sees_snapshot_names(self):
        server, driver = self.make()
        self.assertTrue(driver.assert_text("submit order"))
        self.assertFalse(driver.assert_text("checkout"))

    def test_click_and_fill_reach_the_transport(self):
        server, driver = self.make()
        driver.snapshot()
        self.assertEqual(driver.click(1)["x"], 40)
        self.assertEqual(driver.fill(2, "hi@example.com")["value"], "filled-by-fake")
        self.assertTrue(wait_for(
            lambda: len([r for r in server.requests
                         if r["method"] == "Input.dispatchMouseEvent"]) == 2))
        self.assertTrue(any("hi@example.com" in e for e in server.evaluations))

    def test_press_reaches_the_transport(self):
        server, driver = self.make()
        self.assertTrue(driver.press("Enter")["ok"])
        self.assertTrue(wait_for(
            lambda: len([r for r in server.requests
                         if r["method"] == "Input.dispatchKeyEvent"]) == 2))

    def test_driver_wraps_transport_failure(self):
        driver = DomDriver(CdpTransport(port=free_port(), timeout=1.0))
        with self.assertRaises(DomError) as caught:
            driver.snapshot()
        self.assertEqual(caught.exception.method, "snapshot")
        self.assertIn("--remote-debugging-port", str(caught.exception))

    def test_driver_drops_malformed_elements(self):
        mixed = ELEMENTS + [None, {}, {"role": ""}]
        server, driver = self.make(elements=mixed)
        self.assertEqual([e["ref"] for e in driver.snapshot()], [1, 2, 3])


def _result_frame(message, result):
    reply = {"id": message.get("id"), "result": result}
    return [encode_frame(json.dumps(reply).encode(), OPCODE_TEXT, mask=False)]


class MethodChrome(FakeChrome):
    """FakeChrome with per-CDP-method result handlers (or [] to stay silent)."""

    def __init__(self, handlers=None, **kwargs):
        self.handlers = dict(handlers or {})
        super().__init__(reply_hook=self._hook, **kwargs)

    def _hook(self, server, message):
        method = message.get("method")
        if method not in self.handlers:
            return None
        handler = self.handlers[method]
        result = handler(message.get("params") or {})
        if result is None:
            return None
        if isinstance(result, list):
            return result
        return _result_frame(message, result)


AX_NODES = [
    {"nodeId": "0", "ignored": True, "role": {"value": "none"},
     "name": {"value": ""}},
    {"nodeId": "1", "ignored": False, "role": {"value": "button"},
     "name": {"value": "Sign in"}, "value": {"value": ""},
     "properties": [], "backendDOMNodeId": 10},
    {"nodeId": "2", "ignored": False, "role": {"value": "textbox"},
     "name": {"value": "Email"}, "value": {"value": ""},
     "properties": [{"name": "disabled", "value": {"value": False}}],
     "backendDOMNodeId": 11},
    {"nodeId": "3", "ignored": False, "role": {"value": "combobox"},
     "name": {"value": "Country"}, "value": {"value": "India"},
     "properties": [], "backendDOMNodeId": 12},
    {"nodeId": "4", "ignored": False, "role": {"value": "button"},
     "name": {"value": "Upload file"}, "value": {"value": ""},
     "properties": [{"name": "disabled", "value": {"value": True}}],
     "backendDOMNodeId": 13},
]


class A11yTransportTests(unittest.TestCase):
    def make(self, handlers=None):
        server = MethodChrome(handlers or {})
        self.addCleanup(server.stop)
        transport = CdpTransport(port=server.port, timeout=2.0)
        self.addCleanup(transport.close)
        return server, transport

    def test_a11y_snapshot_filters_ignored_and_assigns_stable_ids(self):
        server, transport = self.make({
            "Accessibility.getFullAXTree": lambda params: {"nodes": AX_NODES},
        })
        payload = transport.call("a11y_snapshot", {})
        elements = payload["elements"]
        self.assertEqual([e["ref"] for e in elements], [1, 2, 3, 4])
        self.assertEqual([e["role"] for e in elements],
                         ["button", "textbox", "combobox", "button"])
        self.assertEqual([e["backend_node_id"] for e in elements],
                         [10, 11, 12, 13])
        self.assertTrue(elements[0]["enabled"])
        self.assertFalse(elements[3]["enabled"])
        self.assertTrue(all(e["id"].startswith("a11y-") for e in elements))
        again = transport.call("a11y_snapshot", {})["elements"]
        self.assertEqual([e["id"] for e in elements], [e["id"] for e in again])

    def test_a11y_click_uses_backend_box_model_and_mouse_events(self):
        server, transport = self.make({
            "Accessibility.getFullAXTree": lambda params: {"nodes": AX_NODES},
            "DOM.getBoxModel": lambda params: {
                "model": {"content": [10, 20, 110, 20, 110, 40, 10, 40]}},
            "Input.dispatchMouseEvent": lambda params: {},
        })
        transport.call("a11y_snapshot", {})
        result = transport.call("click", {"ref": 1})
        self.assertEqual(result, {"ok": True, "ref": 1, "x": 60, "y": 30})
        events = [r for r in server.requests
                  if r["method"] == "Input.dispatchMouseEvent"]
        self.assertEqual([e["params"]["type"] for e in events],
                         ["mousePressed", "mouseReleased"])

    def test_a11y_fill_select_and_upload_are_selector_free(self):
        calls = []

        def call_fn(params):
            calls.append(params)
            fn = params.get("functionDeclaration", "")
            value = (params.get("arguments") or [{}])[0].get("value", "")
            if "options" in fn:
                return {"result": {"value": {"ok": True, "value": value}}}
            return {"result": {"value": {"ok": True, "value": value}}}

        server, transport = self.make({
            "Accessibility.getFullAXTree": lambda params: {"nodes": AX_NODES},
            "DOM.resolveNode": lambda params: {
                "object": {"objectId": f"obj-{params.get('backendNodeId')}"}},
            "Runtime.callFunctionOn": call_fn,
            "DOM.setFileInputFiles": lambda params: {},
        })
        transport.call("a11y_snapshot", {})
        filled = transport.call("fill", {"ref": 2, "text": "a@b.c"})
        self.assertEqual(filled["value"], "a@b.c")
        selected = transport.call("select", {"ref": 3, "value": "Germany"})
        self.assertEqual(selected["value"], "Germany")
        uploaded = transport.call("upload", {"ref": 4, "path": "/tmp/report.txt"})
        self.assertEqual(uploaded["value"], "report.txt")
        self.assertEqual(uploaded["files"], 1)
        file_calls = [r for r in server.requests
                      if r["method"] == "DOM.setFileInputFiles"]
        self.assertEqual(file_calls[0]["params"],
                         {"files": ["/tmp/report.txt"], "backendNodeId": 13})
        self.assertTrue(all("selector" not in json.dumps(r).lower()
                            for r in server.requests if r["method"] != "Runtime.evaluate"))

    def test_a11y_actions_require_a11y_snapshot_first(self):
        _, transport = self.make()
        with self.assertRaises(CdpError) as caught:
            transport.call("click", {"ref": 1})
        self.assertIn("snapshot", str(caught.exception))
        with self.assertRaises(CdpError) as caught:
            transport.call("upload", {"ref": 1, "path": "/tmp/a.txt"})
        self.assertIn("a11y_snapshot", str(caught.exception))

    def test_navigate_scroll_and_screenshot(self):
        png = b"\x89PNG\r\n\x1a\nfake-image"
        server, transport = self.make({
            "Page.navigate": lambda params: {"frameId": "FRAME1"},
            "Runtime.evaluate": lambda params: {
                "result": {"value": {"x": 0, "y": 140}}},
            "Page.captureScreenshot": lambda params: {
                "data": base64.b64encode(png).decode("ascii")},
        })
        nav = transport.call("navigate", {"url": "https://example.test/page"})
        self.assertTrue(nav["ok"])
        self.assertEqual(nav["frame_id"], "FRAME1")
        with self.assertRaises(CdpError) as caught:
            transport.call("navigate", {"url": "javascript:alert(1)"})
        self.assertEqual(caught.exception.method, "navigate")
        scroll = transport.call("scroll", {"dx": 0, "dy": 140})
        self.assertEqual(scroll["y"], 140)
        shot = transport.call("screenshot", {})
        self.assertEqual(shot["format"], "png")
        self.assertEqual(base64.b64decode(shot["data"]), png)

    def test_screenshot_rejects_bad_base64(self):
        _, transport = self.make({
            "Page.captureScreenshot": lambda params: {"data": "not-base64!!"},
        })
        with self.assertRaises(CdpError) as caught:
            transport.call("screenshot", {})
        self.assertEqual(caught.exception.method, "screenshot")

    def test_timeout_is_reported_with_method_and_message(self):
        server, transport = self.make({"Runtime.evaluate": lambda params: []})
        transport.timeout = 0.2
        started = time.time()
        with self.assertRaises(CdpError) as caught:
            transport.call("scroll", {"dy": 10})
        self.assertEqual(caught.exception.method, "scroll")
        self.assertIn("timed out", str(caught.exception))
        self.assertLess(time.time() - started, 2.0)
        transport.close()


class FakeProcess:
    def __init__(self, poll_value=None):
        self.args = None
        self.poll_value = poll_value
        self.terminated = False
        self.killed = False
        self.wait_timeouts = []

    def poll(self):
        return self.poll_value

    def terminate(self):
        self.terminated = True
        self.poll_value = 0

    def kill(self):
        self.killed = True
        self.poll_value = -9

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        return self.poll_value


class ChromiumLaunchTests(unittest.TestCase):
    def test_find_chromium_prefers_env_override(self):
        with mock.patch.dict(os.environ, {"SAVVY_CHROMIUM": "/custom/chrome"}, clear=False), \
                mock.patch("savvy.browser_cdp.os.path.isfile",
                           side_effect=lambda path: path == "/custom/chrome"), \
                mock.patch("savvy.browser_cdp.os.access", return_value=True):
            self.assertEqual(find_chromium(), "/custom/chrome")

    def test_launch_success_and_close_cleans_profile(self):
        proc = FakeProcess(poll_value=None)
        seen = {}

        def popen(args, **kwargs):
            seen["args"] = args
            seen["kwargs"] = kwargs
            return proc

        launched = launch_chromium(
            binary="/usr/bin/chromium-browser", timeout=1.0,
            popen=popen, probe=lambda port: True, sleep=lambda _: None)
        self.assertIsInstance(launched, ChromiumProcess)
        self.assertIn("--remote-debugging-port=%d" % launched.port, seen["args"])
        self.assertIn("--headless=new", seen["args"])
        self.assertTrue(os.path.isdir(launched.profile_dir))
        launched.close()
        self.assertTrue(proc.terminated)
        self.assertFalse(os.path.exists(launched.profile_dir))
        launched.close()  # idempotent
        self.assertTrue(proc.terminated)

    def test_launch_timeout_kills_child_and_removes_profile(self):
        proc = FakeProcess(poll_value=None)
        with tempfile.TemporaryDirectory() as tmp:
            profile = os.path.join(tmp, "profile")
            os.makedirs(profile)
            ticks = iter([0.0, 0.0, 1.0, 2.0])
            with mock.patch("savvy.browser_cdp.tempfile.mkdtemp",
                            return_value=profile):
                with self.assertRaises(CdpError) as caught:
                    launch_chromium(
                        binary="/usr/bin/chromium-browser", timeout=0.05,
                        popen=lambda args, **kwargs: proc,
                        probe=lambda port: False,
                        sleep=lambda _: None,
                        monotonic=lambda: next(ticks, 99.0))
            self.assertEqual(caught.exception.method, "launch")
            self.assertIn("within", str(caught.exception))
            self.assertTrue(proc.terminated)
            self.assertFalse(os.path.exists(profile))

    def test_launch_missing_binary_is_honest(self):
        with mock.patch("savvy.browser_cdp.find_chromium", return_value=None):
            with self.assertRaises(CdpError) as caught:
                launch_chromium(timeout=0.1)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("SAVVY_CHROMIUM", str(caught.exception))


class FrameScopingTests(unittest.TestCase):
    """Frame switch over the DOM helper; a11y snapshots delegate inside a frame."""

    def make(self):
        transport = CdpTransport(port=free_port(), timeout=1.0)
        self.addCleanup(transport.close)
        calls = []
        state = {"depth": 0}

        def fake_send(method, params=None):
            calls.append((method, dict(params or {})))
            if method == "Runtime.evaluate":
                expression = params["expression"]
                if "return window.__savvy.enterFrameIndex(" in expression:
                    if "enterFrameIndex(1)" in expression:
                        return {"result": {"value": {"ok": False,
                                                     "error": "no iframe at index 1"}}}
                    if "enterFrameIndex(9)" in expression:
                        return {"result": {"value": {"ok": False,
                                                     "error": "cross-origin iframe"}}}
                    state["depth"] += 1
                    return {"result": {"value": {"ok": True, "index": 0,
                                                 "depth": state["depth"],
                                                 "name": "pay",
                                                 "src": "https://pay.test/frame"}}}
                if "return window.__savvy.exitFrame();" in expression:
                    state["depth"] = max(0, state["depth"] - 1)
                    return {"result": {"value": {"ok": True,
                                                 "depth": state["depth"]}}}
                if "return window.__savvy.depth();" in expression:
                    return {"result": {"value": state["depth"]}}
                if "return window.__savvy.snapshot()" in expression:
                    return {"result": {"value": [
                        {"ref": 1, "role": "button", "name": "Continue",
                         "value": "", "enabled": True, "visible": True,
                         "left": 1, "top": 2, "width": 30, "height": 10}]}}
                if "window.__savvy.center(" in expression:
                    return {"result": {"value": {"x": 20, "y": 10,
                                                 "width": 30, "height": 10}}}
            if method == "Input.dispatchMouseEvent":
                return {"result": {}}
            raise AssertionError(f"unexpected CDP call {method} {params}")

        transport.send_cdp = fake_send
        return transport, calls

    def test_frame_index_switches_and_returns_frame_metadata(self):
        transport, calls = self.make()
        result = transport.call("frame", {"index": 0})
        self.assertEqual(result, {"ok": True, "frame": {
            "index": 0, "depth": 1, "name": "pay",
            "src": "https://pay.test/frame"}})
        self.assertTrue(transport._frame_active)
        self.assertIn("return window.__savvy.enterFrameIndex(0);",
                      calls[0][1]["expression"])
        self.assertIn("window.__savvy = {", calls[0][1]["expression"])

    def test_a11y_snapshot_inside_frame_uses_dom_snapshot(self):
        transport, calls = self.make()
        transport.call("frame", {"index": 0})
        payload = transport.call("a11y_snapshot", {})
        self.assertEqual(payload["elements"][0]["name"], "Continue")
        methods = [c[0] for c in calls]
        self.assertNotIn("Accessibility.getFullAXTree", methods)
        self.assertTrue(any("snapshot" in c[1].get("expression", "")
                            for c in calls if c[0] == "Runtime.evaluate"))

    def test_click_inside_frame_uses_center_offset(self):
        transport, calls = self.make()
        transport.call("frame", {"index": 0})
        transport.call("snapshot", {})
        transport.call("click", {"ref": 1})
        events = [c for c in calls if c[0] == "Input.dispatchMouseEvent"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0][1]["x"], 20)

    def test_frame_top_returns_to_page_scope(self):
        transport, calls = self.make()
        transport.call("frame", {"index": 0})
        result = transport.call("frame", {"top": True})
        self.assertEqual(result, {"ok": True, "top": True, "depth": 0})
        self.assertFalse(transport._frame_active)
        self.assertIn("return window.__savvy.exitFrame();",
                      calls[-1][1]["expression"])

    def test_frame_errors_fail_closed(self):
        transport, _calls = self.make()
        with self.assertRaises(CdpError) as caught:
            transport.call("frame", {"index": 1})
        self.assertEqual(caught.exception.method, "frame")
        self.assertIn("no iframe at index 1", str(caught.exception))
        with self.assertRaises(CdpError) as caught:
            transport.call("frame", {"index": 9})
        self.assertIn("cross-origin iframe", str(caught.exception))
        with self.assertRaises(CdpError) as caught:
            transport.call("frame", {"index": -1})
        self.assertIn("non-negative int", str(caught.exception))

    def test_upload_inside_frame_is_refused(self):
        transport, _calls = self.make()
        transport.call("frame", {"index": 0})
        with self.assertRaises(CdpError) as caught:
            transport.call("upload", {"ref": 1, "files": ["/tmp/a.txt"]})
        self.assertEqual(caught.exception.method, "upload")
        self.assertIn("inside a frame", str(caught.exception))

    def test_nested_frame_entry_pushes_and_exits_one_level(self):
        transport, _calls = self.make()
        first = transport.call("frame", {"index": 0})
        second = transport.call("frame", {"index": 0})
        self.assertEqual((first["frame"]["depth"], second["frame"]["depth"]), (1, 2))
        exited = transport.call("frame", {"top": True})
        self.assertEqual(exited["depth"], 1)
        self.assertTrue(transport._frame_active)
        final = transport.call("frame", {"top": True})
        self.assertEqual(final["depth"], 0)
        self.assertFalse(transport._frame_active)

    def test_frame_scope_fails_closed_when_the_frame_disappears(self):
        transport, _calls = self.make()

        def fake_send(method, params=None):
            if method == "Runtime.evaluate":
                if "return window.__savvy.depth();" in params["expression"]:
                    return {"result": {"value": 0}}
                if "return window.__savvy.enterFrameIndex(" in params["expression"]:
                    return {"result": {"value": {"ok": True, "index": 0, "depth": 1,
                                                 "name": "pay",
                                                 "src": "https://pay.test/frame"}}}
                if "return window.__savvy.exitFrame();" in params["expression"]:
                    return {"result": {"value": {"ok": True, "depth": 0}}}
            if method == "Accessibility.getFullAXTree":
                raise AssertionError("must not fall back to the top page a11y tree")
            raise AssertionError(f"unexpected CDP call {method} {params}")

        transport.send_cdp = fake_send
        transport.call("frame", {"index": 0})
        self.assertTrue(transport._frame_active)
        with self.assertRaises(CdpError) as caught:
            transport.call("a11y_snapshot", {})
        self.assertEqual(caught.exception.method, "a11y_snapshot")
        self.assertIn("frame_detached", str(caught.exception))
        self.assertTrue(transport._frame_active)
        transport.call("frame", {"top": True})
        self.assertFalse(transport._frame_active)

    def test_a11y_snapshot_frame_detached_script_error_is_typed(self):
        transport, _calls = self.make()

        def fake_send(method, params=None):
            if method == "Runtime.evaluate":
                if "return window.__savvy.depth();" in params["expression"]:
                    return {"exceptionDetails": {
                        "text": "Uncaught",
                        "exception": {"description":
                                      "Error: frame_detached: removed"}}}
                if "return window.__savvy.enterFrameIndex(" in params["expression"]:
                    return {"result": {"value": {"ok": True, "index": 0, "depth": 1,
                                                 "name": "pay",
                                                 "src": "https://pay.test/frame"}}}
            raise AssertionError(f"unexpected CDP call {method} {params}")

        transport.send_cdp = fake_send
        transport.call("frame", {"index": 0})
        with self.assertRaises(CdpError) as caught:
            transport.call("a11y_snapshot", {})
        self.assertIn("frame_detached", str(caught.exception))

    def test_other_frame_scope_errors_are_not_relabelled_detached(self):
        transport, _calls = self.make()

        def fake_send(method, params=None):
            if method == "Runtime.evaluate":
                if "return window.__savvy.depth();" in params["expression"]:
                    return {"exceptionDetails": {"text": "websocket dropped"}}
                if "return window.__savvy.enterFrameIndex(" in params["expression"]:
                    return {"result": {"value": {"ok": True, "index": 0, "depth": 1,
                                                 "name": "pay",
                                                 "src": "https://pay.test/frame"}}}
            raise AssertionError(f"unexpected CDP call {method} {params}")

        transport.send_cdp = fake_send
        transport.call("frame", {"index": 0})
        with self.assertRaises(CdpError) as caught:
            transport.call("a11y_snapshot", {})
        self.assertNotIn("frame_detached", str(caught.exception))

    def test_hash_navigate_clears_js_frame_scope(self):
        transport = CdpTransport(port=free_port(), timeout=1.0)
        self.addCleanup(transport.close)
        calls = []

        def fake_send(method, params=None):
            calls.append((method, dict(params or {})))
            if method == "Page.navigate":
                return {"frameId": "FRAME-1"}
            if method == "Runtime.evaluate":
                expression = params["expression"]
                if "return window.__savvy.enterFrameIndex(" in expression:
                    return {"result": {"value": {"ok": True, "index": 0, "depth": 1,
                                                 "name": "pay",
                                                 "src": "https://pay.test/frame"}}}
                if "window.__savvy.frames = [];" in expression:
                    return {"result": {"value": True}}
            raise AssertionError(f"unexpected CDP call {method} {params}")

        transport.send_cdp = fake_send
        transport.call("frame", {"index": 0})
        nav = transport.call("navigate", {"url": "https://pay.test/top#section2"})
        self.assertTrue(nav["ok"])
        self.assertFalse(transport._frame_active)
        self.assertTrue(any(
            "window.__savvy.frames = [];" in c[1].get("expression", "")
            for c in calls if c[0] == "Runtime.evaluate"))

    def test_helper_exposes_frame_scope(self):
        from savvy.browser_cdp import _HELPER_JS
        self.assertIn("enterFrameIndex", _HELPER_JS)
        self.assertIn("exitFrame", _HELPER_JS)
        self.assertIn("window.__savvy.scope()", _HELPER_JS)
        self.assertIn("frames: []", _HELPER_JS)
        self.assertIn("depth()", _HELPER_JS)
        self.assertIn("requireScope", _HELPER_JS)
        self.assertIn("frame_detached", _HELPER_JS)


if __name__ == "__main__":
    unittest.main()
