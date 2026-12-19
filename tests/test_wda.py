"""WDA driver tests: scripted transport, normalized->points mapping,
logical-vs-physical coordinates, typed errors, and a no-network guarantee.

All HTTP is faked: FakeTransport scripts responses by (method, path), and the
no-network test patches urllib.request.urlopen to raise so an accidental
socket would be loud. UrllibTransport is never exercised.
"""
import base64
import struct
import sys
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.wda import (  # noqa: E402
    HttpTransport, UrllibTransport, WdaClient, WdaError, WdaNotReady,
)

SESSION = "s1"
WINDOW = {"value": {"width": 390, "height": 844}}  # logical points


def png_bytes(width: int, height: int) -> bytes:
    """Minimal PNG header: signature + IHDR chunk (enough for size parsing)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    chunk = b"IHDR" + ihdr
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + chunk
            + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF))


SCREEN_PNG = png_bytes(1170, 2532)  # physical pixels, 3x the logical window


class FakeTransport:
    """Scripted HttpTransport: records every call, returns canned responses."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def request(self, method, path, json_body=None):
        self.calls.append((method, path, json_body))
        try:
            response = self.responses[(method, path)]
        except KeyError:
            raise AssertionError(f"unexpected request {method} {path}") from None
        if isinstance(response, Exception):
            raise response
        return response


def make_client(responses=None):
    responses = dict(responses or {})
    responses.setdefault(("GET", f"/session/{SESSION}/window/size"), WINDOW)
    transport = FakeTransport(responses)
    return WdaClient(transport, SESSION), transport


class CoordinateTests(unittest.TestCase):
    def test_logical_vs_physical(self):
        """window_size is logical points; the screenshot is physical pixels."""
        client, _ = make_client({
            ("GET", f"/session/{SESSION}/screenshot"):
                {"value": base64.b64encode(SCREEN_PNG).decode()},
        })
        self.assertEqual(client.window_size(), (390, 844))
        self.assertEqual(client.screenshot(), SCREEN_PNG)
        self.assertEqual(client.screenshot_size(), (1170, 2532))
        self.assertAlmostEqual(client.scale_factor(), 3.0)
        self.assertEqual(client.to_physical(195, 211), (585, 633))

    def test_tap_normalized_to_points(self):
        client, transport = make_client({
            ("POST", f"/session/{SESSION}/wda/tap/0"): {"value": {}},
        })
        client.tap(500, 250)  # midpoint x, quarter y
        self.assertEqual(transport.calls, [
            ("GET", f"/session/{SESSION}/window/size", None),
            ("POST", f"/session/{SESSION}/wda/tap/0", {"x": 195, "y": 211}),
        ])

    def test_tap_clamps_to_window(self):
        client, transport = make_client({
            ("POST", f"/session/{SESSION}/wda/tap/0"): {"value": {}},
        })
        client.tap(1000, 1000)
        self.assertEqual(transport.calls[-1][2], {"x": 389, "y": 843})

    def test_swipe_args(self):
        client, transport = make_client({
            ("POST", f"/session/{SESSION}/wda/dragfromandto"): {"value": {}},
        })
        client.swipe(100, 500, 900, 500, duration_ms=250)
        self.assertEqual(transport.calls[-1][2], {
            "fromX": 39, "fromY": 422, "toX": 351, "toY": 422,
            "duration": 0.25,
        })

    def test_type_text_json_body(self):
        client, transport = make_client({
            ("POST", f"/session/{SESSION}/wda/keys"): {"value": {}},
        })
        client.type_text("hello world")
        self.assertEqual(transport.calls[-1][2], {"value": ["hello world"]})


