"""Opt-in OTLP metrics export from the privacy-safe aggregate receipt snapshot.

Importing performs no I/O; explicit egress transmits no raw receipt data.
"""
from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import __version__

OTLP_METRICS_PATH = "/v1/metrics"
MAX_KIND_SERIES = 1024
MAX_RESPONSE_BYTES = 64 * 1024
DEFAULT_TIMEOUT_S = 10.0
_CUMULATIVE = 2  # AggregationTemporality.AGGREGATION_TEMPORALITY_CUMULATIVE
_INT64_MAX = (1 << 63) - 1
_SERVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_KIND_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")

__all__ = [
    "TelemetryError", "OTLP_METRICS_PATH", "DEFAULT_TIMEOUT_S",
    "otlp_metrics", "otlp_json", "otlp_endpoint", "export_otlp",
]


class TelemetryError(ValueError):
    """A telemetry snapshot, endpoint or collector response is invalid."""

    def __init__(self, message: str, code: str = "telemetry_error") -> None:
        super().__init__(message)
        self.code = code


def _count(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= _INT64_MAX:
        raise TelemetryError(f"{field} must be a non-negative signed 64-bit integer",
                             "telemetry_snapshot_invalid")
    return value


def _timestamp(value: object | None) -> int:
    result = time.time_ns() if value is None else value
    if not isinstance(result, int) or isinstance(result, bool) or not 0 <= result < (1 << 64):
        raise TelemetryError("time_unix_nano must be an unsigned 64-bit integer",
                             "telemetry_snapshot_invalid")
    return result


def _point(number: int, timestamp: int, *, kind: str | None = None) -> dict[str, Any]:
    point: dict[str, Any] = {"timeUnixNano": str(timestamp), "asInt": str(number)}
    if kind is not None:
        point["attributes"] = [{"key": "kind", "value": {"stringValue": kind}}]
    return point


def otlp_metrics(
    snapshot: dict[str, Any],
    *,
    service_name: str = "dirgha-savvy",
    time_unix_nano: int | None = None,
) -> dict[str, Any]:
    """Convert one receipt metrics snapshot to an OTLP/JSON request body."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("by_kind"), dict):
        raise TelemetryError("snapshot and by_kind must be objects", "telemetry_snapshot_invalid")
    if not isinstance(service_name, str) or not _SERVICE_RE.fullmatch(service_name):
        raise TelemetryError("service_name must be a bounded alphanumeric service label",
                             "telemetry_snapshot_invalid")
    total = _count(snapshot.get("receipts_total"), "receipts_total")
    chain_ok = _count(snapshot.get("chain_ok"), "chain_ok")
    if chain_ok not in (0, 1):
        raise TelemetryError("chain_ok must be 0 or 1", "telemetry_snapshot_invalid")
    by_kind = snapshot["by_kind"]
    if len(by_kind) > MAX_KIND_SERIES:
        raise TelemetryError(f"by_kind exceeds the {MAX_KIND_SERIES}-series limit",
                             "telemetry_series_limit")
    timestamp = _timestamp(time_unix_nano)
    kind_points = []
    kind_total = 0
    kind_rows = []
    for kind, value in by_kind.items():
        if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
            raise TelemetryError("receipt kind has an invalid label",
                                 "telemetry_snapshot_invalid")
        count = _count(value, f"by_kind[{kind!r}]")
        kind_total += count
        kind_rows.append((kind, count))
    if kind_total != total:
        raise TelemetryError("by_kind counts must sum to receipts_total",
                             "telemetry_snapshot_invalid")
    for kind, count in sorted(kind_rows):
        kind_points.append(_point(count, timestamp, kind=kind))
    metrics = [
        {
            "name": "savvy_receipts_total",
            "description": "Total receipts in the audit log.",
            "unit": "1",
            "sum": {
                "dataPoints": [_point(total, timestamp)],
                "aggregationTemporality": _CUMULATIVE,
                "isMonotonic": True,
            },
        },
        {
            "name": "savvy_receipts_by_kind",
            "description": "Receipts by kind.",
            "unit": "1",
            "sum": {
                "dataPoints": kind_points,
                "aggregationTemporality": _CUMULATIVE,
                "isMonotonic": True,
            },
        },
        {
            "name": "savvy_receipts_chain_ok",
            "description": "1 when the receipt chain verifies.",
            "unit": "1",
            "gauge": {"dataPoints": [_point(chain_ok, timestamp)]},
        },
    ]
    return {
        "resourceMetrics": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service_name}},
                {"key": "service.version", "value": {"stringValue": __version__}},
            ]},
            "scopeMetrics": [{
                "scope": {"name": "savvy.telemetry", "version": __version__},
                "metrics": metrics,
            }],
        }],
    }


def otlp_json(snapshot: dict[str, Any], **kwargs: Any) -> str:
    """Serialize an OTLP metrics request deterministically (apart from its clock)."""
    return json.dumps(otlp_metrics(snapshot, **kwargs), sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True) + "\n"


def otlp_endpoint(endpoint: str) -> str:
    """Validate a collector base URL or full metrics URL; never read the environment."""
    if not isinstance(endpoint, str) or not endpoint.isascii() or len(endpoint) > 2048 \
            or any(char.isspace() or ord(char) < 32 for char in endpoint):
        raise TelemetryError("OTLP endpoint must be a bounded ASCII HTTP(S) URL",
                             "telemetry_endpoint_invalid")
    try:
        parts = urllib.parse.urlsplit(endpoint)
        _port = parts.port  # Validate a malformed port before urllib is called.
    except (TypeError, ValueError) as exc:
        raise TelemetryError("OTLP endpoint is malformed", "telemetry_endpoint_invalid") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname \
            or parts.username is not None or parts.password is not None \
            or parts.query or parts.fragment:
        raise TelemetryError(
            "OTLP endpoint must be an HTTP(S) URL without credentials, query or fragment",
            "telemetry_endpoint_invalid")
    path = parts.path.rstrip("/")
    if not path:
        path = OTLP_METRICS_PATH
    if path != OTLP_METRICS_PATH:
        raise TelemetryError(f"OTLP endpoint path must be {OTLP_METRICS_PATH}",
                             "telemetry_endpoint_invalid")
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, OTLP_METRICS_PATH, "", ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def _open_no_redirect(request: urllib.request.Request, timeout_s: float):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect).open(request, timeout=timeout_s)


def _partial_success(body: bytes) -> None:
    if not body:
        raise TelemetryError("OTLP response must contain an OTLP/JSON object",
                             "telemetry_response_invalid")
    if len(body) > MAX_RESPONSE_BYTES:
        raise TelemetryError("OTLP collector response is too large", "telemetry_response_invalid")
    try:
        result = json.loads(body)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise TelemetryError("OTLP collector returned malformed JSON",
                             "telemetry_response_invalid") from exc
    if not isinstance(result, dict):
        raise TelemetryError("OTLP collector response must be an object",
                             "telemetry_response_invalid")
    partial = result.get("partialSuccess", {})
    if partial is None:
        partial = {}
    if not isinstance(partial, dict):
        raise TelemetryError("OTLP partialSuccess must be an object",
                             "telemetry_response_invalid")
    rejected = partial.get("rejectedDataPoints", 0)
    if isinstance(rejected, bool) or not isinstance(rejected, (int, str)):
        raise TelemetryError("OTLP rejectedDataPoints is malformed",
                             "telemetry_response_invalid")
    try:
        rejected_count = int(rejected)
    except (TypeError, ValueError) as exc:
        raise TelemetryError("OTLP rejectedDataPoints is malformed",
                             "telemetry_response_invalid") from exc
    error_message = partial.get("errorMessage")
    if error_message is not None and not isinstance(error_message, str):
        raise TelemetryError("OTLP errorMessage must be a string or null",
                             "telemetry_response_invalid")
    if rejected_count != 0 or error_message:
        raise TelemetryError("OTLP collector rejected data points", "telemetry_partial")


def export_otlp(
    snapshot: dict[str, Any],
    endpoint: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    service_name: str = "dirgha-savvy",
    time_unix_nano: int | None = None,
    transport: Callable[[urllib.request.Request, float], Any] | None = None,
) -> dict[str, Any]:
    """POST one OTLP/JSON snapshot and fail on redirects or partial acceptance.

    ``transport`` is an embedding/test seam with the same call shape as an
    opener's ``open`` method. The default uses the standard library with no
    proxy environment or redirect following and with default TLS validation.
    """
    url = otlp_endpoint(endpoint)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) \
            or not 0.1 <= timeout_s <= 60.0:
        raise TelemetryError("timeout_s must be between 0.1 and 60 seconds",
                             "telemetry_timeout_invalid")
    payload = otlp_metrics(snapshot, service_name=service_name,
                           time_unix_nano=time_unix_nano)
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": f"dirgha-savvy/{__version__}"})
    open_fn = transport or _open_no_redirect
    try:
        response_context = open_fn(request, float(timeout_s))
        with response_context as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            response_body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise TelemetryError(f"OTLP collector returned HTTP {exc.code}",
                             "telemetry_http_error") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise TelemetryError(f"OTLP export failed: {type(exc).__name__}",
                             "telemetry_transport_failed") from exc
    if status != 200:
        raise TelemetryError(f"OTLP collector returned HTTP {status}", "telemetry_http_error")
    _partial_success(response_body)
    point_count = 0
    for metric in payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
        data = metric.get("sum", metric.get("gauge"))
        point_count += len(data["dataPoints"])
    return {"ok": True, "endpoint": url, "data_points": point_count,
            "time_unix_nano": str(payload["resourceMetrics"][0]["scopeMetrics"][0]
                                  ["metrics"][0]["sum"]["dataPoints"][0]["timeUnixNano"])}
