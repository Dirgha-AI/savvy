"""OTLP rendering and explicit, privacy-safe network export tests."""
from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.audit_cli import main as audit_cli  # noqa: E402
from savvy.cli import main as root_cli  # noqa: E402
from savvy.audit_export import load_records  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402
from savvy.telemetry import (  # noqa: E402
    MAX_RESPONSE_BYTES, TelemetryError, export_otlp, otlp_endpoint, otlp_json, otlp_metrics,
)

FIXED_NS = 1_767_000_000_123_456_789
SNAPSHOT = {"receipts_total": 3, "by_kind": {"decision": 3}, "chain_ok": 1}


def metric_named(payload: dict, name: str) -> dict:
    metrics = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    return next(metric for metric in metrics if metric["name"] == name)


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b'{"partialSuccess":{}}') -> None:
        self.status = status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None

    def read(self, limit: int) -> bytes:
        return self.body if limit < 0 else self.body[:limit]


class PayloadTests(unittest.TestCase):
    def test_otlp_shape_uses_int64_strings_and_only_kind_labels(self) -> None:
        payload = otlp_metrics(SNAPSHOT, time_unix_nano=FIXED_NS)
        resource = payload["resourceMetrics"][0]["resource"]["attributes"]
        resource_map = {row["key"]: row["value"]["stringValue"] for row in resource}
        self.assertEqual(resource_map["service.name"], "dirgha-savvy")
        self.assertTrue(resource_map["service.version"])

        total = metric_named(payload, "savvy_receipts_total")["sum"]
        self.assertTrue(total["isMonotonic"])
        self.assertEqual(total["aggregationTemporality"], 2)
        self.assertEqual(total["dataPoints"], [
            {"timeUnixNano": str(FIXED_NS), "asInt": "3"},
        ])
        by_kind = metric_named(payload, "savvy_receipts_by_kind")["sum"]["dataPoints"]
        self.assertEqual(by_kind[0]["attributes"], [
            {"key": "kind", "value": {"stringValue": "decision"}},
        ])
        self.assertEqual(by_kind[0]["timeUnixNano"], str(FIXED_NS))
        gauge = metric_named(payload, "savvy_receipts_chain_ok")["gauge"]["dataPoints"]
        self.assertEqual(gauge[0]["asInt"], "1")

        encoded = json.dumps(payload)
        for forbidden in ("hash", "payload", "job_id", "task_id", "secret", "screenshot"):
            self.assertNotIn(forbidden, encoded)

    def test_otlp_json_is_deterministic_with_fixed_clock(self) -> None:
        first = otlp_json(SNAPSHOT, service_name="computer-use", time_unix_nano=FIXED_NS)
        second = otlp_json(SNAPSHOT, service_name="computer-use", time_unix_nano=FIXED_NS)
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("\n"))
        self.assertEqual(json.loads(first), otlp_metrics(
            SNAPSHOT, service_name="computer-use", time_unix_nano=FIXED_NS))

    def test_empty_snapshot_has_zero_counters_and_no_kind_points(self) -> None:
        payload = otlp_metrics(
            {"receipts_total": 0, "by_kind": {}, "chain_ok": 1}, time_unix_nano=0)
        self.assertEqual(metric_named(payload, "savvy_receipts_total")
                         ["sum"]["dataPoints"][0]["asInt"], "0")
        self.assertEqual(metric_named(payload, "savvy_receipts_by_kind")
                         ["sum"]["dataPoints"], [])

    def test_invalid_snapshots_and_service_labels_fail_typed(self) -> None:
        cases = (
            {"receipts_total": -1, "by_kind": {}, "chain_ok": 1},
            {"receipts_total": True, "by_kind": {}, "chain_ok": 1},
            {"receipts_total": 1, "by_kind": {}, "chain_ok": 1},
            {"receipts_total": 1, "by_kind": {"decision": True}, "chain_ok": 1},
            {"receipts_total": 1, "by_kind": {"Decision": 1}, "chain_ok": 1},
            {"receipts_total": 1, "by_kind": {1: 1, "kind": "bad"}, "chain_ok": 1},
            {"receipts_total": 1, "by_kind": {"decision": 1}, "chain_ok": 2},
            {"receipts_total": 1, "by_kind": "bad", "chain_ok": 1},
        )
        for snapshot in cases:
            with self.subTest(snapshot=snapshot), self.assertRaises(TelemetryError) as ctx:
                otlp_metrics(snapshot, time_unix_nano=FIXED_NS)
            self.assertEqual(ctx.exception.code, "telemetry_snapshot_invalid")
        with self.assertRaises(TelemetryError):
            otlp_metrics(SNAPSHOT, service_name="bad service\n")
        with self.assertRaises(TelemetryError):
            otlp_metrics(SNAPSHOT, time_unix_nano=-1)

    def test_kind_cardinality_is_bounded_without_dropping_counts(self) -> None:
        snapshot = {
            "receipts_total": 1025,
            "by_kind": {f"kind_{i}": 1 for i in range(1025)},
            "chain_ok": 1,
        }
        with self.assertRaises(TelemetryError) as ctx:
            otlp_metrics(snapshot, time_unix_nano=FIXED_NS)
        self.assertEqual(ctx.exception.code, "telemetry_series_limit")


