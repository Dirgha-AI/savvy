"""NOCA transport tests: typed errors, token masking, TLS context choice,
header sanitization and loopback round-trips against the fake service.

No network beyond 127.0.0.1: the fake NOCA service is a stdlib http.server.
"""
import json
import socket
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "noca"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(FIXTURES))

import noca_fake_service  # noqa: E402

from savvy.noca_transport import (  # noqa: E402
    DEFAULT_TIMEOUT_S,
    MAX_TIMEOUT_S,
    NocaAuthError,
    NocaNotFound,
    NocaProtocolError,
    NocaResponse,
    NocaTimeout,
    NocaTransport,
    NocaUnreachable,
    UrllibNocaTransport,
    sanitize_headers,
)


def free_port():
    """A loopback port nothing is listening on right now."""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class ResponseTests(unittest.TestCase):
    def test_json_and_content_hash(self):
        response = NocaResponse(200, {}, b'{"a": 1}')
        self.assertEqual(response.json(), {"a": 1})
        self.assertTrue(response.ok)
        self.assertEqual(
            response.sha256,
            "f9d86028c6e0d64e225186f96acb69338b2c59764df79162107f5c4bb34d1310",
        )

    def test_http_error_status_is_not_ok(self):
        self.assertFalse(NocaResponse(500, {}, b"{}").ok)

    def test_invalid_json_raises_protocol_error(self):
        response = NocaResponse(200, {}, b"not json")
        with self.assertRaises(NocaProtocolError) as ctx:
            response.json()
        self.assertEqual(ctx.exception.code, "bad_response")

    def test_headers_are_sanitized_on_construction(self):
        response = NocaResponse(200, {
            "Authorization": "Bearer secret",
            "Set-Cookie": "session=secret",
            "X-Service-Token": "secret",
            "Content-Type": "application/json",
        }, b"{}")
        self.assertEqual(response.headers, {"Content-Type": "application/json"})

    def test_sanitize_headers_caps_values(self):
        self.assertEqual(len(sanitize_headers({"X-Big": "a" * 5000})["X-Big"]), 4096)

    def test_body_must_be_bytes(self):
        with self.assertRaises(TypeError):
            NocaResponse(200, {}, "text")  # type: ignore[arg-type]


class TransportConstructionTests(unittest.TestCase):
    def test_timeout_is_bounded(self):
        for bad in (0, -1, MAX_TIMEOUT_S + 1, "soon"):
            with self.subTest(timeout=bad):
                with self.assertRaises(ValueError):
                    UrllibNocaTransport("https://h:1", timeout_s=bad)
        self.assertEqual(UrllibNocaTransport("https://h:1").timeout_s,
                         DEFAULT_TIMEOUT_S)
        self.assertEqual(UrllibNocaTransport("https://h:1", timeout_s=MAX_TIMEOUT_S).timeout_s,
                         MAX_TIMEOUT_S)

    def test_base_url_must_be_http_without_credentials(self):
        for bad in ("", "h:8000", "ftp://h", "https://user:pass@h", "https://h?q=1"):
            with self.subTest(base_url=bad):
                with self.assertRaises(ValueError):
                    UrllibNocaTransport(bad)

    def test_ca_path_requires_https(self):
        with self.assertRaises(ValueError):
            UrllibNocaTransport("http://h:1", ca_path="/tmp/ca.pem")

    def test_repr_masks_token(self):
        transport = UrllibNocaTransport("https://h:1", token="sekret-token")
        self.assertNotIn("sekret-token", repr(transport))
        self.assertNotIn("sekret-token", str(transport))
        self.assertIn("auth=set", repr(transport))
        self.assertIn("auth=unset", repr(UrllibNocaTransport("https://h:1")))

    def test_ssl_context_uses_ca_path_when_given(self):
        transport = UrllibNocaTransport("https://h:1", ca_path="/tmp/ca.pem")
        with mock.patch("ssl.create_default_context", return_value=mock.Mock()) as factory:
            transport._ssl_context()
        factory.assert_called_once_with(cafile="/tmp/ca.pem")
        plain = UrllibNocaTransport("https://h:1")
        with mock.patch("ssl.create_default_context", return_value=mock.Mock()) as factory:
            plain._ssl_context()
        factory.assert_called_once_with()

    def test_transport_satisfies_protocol(self):
        self.assertIsInstance(UrllibNocaTransport("https://h:1"), NocaTransport)

    def test_method_and_path_validation(self):
        transport = UrllibNocaTransport("https://h:1")
        with self.assertRaises(ValueError):
            transport.request("PUT", "/x")
        with self.assertRaises(ValueError):
            transport.request("GET", "x")