class ReadTests(unittest.TestCase):
    def test_screenshot_base64_decode(self):
        client, _ = make_client({
            ("GET", f"/session/{SESSION}/screenshot"):
                {"value": base64.b64encode(SCREEN_PNG).decode()},
        })
        self.assertEqual(client.screenshot(), SCREEN_PNG)

    def test_source_returns_xml(self):
        client, _ = make_client({
            ("GET", f"/session/{SESSION}/source"): {"value": "<AppiumAUT/>"},
        })
        self.assertEqual(client.source(), "<AppiumAUT/>")

    def test_status_returns_value(self):
        client, _ = make_client({
            ("GET", "/status"): {"value": {"ready": True, "state": "success"}},
        })
        self.assertTrue(client.status()["ready"])

    def test_status_missing_value_is_not_ready(self):
        client, _ = make_client({("GET", "/status"): {}})
        with self.assertRaises(WdaNotReady) as ctx:
            client.status()
        self.assertEqual(ctx.exception.path, "/status")
        self.assertIsNone(ctx.exception.status)

    def test_status_reports_not_ready(self):
        client, _ = make_client({
            ("GET", "/status"): {"value": {"ready": False, "state": "failure"}},
        })
        with self.assertRaises(WdaNotReady):
            client.status()


class ButtonTests(unittest.TestCase):
    def test_home_uses_press_button(self):
        client, transport = make_client({
            ("POST", f"/session/{SESSION}/wda/pressButton"): {"value": {}},
        })
        client.home()
        self.assertEqual(transport.calls[-1],
                         ("POST", f"/session/{SESSION}/wda/pressButton",
                          {"name": "home"}))

    def test_back_is_edge_swipe(self):
        client, transport = make_client({
            ("POST", f"/session/{SESSION}/wda/dragfromandto"): {"value": {}},
        })
        client.back()
        body = transport.calls[-1][2]
        self.assertEqual((body["fromX"], body["fromY"]), (1, 422))
        self.assertGreater(body["toX"], body["fromX"])


class ErrorTests(unittest.TestCase):
    def test_error_response_raises_wda_error(self):
        path = f"/session/{SESSION}/window/size"
        client, _ = make_client({
            ("GET", path): {"value": {"error": "invalid session id"}},
        })
        with self.assertRaises(WdaError) as ctx:
            client.window_size()
        self.assertEqual(ctx.exception.path, path)
        self.assertIn("invalid session id", str(ctx.exception))

    def test_error_carries_http_status(self):
        err = WdaError("GET", "/status", 500, "boom")
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual((err.path, err.status), ("/status", 500))
        self.assertIn("/status", str(err))
        self.assertIn("500", str(err))

    def test_not_ready_is_wda_error(self):
        self.assertTrue(issubclass(WdaNotReady, WdaError))

    def test_transport_failure_propagates(self):
        path = f"/session/{SESSION}/window/size"
        client, _ = make_client({
            ("GET", path): WdaNotReady("GET", path, None, "unreachable"),
        })
        with self.assertRaises(WdaNotReady):
            client.window_size()

    def test_malformed_window_size(self):
        path = f"/session/{SESSION}/window/size"
        client, _ = make_client({("GET", path): {"value": {"width": "wide"}}})
        with self.assertRaises(WdaError):
            client.window_size()

    def test_malformed_screenshot(self):
        path = f"/session/{SESSION}/screenshot"
        client, _ = make_client({("GET", path): {"value": "not base64!!"}})
        with self.assertRaises(WdaError):
            client.screenshot()


class NoNetworkTests(unittest.TestCase):
    def test_urllib_is_never_called(self):
        client, _ = make_client({
            ("POST", f"/session/{SESSION}/wda/tap/0"): {"value": {}},
        })
        with mock.patch("savvy.drivers.wda.urllib.request.urlopen",
                        side_effect=AssertionError("network used")):
            client.tap(500, 250)
            transport = UrllibTransport()  # constructing is inert: no socket
            self.assertEqual(transport.base_url, "http://localhost:8100")
            self.assertEqual(transport.timeout_s, 10.0)

    def test_fake_transport_satisfies_protocol(self):
        self.assertIsInstance(FakeTransport(), HttpTransport)

    def test_default_client_is_explicit_transport_only(self):
        # WdaClient requires a transport: nothing is constructed implicitly.
        with self.assertRaises(TypeError):
            WdaClient(base_session_id=SESSION)  # type: ignore[call-arg]


if __name__ == "__main__":
    unittest.main()