class EndpointAndTransportTests(unittest.TestCase):
    def test_explicit_base_and_full_endpoints_normalize(self) -> None:
        self.assertEqual(otlp_endpoint("http://127.0.0.1:4318"),
                         "http://127.0.0.1:4318/v1/metrics")
        self.assertEqual(otlp_endpoint("https://collector.example/v1/metrics/"),
                         "https://collector.example/v1/metrics")
        self.assertEqual(otlp_endpoint("http://[::1]:4318"),
                         "http://[::1]:4318/v1/metrics")

    def test_invalid_or_credential_bearing_endpoints_are_rejected(self) -> None:
        endpoints = (
            "", "file:///tmp/metrics", "ftp://collector/v1/metrics",
            "https://user:pass@collector/v1/metrics", "http://collector/other",
            "http://collector/v1/metrics?tenant=x", "http://collector/v1/metrics#x",
            "http://collector:bad/v1/metrics", "http://exam ple/v1/metrics",
            "http://collector:80/\n/v1/metrics", "http://éxample/v1/metrics",
            "https://collector/" + "v" * 2049,
        )
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint), self.assertRaises(TelemetryError) as ctx:
                otlp_endpoint(endpoint)
            self.assertEqual(ctx.exception.code, "telemetry_endpoint_invalid")

    def test_post_contains_only_otlp_and_disables_implicit_retry(self) -> None:
        calls = []

        def transport(request, timeout_s):
            calls.append((request, timeout_s))
            return FakeResponse()

        first = export_otlp(SNAPSHOT, "http://127.0.0.1:4318", timeout_s=2.5,
                            time_unix_nano=FIXED_NS, transport=transport)
        second = export_otlp(SNAPSHOT, "http://127.0.0.1:4318/v1/metrics", timeout_s=2.5,
                             time_unix_nano=FIXED_NS, transport=transport)
        self.assertEqual(len(calls), 2)  # One explicit call means one POST, never a retry.
        self.assertEqual(first["data_points"], 3)
        self.assertEqual(first["time_unix_nano"], str(FIXED_NS))
        self.assertEqual(first, second)
        request, timeout_s = calls[0]
        self.assertEqual(timeout_s, 2.5)
        self.assertEqual(request.full_url, "http://127.0.0.1:4318/v1/metrics")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertIsNone(request.get_header("Authorization"))
        sent = json.loads(request.data)
        self.assertNotIn("payload", request.data.decode("ascii"))
        self.assertEqual(metric_named(sent, "savvy_receipts_by_kind")
                         ["sum"]["dataPoints"][0]["asInt"], "3")

    def test_transport_failures_and_redirects_are_typed(self) -> None:
        def unavailable(_request, _timeout):
            raise urllib.error.URLError("offline")

        with self.assertRaises(TelemetryError) as ctx:
            export_otlp(SNAPSHOT, "http://127.0.0.1:4318", transport=unavailable)
        self.assertEqual(ctx.exception.code, "telemetry_transport_failed")

        def redirect(_request, _timeout):
            raise urllib.error.HTTPError("http://example", 307, "redirect", {}, io.BytesIO())

        with self.assertRaises(TelemetryError) as ctx:
            export_otlp(SNAPSHOT, "http://127.0.0.1:4318", transport=redirect)
        self.assertEqual(ctx.exception.code, "telemetry_http_error")
        with self.assertRaises(TelemetryError) as ctx:
            export_otlp(SNAPSHOT, "http://127.0.0.1:4318",
                        transport=lambda *_args: FakeResponse(status=307))
        self.assertEqual(ctx.exception.code, "telemetry_http_error")

    def test_partial_malformed_and_oversized_acknowledgements_fail(self) -> None:
        responses = (
            (b'{"partialSuccess":{"rejectedDataPoints":"1"}}', "telemetry_partial"),
            (b'{"partialSuccess":{"errorMessage":"bad point"}}', "telemetry_partial"),
            (b'not-json', "telemetry_response_invalid"),
            (b"", "telemetry_response_invalid"),
            (b'{"partialSuccess": {"rejectedDataPoints":true}}', "telemetry_response_invalid"),
            (b'{"partialSuccess": {"rejectedDataPoints":"9e999"}}', "telemetry_response_invalid"),
            (b"{" * 10000, "telemetry_response_invalid"),
            (b"x" * (MAX_RESPONSE_BYTES + 1), "telemetry_response_invalid"),
        )
        # Empty strings are valid and absent; other non-strings are not
        # protobuf JSON for ExportMetricsPartialSuccess.error_message.
        for value in (False, True, 0, 1, 0.0, [], ["detail"], {}, {"detail": 1}):
            body = json.dumps({"partialSuccess": {"errorMessage": value}}).encode()
            responses += ((body, "telemetry_response_invalid"),)
        for body, code in responses:
            with self.subTest(code=code, body=body[:50]), self.assertRaises(TelemetryError) as ctx:
                export_otlp(SNAPSHOT, "http://127.0.0.1:4318",
                            transport=lambda *_args, body=body: FakeResponse(body=body))
            self.assertEqual(ctx.exception.code, code)
        for body in (b"{}", b'{"partialSuccess":{"errorMessage":""}}',
                     b'{"partialSuccess":{"errorMessage":null}}'):
            result = export_otlp(SNAPSHOT, "http://127.0.0.1:4318",
                                 transport=lambda *_args, body=body: FakeResponse(body=body))
            self.assertTrue(result["ok"])

    def test_truncated_read_and_malformed_http_are_typed_transport_failures(self) -> None:
        for error in (http.client.IncompleteRead(b"{}"), http.client.BadStatusLine("")):
            with self.subTest(error=type(error).__name__), \
                    self.assertRaises(TelemetryError) as ctx:
                response = FakeResponse()
                with mock.patch.object(response, "read", side_effect=error):
                    export_otlp(SNAPSHOT, "http://127.0.0.1:4318",
                                transport=lambda *_args: response)
            self.assertEqual(ctx.exception.code, "telemetry_transport_failed")
            self.assertNotIn(str(error), str(ctx.exception))

    def test_timeout_and_bad_endpoint_do_not_call_transport(self) -> None:
        transport = mock.Mock(side_effect=AssertionError("network must not be called"))
        for timeout_s in (0, 60.1, True, float("nan")):
            with self.subTest(timeout_s=timeout_s), self.assertRaises(TelemetryError):
                export_otlp(SNAPSHOT, "http://127.0.0.1:4318",
                            timeout_s=timeout_s, transport=transport)
        with self.assertRaises(TelemetryError):
            export_otlp(SNAPSHOT, "file:///tmp/metrics", transport=transport)
        transport.assert_not_called()


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = audit_cli(argv)
        return code, out.getvalue(), err.getvalue()

    def make_receipts(self, tmp: str) -> Path:
        path = Path(tmp) / "receipts.jsonl"
        log = ReceiptLog(path)
        log.append("decision", {"step": 0, "allowed": True,
                                "note": "local-payload-never-exported"})
        return path

    def test_otlp_stdout_and_exporter_share_the_snapshot_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            with mock.patch("savvy.telemetry.time.time_ns", return_value=FIXED_NS):
                code, text, err = self.run_cli([
                    "metrics", "--receipts", str(receipts), "--format", "otlp",
                ])
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(text)
        point = metric_named(payload, "savvy_receipts_total")["sum"]["dataPoints"][0]
        self.assertEqual(point, {"timeUnixNano": str(FIXED_NS), "asInt": "1"})

    def test_cli_export_is_explicit_and_reports_chain_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            result = {"ok": True, "endpoint": "http://collector/v1/metrics", "data_points": 3}
            with mock.patch("savvy.audit_cli.export_otlp", return_value=result) as exporter:
                code, text, err = self.run_cli([
                    "metrics", "--receipts", str(receipts), "--format", "otlp",
                    "--otlp-endpoint", "http://collector", "--otlp-timeout", "3",
                ])
            expected = load_records(receipts)
        self.assertEqual((code, err), (0, ""))
        args, kwargs = exporter.call_args
        self.assertEqual(args[0], {"receipts_total": 1, "by_kind": {"decision": 1},
                                   "chain_ok": 1})
        self.assertEqual(args[0]["receipts_total"], len(expected))
        self.assertNotIn("local-payload-never-exported", text)
        self.assertEqual(json.loads(text)["chain_ok"], 1)

    def test_invalid_exporter_config_never_reaches_transport(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            cases = ((["--service-name", "bad service"], "telemetry_snapshot_invalid"),
                     (["--otlp-endpoint", ""], "telemetry_endpoint_invalid"))
            for extra_args, error_code in cases:
                with mock.patch("savvy.telemetry._open_no_redirect") as transport:
                    code, text, err = self.run_cli([
                        "metrics", "--receipts", str(receipts), "--format", "otlp",
                    ] + extra_args)
                self.assertEqual((code, text), (2, ""))
                self.assertIn(error_code, err)
                transport.assert_not_called()

    def test_default_prometheus_never_calls_network_exporter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            with mock.patch("savvy.audit_cli.export_otlp") as exporter:
                code, text, _ = self.run_cli(["metrics", "--receipts", str(receipts)])
        self.assertEqual(code, 0)
        self.assertIn("savvy_receipts_total 1", text)
        exporter.assert_not_called()

    def test_endpoint_requires_otlp_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            code, text, err = self.run_cli([
                "metrics", "--receipts", str(receipts), "--otlp-endpoint", "http://collector",
            ])
        self.assertEqual(code, 2)
        self.assertEqual(text, "")
        self.assertIn("telemetry_config_invalid", err)

    def test_typed_cli_failures_return_nonzero_without_tracebacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            for error in (
                TelemetryError("offline", "telemetry_transport_failed"),
                TelemetryError("partial", "telemetry_partial"),
            ):
                with self.subTest(code=error.code), \
                        mock.patch("savvy.audit_cli.export_otlp", side_effect=error):
                    code, text, err = self.run_cli([
                        "metrics", "--receipts", str(receipts), "--format", "otlp",
                        "--otlp-endpoint", "http://collector",
                    ])
                self.assertEqual(code, 2)
                self.assertEqual(text, "")
                self.assertNotIn("Traceback", err)
                self.assertIn(error.code, err)

    def test_broken_chain_retains_health_gauge_and_returns_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipts = self.make_receipts(tmp)
            row = json.loads(receipts.read_text(encoding="utf-8"))
            row["payload"]["note"] = "tampered"
            receipts.write_text(json.dumps(row) + "\n", encoding="utf-8")
            with mock.patch("savvy.telemetry.time.time_ns", return_value=FIXED_NS):
                code, text, err = self.run_cli([
                    "metrics", "--receipts", str(receipts), "--format", "otlp",
                ])
        self.assertEqual((code, err), (1, ""))
        gauge = metric_named(json.loads(text), "savvy_receipts_chain_ok")
        self.assertEqual(gauge["gauge"]["dataPoints"][0]["asInt"], "0")
        self.assertNotIn("tampered", text)

    def test_real_loopback_collector_receives_one_redacted_post(self) -> None:
        requests = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                requests.append((self.path, self.rfile.read(length)))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"partialSuccess":{}}')

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                receipts = self.make_receipts(tmp)
                with mock.patch.dict("os.environ", {
                    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://must-not-be-used.invalid",
                    "http_proxy": "http://must-not-be-used.invalid:1",
                }), mock.patch("savvy.telemetry.time.time_ns", return_value=FIXED_NS):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = root_cli([
                            "audit", "metrics", "--receipts", str(receipts),
                            "--format", "otlp", "--otlp-endpoint",
                            f"http://127.0.0.1:{server.server_port}",
                        ])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertEqual(json.loads(out.getvalue())["chain_ok"], 1)
        self.assertEqual(len(requests), 1)
        path, body = requests[0]
        self.assertEqual(path, "/v1/metrics")
        self.assertEqual(json.loads(body), otlp_metrics(
            {"receipts_total": 1, "by_kind": {"decision": 1}, "chain_ok": 1},
            time_unix_nano=FIXED_NS))
        self.assertNotIn(b"local-payload-never-exported", body)

    def test_real_loopback_truncated_response_is_typed_without_traceback(self) -> None:
        class TruncatedCollector(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"a\r\n{}\r\n")
                self.close_connection = True

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), TruncatedCollector)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                receipts = self.make_receipts(tmp)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = root_cli([
                        "audit", "metrics", "--receipts", str(receipts), "--format", "otlp",
                        "--otlp-endpoint", f"http://127.0.0.1:{server.server_port}",
                    ])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertIn("telemetry_transport_failed", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