class TransportErrorMappingTests(unittest.TestCase):
    def test_socket_timeout_maps_to_typed_timeout(self):
        transport = UrllibNocaTransport("https://h:1")
        with mock.patch("urllib.request.urlopen",
                        side_effect=socket.timeout("timed out")):
            with self.assertRaises(NocaTimeout) as ctx:
                transport.request("GET", "/x")
        self.assertEqual(ctx.exception.code, "timeout")

    def test_url_error_timeout_reason_maps_to_timeout(self):
        transport = UrllibNocaTransport("https://h:1")
        error = urllib.error.URLError(socket.timeout("timed out"))
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(NocaTimeout):
                transport.request("GET", "/x")

    def test_url_error_maps_to_unreachable(self):
        transport = UrllibNocaTransport("https://h:1")
        error = urllib.error.URLError(ConnectionRefusedError("refused"))
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(NocaUnreachable) as ctx:
                transport.request("GET", "/x")
        self.assertEqual(ctx.exception.code, "unreachable")

    def test_closed_port_is_unreachable(self):
        # Windows retransmits SYNs to a closed loopback port for ~2 s before
        # refusing, so keep the timeout well above that budget.
        transport = UrllibNocaTransport(f"http://127.0.0.1:{free_port()}",
                                        timeout_s=DEFAULT_TIMEOUT_S)
        with self.assertRaises(NocaUnreachable):
            transport.request("GET", "/health")


class LoopbackTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = noca_fake_service.FakeNocaService()
        cls.base_url = cls.service.start()

    @classmethod
    def tearDownClass(cls):
        cls.service.stop()

    def setUp(self):
        self.service.requests.clear()

    def test_missing_token_is_auth_denied(self):
        transport = UrllibNocaTransport(self.base_url, timeout_s=5)
        with self.assertRaises(NocaAuthError) as ctx:
            transport.request("GET", "/v1/tools")
        self.assertEqual(ctx.exception.code, "auth_denied")
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn(noca_fake_service.TOKEN, str(ctx.exception))

    def test_wrong_token_is_auth_denied(self):
        transport = UrllibNocaTransport(self.base_url, token="wrong", timeout_s=5)
        with self.assertRaises(NocaAuthError) as ctx:
            transport.request("GET", "/v1/tools")
        self.assertEqual(ctx.exception.status, 403)
        self.assertNotIn("wrong", str(ctx.exception))

    def test_unknown_route_is_not_found(self):
        transport = UrllibNocaTransport(
            self.base_url, token=noca_fake_service.TOKEN, timeout_s=5)
        with self.assertRaises(NocaNotFound) as ctx:
            transport.request("GET", "/v1/unknown")
        self.assertEqual(ctx.exception.code, "not_found")

    def test_other_http_status_is_data(self):
        transport = UrllibNocaTransport(
            self.base_url, token=noca_fake_service.TOKEN, timeout_s=5)
        response = transport.request("GET", "/v1/computer/boom")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"error": "boom"})

    def test_get_params_are_encoded(self):
        transport = UrllibNocaTransport(self.base_url, timeout_s=5)
        response = transport.request("GET", "/echo", params={"a": "1", "b": "two"})
        self.assertEqual(response.json()["query"], "a=1&b=two")

    def test_post_json_round_trip(self):
        transport = UrllibNocaTransport(
            self.base_url, token=noca_fake_service.TOKEN, timeout_s=5)
        response = transport.request(
            "POST", "/v1/terminal/exec", json_body={"command": "echo hi"})
        self.assertEqual(response.status_code, 200)
        envelope = response.json()
        self.assertEqual(envelope["route"], "terminal.exec")
        self.assertEqual(envelope["body"]["stdout"], "ran: echo hi")
        recorded = json.loads(self.service.requests[-1]["body"])
        self.assertEqual(recorded, {"command": "echo hi"})

    def test_token_never_appears_in_recorded_response_or_repr(self):
        transport = UrllibNocaTransport(
            self.base_url, token=noca_fake_service.TOKEN, timeout_s=5)
        response = transport.request("GET", "/v1/tools")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(noca_fake_service.TOKEN, repr(response))
        self.assertNotIn(noca_fake_service.TOKEN, response.text)


if __name__ == "__main__":
    unittest.main()
