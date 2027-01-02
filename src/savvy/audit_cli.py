"""`savvy audit` CLI: signed audit bundle export, SIEM export and opt-in metrics."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .audit_export import (
    AuditExportError, build_bundle, load_records, metrics_snapshot, prometheus_text,
    siem_cef, siem_jsonl, signer_from_seed, verify_bundle, verify_records, write_bundle,
)

from .export_envelope import redact_value, wrap_export

from .telemetry import (
    DEFAULT_TIMEOUT_S, TelemetryError, export_otlp, otlp_json,
)

DEFAULT_KEY_ENV = "SAVVY_AUDIT_SIGNING_KEY"
DEFAULT_PUBKEY_ENV = "SAVVY_AUDIT_PUBLIC_KEY"


def _seed(env_name: str) -> bytes | None:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return None
    try:
        seed = bytes.fromhex(raw)
    except ValueError as exc:
        raise AuditExportError(f"{env_name} is not hex", "audit_key_invalid") from exc
    if len(seed) != 32:
        raise AuditExportError(f"{env_name} must be a 32-byte hex seed", "audit_key_invalid")
    return seed


def _write(path: str, text: str) -> None:
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError as exc:
        raise AuditExportError(f"cannot write {path}: {exc}", "audit_write_failed") from exc


def _redacted(records: list[dict], args) -> list[dict]:
    """Redact receipt payloads before a SIEM format renders them (escaping happens after)."""
    return [{**rec, "payload": redact_value(rec["payload"])} for rec in records]


def _cmd_export(args) -> int:
    records = load_records(args.receipts)
    ok, message = verify_records(records)
    if not ok:
        raise AuditExportError(f"receipt chain does not verify: {message}",
                               "audit_chain_invalid")
    fmt = args.format
    if args.envelope and args.out:
        raise AuditExportError("--envelope writes the envelope to stdout; omit --out",
                               "audit_format_invalid")
    if fmt == "bundle":
        seed = _seed(args.key_env)
        signer = signer_from_seed(seed) if seed is not None else None
        bundle = build_bundle(args.receipts, generated_at=args.generated_at, signer=signer)
        if args.out:
            try:
                write_bundle(bundle, args.out)
            except OSError as exc:
                raise AuditExportError(f"cannot write {args.out}: {exc}",
                                       "audit_write_failed") from exc
            payload = {"ok": True, "written": str(args.out), "count": bundle["count"],
                       "signed": "signature" in bundle, "head": bundle["head"]}
        else:
            payload = bundle
    elif fmt == "jsonl":
        payload = siem_jsonl(_redacted(records, args) if args.envelope else records,
                             timestamp=args.generated_at)
        if args.out:
            _write(args.out, payload)
            payload = {"ok": True, "written": str(args.out), "count": len(records)}
    elif fmt == "cef":
        payload = siem_cef(_redacted(records, args) if args.envelope else records)
        if args.out:
            _write(args.out, payload)
            payload = {"ok": True, "written": str(args.out), "count": len(records)}
    else:
        raise AuditExportError(f"unknown export format {fmt!r}", "audit_format_invalid")
    if args.envelope:
        envelope_format = {"bundle": "audit-bundle", "jsonl": "siem-jsonl", "cef": "siem-cef"}[fmt]
        try:
            payload = wrap_export(payload, format=envelope_format,
                                  exported_at=args.generated_at,
                                  redacted=fmt != "bundle")
        except ValueError as exc:
            raise AuditExportError(str(exc), "audit_envelope_invalid") from exc
    if isinstance(payload, str):
        sys.stdout.write(payload)
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _cmd_verify(args) -> int:
    try:
        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuditExportError(f"cannot read bundle: {exc}", "audit_bundle_invalid") from exc
    public_key = args.public_key or os.environ.get(args.pubkey_env, "").strip() or None
    ok, message = verify_bundle(bundle, public_key)
    print(json.dumps({"ok": ok, "message": message}, sort_keys=True))
    return 0 if ok else 1


def _cmd_metrics(args) -> int:
    if args.otlp_endpoint is not None and args.format != "otlp":
        raise TelemetryError("--otlp-endpoint requires --format otlp",
                             "telemetry_config_invalid")
    snapshot = metrics_snapshot(load_records(args.receipts))
    if args.format == "prometheus":
        print(prometheus_text(snapshot), end="")
    elif args.format == "json":
        print(json.dumps(snapshot, indent=2, sort_keys=True))
    elif args.otlp_endpoint is not None:
        result = export_otlp(
            snapshot, args.otlp_endpoint, timeout_s=args.otlp_timeout,
            service_name=args.service_name)
        result["chain_ok"] = snapshot["chain_ok"]
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(otlp_json(snapshot, service_name=args.service_name), end="")
    return 0 if snapshot["chain_ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="savvy audit",
                                     description="Export receipt logs as signed audit bundles, "
                                                 "SIEM events or opt-in metrics.")
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export", help="export a receipt log")
    exp.add_argument("--receipts", required=True)
    exp.add_argument("--out")
    exp.add_argument("--format", default="bundle",
                     choices=("bundle", "jsonl", "cef"))
    exp.add_argument("--key-env", default=DEFAULT_KEY_ENV,
                     help="environment variable holding the 32-byte hex signing seed")
    exp.add_argument("--generated-at", default=None,
                     help="fixed ISO-8601 timestamp (for reproducible output)")
    exp.add_argument("--envelope", action="store_true",
                     help="wrap the export in a dirgha.export-envelope/v1 envelope on stdout")
    exp.set_defaults(func=_cmd_export)
    ver = sub.add_parser("verify", help="verify an audit bundle offline")
    ver.add_argument("bundle")
    ver.add_argument("--public-key", default=None)
    ver.add_argument("--pubkey-env", default=DEFAULT_PUBKEY_ENV)
    ver.set_defaults(func=_cmd_verify)
    met = sub.add_parser("metrics", help="render or export opt-in receipt metrics")
    met.add_argument("--receipts", required=True)
    met.add_argument("--format", default="prometheus", choices=("prometheus", "json", "otlp"))
    met.add_argument("--otlp-endpoint",
                     help="explicit collector base URL or full /v1/metrics URL; enables network I/O")
    met.add_argument("--otlp-timeout", type=float, default=DEFAULT_TIMEOUT_S,
                     help="collector timeout in seconds (0.1..60, default: 10)")
    met.add_argument("--service-name", default="dirgha-savvy",
                     help="bounded OTLP resource service.name (default: dirgha-savvy)")
    met.set_defaults(func=_cmd_metrics)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (AuditExportError, TelemetryError) as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)},
                         sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
