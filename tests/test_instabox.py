"""InstaBox client tests: transport and client. No network."""
import http.client
import io
import json
import socket
import sys
import unittest
import urllib.error
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.instabox import (  # noqa: E402
    MAX_BODY_BYTES,
    MAX_TIMEOUT_S,
    InstaboxAuthError,
    InstaboxClient,
    InstaboxNotFound,
    InstaboxProtocolError,
    InstaboxResponse,
    InstaboxTimeout,
    InstaboxUnreachable,
    InstaboxValidationError,
    UrllibInstaboxTransport,
    _RefuseRedirects,
)



def json_response(status, body):
    return InstaboxResponse(status, {"Content-Type": "application/json"}, json.dumps(body).encode("utf-8"))


class FakeTransport:
    """Records requests; returns a canned response, a route table or raises."""

    def __init__(self, response=None, error=None, routes=None):
        self.calls = []
        self.response = response or json_response(
            200, {"machines": [{"id": "m_abc123", "name": "heavy", "state": "running"}]})
        self.error = error
        self.routes = dict(routes or {})
        self.closed = False

    def request(self, method, path, *, json_body=None, headers=None, timeout_s=None):
        self.calls.append({"method": method, "path": path, "json_body": json_body,
                           "headers": dict(headers or {}), "timeout_s": timeout_s})
        if self.error is not None:
            raise self.error
        key = (method, path)
        if key in self.routes:
            value = self.routes[key]
            if isinstance(value, list):
                value = value.pop(0) if len(value) > 1 else value[0]
            if isinstance(value, Exception):
                raise value
            return value
        return self.response

    def close(self):
        self.closed = True


class TransportTests(unittest.TestCase):
    def test_base_url_must_be_https_or_loopback(self):
        with self.assertRaises(ValueError):
            UrllibInstaboxTransport("http://api.instabox.sh")
        UrllibInstaboxTransport("http://127.0.0.1:9999")
        UrllibInstaboxTransport("https://api.instabox.sh")

    def test_only_https_or_http_on_loopback_is_accepted(self):
        for bad in ("ftp://127.0.0.1:9999", "file:///tmp/x", "http://api.instabox.sh"):
            with self.assertRaises(ValueError):
                UrllibInstaboxTransport(bad)
        UrllibInstaboxTransport("http://localhost:9999")
        UrllibInstaboxTransport("http://127.0.0.1:9999")

    def test_repr_masks_the_api_key(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_supersecret")
        self.assertNotIn("ibk_supersecret", repr(transport))
        self.assertIn("auth=set", repr(transport))

    def test_missing_key_fails_closed_before_any_request(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh")
        with self.assertRaises(InstaboxAuthError):
            transport.request("GET", "/v1/machines")

    def test_path_validation_rejects_traversal_and_queries(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_x")
        for bad in ("v1/machines", "/v1/../admin", "/v1/machines?x=1", "/v1/machines#f"):
            with self.assertRaises(InstaboxValidationError):
                transport.request("GET", bad)

    def test_response_sanitizes_headers_and_rejects_bad_json(self):
        response = InstaboxResponse(200, {"X-API-Key": "ibk_secret", "Content-Type": "application/json"}, b"{}")
        self.assertNotIn("X-API-Key", response.headers)
        self.assertEqual(response.json(), {})
        with self.assertRaises(InstaboxProtocolError):
            InstaboxResponse(200, {}, b"not json").json()

    def test_redirects_are_refused_so_the_key_never_leaves_the_origin(self):
        self.assertIsNone(_RefuseRedirects().redirect_request(None, None, 302, "Found", {}, "https://evil.invalid/"))

        class RedirectingOpener:
            def open(self, request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, io.BytesIO(b""))

        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_probe")
        transport._opener = RedirectingOpener()
        with self.assertRaises(InstaboxProtocolError) as caught:
            transport.request("GET", "/v1/machines")
        self.assertEqual(caught.exception.code, "bad_response")
        self.assertEqual(caught.exception.status, 302)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.keys = iter(["key-1", "key-2", "key-3", "key-4", "key-5", "key-6", "key-7"])
        self.client = InstaboxClient(self.transport, idempotency_key=lambda: next(self.keys))

    def test_reads_use_get_on_the_documented_paths(self):
        self.client.list_machines()
        self.client.get_machine("m_abc123")
        self.client.usage()
        self.client.get_operation("op_abc123")
        self.assertEqual([c["method"] for c in self.transport.calls], ["GET", "GET", "GET", "GET"])
        self.assertEqual([c["path"] for c in self.transport.calls],
                         ["/v1/machines", "/v1/machines/m_abc123", "/v1/usage", "/v1/operations/op_abc123"])

    def test_create_sends_idempotency_key_and_body(self):
        self.client.create_machine(name="heavy", vcpus=8, mem_mib=16384, template_id="agent-browser")
        call = self.transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/v1/machines")
        self.assertEqual(call["headers"]["Idempotency-Key"], "key-1")
        self.assertEqual(call["json_body"],
                         {"name": "heavy", "vcpus": 8, "memMiB": 16384, "templateId": "agent-browser"})

    def test_exec_takes_exactly_one_of_cmd_or_argv(self):
        self.client.exec_command("m_abc123", cmd="python3 train.py", cwd="/data/home", timeout_seconds=600)
        call = self.transport.calls[0]
        self.assertEqual(call["path"], "/v1/machines/m_abc123/exec")
        self.assertEqual(call["json_body"],
                         {"cmd": "python3 train.py", "cwd": "/data/home", "timeoutSeconds": 600})
        self.assertEqual(call["timeout_s"], 630)
        self.client.exec_command("m_abc123", argv=["echo", "hi"])
        self.assertEqual(self.transport.calls[1]["json_body"], {"argv": ["echo", "hi"]})
        self.assertEqual(self.transport.calls[1]["timeout_s"], 90)
        with self.assertRaises(InstaboxValidationError):
            self.client.exec_command("m_abc123")
        with self.assertRaises(InstaboxValidationError):
            self.client.exec_command("m_abc123", cmd="x", argv=["y"])
        with self.assertRaises(InstaboxValidationError):
            self.client.exec_command("m_abc123", cmd="x", timeout_seconds=601)

    def test_lifecycle_posts_with_idempotency_key(self):
        for action in ("suspend", "resume", "stop", "start"):
            getattr(self.client, action)("m_abc123")
        self.assertEqual([c["path"] for c in self.transport.calls],
                         [f"/v1/machines/m_abc123/{a}" for a in ("suspend", "resume", "stop", "start")])
        self.assertTrue(all(c["method"] == "POST" for c in self.transport.calls))
        self.assertEqual([c["headers"]["Idempotency-Key"] for c in self.transport.calls],
                         ["key-1", "key-2", "key-3", "key-4"])

    def test_delete_echoes_the_machine_id_in_confirm_delete(self):
        self.client.delete_machine("m_abc123")
        call = self.transport.calls[0]
        self.assertEqual(call["method"], "DELETE")
        self.assertEqual(call["path"], "/v1/machines/m_abc123")
        self.assertEqual(call["headers"]["X-Confirm-Delete"], "m_abc123")
        self.assertEqual(call["headers"]["Idempotency-Key"], "key-1")

    def test_invalid_machine_id_is_refused_before_the_transport(self):
        for bad in ("", "abc", "m_../x", "m_abc/def"):
            with self.assertRaises(InstaboxValidationError):
                self.client.get_machine(bad)
        for bad in ("", "../x", "op/1", "op 1"):
            with self.assertRaises(InstaboxValidationError):
                self.client.get_operation(bad)
        self.assertEqual(self.transport.calls, [])

    def test_find_machine_matches_exact_name(self):
        found = self.client.find_machine("heavy")
        self.assertEqual(found["id"], "m_abc123")
        self.assertIsNone(self.client.find_machine("other"))

    def test_create_rejects_non_integer_and_bool_sizes(self):
        for kwargs in ({"vcpus": True}, {"vcpus": 1.9}, {"vcpus": "8"}, {"vcpus": 0},
                       {"mem_mib": False}, {"mem_mib": 1.5}, {"mem_mib": -1},
                       {"name": ""}, {"template_id": "  "}, {"metadata": ["x"]}):
            with self.assertRaises(InstaboxValidationError):
                self.client.create_machine(**kwargs)
        self.assertEqual(self.transport.calls, [])

    def test_exec_timeout_rejects_bool_and_fractional_values(self):
        for bad in (True, 1.5, "600", 0, 601):
            with self.assertRaises(InstaboxValidationError):
                self.client.exec_command("m_abc123", cmd="echo hi", timeout_seconds=bad)
        self.assertEqual(self.transport.calls, [])

    def test_get_machine_passes_the_request_timeout(self):
        self.client.get_machine("m_abc123", timeout_s=12.5)
        self.assertEqual(self.transport.calls[0]["timeout_s"], 12.5)


class _FakeResponse:
    def __init__(self, status, headers, body, error=None):
        self.status = status
        self.headers = headers
        self._body = body
        self._error = error

    def read(self, n=-1):
        if self._error is not None:
            raise self._error
        return self._body if n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _RaisingBody:
    def __init__(self, error):
        self.error = error

    def read(self, n=-1):
        raise self.error

    def close(self):
        return None


class _Opener:
    def __init__(self, outcome):
        self.outcome = outcome

    def open(self, request, timeout=None):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class TransportErrorTests(unittest.TestCase):
    def _transport(self, outcome):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_test")
        transport._opener = _Opener(outcome)
        return transport

    def test_http_errors_map_to_typed_errors(self):
        for code, error in ((401, InstaboxAuthError), (403, InstaboxAuthError), (404, InstaboxNotFound)):
            exc = urllib.error.HTTPError("https://api.instabox.sh/v1/machines", code, "err", {}, io.BytesIO(b"{}"))
            with self.assertRaises(error):
                self._transport(exc).request("GET", "/v1/machines")
        exc = urllib.error.HTTPError("https://api.instabox.sh/v1/machines", 500, "err", {}, io.BytesIO(b'{"error":"x"}'))
        response = self._transport(exc).request("GET", "/v1/machines")
        self.assertEqual(response.status_code, 500)

    def test_network_failures_map_to_typed_errors(self):
        with self.assertRaises(InstaboxTimeout):
            self._transport(socket.timeout("slow")).request("GET", "/v1/machines")
        with self.assertRaises(InstaboxUnreachable):
            self._transport(urllib.error.URLError("refused")).request("GET", "/v1/machines")
        with self.assertRaises(InstaboxUnreachable):
            self._transport(ConnectionResetError("reset")).request("GET", "/v1/machines")
        with self.assertRaises(InstaboxProtocolError):
            self._transport(http.client.IncompleteRead(b"")).request("GET", "/v1/machines")

    def test_protocol_exceptions_map_to_protocol_errors(self):
        with self.assertRaises(InstaboxProtocolError):
            self._transport(http.client.BadStatusLine("garbage")).request("GET", "/v1/machines")
        with self.assertRaises(InstaboxProtocolError):
            self._transport(http.client.ResponseNotReady()).request("GET", "/v1/machines")
        with self.assertRaises(InstaboxUnreachable):
            self._transport(http.client.RemoteDisconnected("closed")).request("GET", "/v1/machines")

    def test_read_failures_map_to_typed_errors(self):
        for error, expected in ((socket.timeout("slow"), InstaboxTimeout),
                                (TimeoutError("slow"), InstaboxTimeout),
                                (http.client.IncompleteRead(b""), InstaboxProtocolError),
                                (ConnectionResetError("reset"), InstaboxUnreachable),
                                (OSError("io"), InstaboxUnreachable)):
            with self.assertRaises(expected):
                self._transport(_FakeResponse(200, {}, b"", error=error)).request("GET", "/v1/machines")
            exc = urllib.error.HTTPError("https://api.instabox.sh/v1/machines", 500, "err", {},
                                         _RaisingBody(error))
            with self.assertRaises(expected) as caught:
                self._transport(exc).request("GET", "/v1/machines")
            self.assertEqual(caught.exception.status, 500)

    def test_body_size_cap_applies_to_success_and_error_bodies(self):
        big = b"x" * (MAX_BODY_BYTES + 1)
        with self.assertRaises(InstaboxProtocolError):
            self._transport(_FakeResponse(200, {}, big)).request("GET", "/v1/machines")
        exc = urllib.error.HTTPError("https://api.instabox.sh/v1/machines", 500, "err", {}, io.BytesIO(big))
        with self.assertRaises(InstaboxProtocolError):
            self._transport(exc).request("GET", "/v1/machines")

    def test_timeout_bounds(self):
        for bad in (0, -1, MAX_TIMEOUT_S + 1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_x", timeout_s=bad)


if __name__ == "__main__":
    unittest.main()
