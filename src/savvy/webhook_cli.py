"""`savvy webhook` CLI: sign deliveries, verify captured deliveries, serve loopback."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .onboarding import default_home
from .receipts import ReceiptLog
from .webhooks import (
    DEFAULT_TOLERANCE_S, WebhookError, WebhookReceiver, WebhookServer, ReplayStore,
    build_headers,
)

DEFAULT_SECRET_ENV = "SAVVY_WEBHOOK_SECRET"


def _secret(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise WebhookError(f"environment variable {name} is not set", code="webhook_secret_missing")
    return value


def _body(args) -> bytes:
    if args.body_file:
        try:
            return Path(args.body_file).read_bytes()
        except OSError as exc:
            raise WebhookError(f"cannot read body file: {exc}", code="webhook_body_invalid") from exc
    return (args.body or "").encode("utf-8")


def _headers(args) -> dict[str, str]:
    if args.headers_json:
        try:
            raw = json.loads(args.headers_json)
        except json.JSONDecodeError as exc:
            raise WebhookError("--headers-json is not valid JSON", code="webhook_headers_invalid") from exc
        if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                for k, v in raw.items()):
            raise WebhookError("--headers-json must be an object of strings", code="webhook_headers_invalid")
        return raw
    headers: dict[str, str] = {}
    for item in args.header or []:
        name, sep, value = item.partition(":")
        if not sep or not name.strip():
            raise WebhookError("--header must be 'Name: value'", code="webhook_headers_invalid")
        headers[name.strip()] = value.strip()
    return headers


def _store(raw: str | None) -> ReplayStore:
    return ReplayStore(Path(raw) if raw else default_home() / "webhooks-seen.json")


def _cmd_sign(args) -> int:
    timestamp = int(args.timestamp) if args.timestamp is not None else int(time.time())
    headers = build_headers(_secret(args.secret_env), event_id=args.event_id,
                            event_type=args.event_type, body=_body(args), timestamp_s=timestamp)
    print(json.dumps({"headers": headers}, indent=2, sort_keys=True))
    return 0


def _cmd_verify(args) -> int:
    receiver = WebhookReceiver(_secret(args.secret_env), store=_store(args.store),
                               tolerance_s=args.tolerance)
    try:
        delivery = receiver.handle(_headers(args), _body(args),
                                   now_ms=int(args.now_ms) if args.now_ms is not None else None)
    except WebhookError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **delivery.to_dict()}, sort_keys=True))
    return 0


def _cmd_serve(args) -> int:
    store = _store(args.store)
    receipts = ReceiptLog(args.receipts) if args.receipts else None
    receiver = WebhookReceiver(_secret(args.secret_env), store=store, receipts=receipts,
                               tolerance_s=args.tolerance)
    server = WebhookServer(receiver, host=args.host, port=args.port)
    print(json.dumps({"url": server.url, "store": str(store.path),
                      "receipts": str(receipts.path) if receipts else None},
                     sort_keys=True), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="savvy webhook",
                                     description="Sign, verify and serve signed webhooks.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("sign", "verify", "serve"):
        p = sub.add_parser(name)
        p.add_argument("--secret-env", default=DEFAULT_SECRET_ENV,
                       help="env var holding the signing secret")
        if name in ("sign", "verify"):
            p.add_argument("--body-file")
            p.add_argument("--body", default="{}")
        if name == "sign":
            p.add_argument("--event-id", required=True)
            p.add_argument("--event-type", default="trigger")
            p.add_argument("--timestamp", type=int, default=None)
            p.set_defaults(func=_cmd_sign)
        elif name == "verify":
            p.add_argument("--headers-json")
            p.add_argument("--header", action="append")
            p.add_argument("--store")
            p.add_argument("--tolerance", type=int, default=DEFAULT_TOLERANCE_S)
            p.add_argument("--now-ms", type=int, default=None)
            p.set_defaults(func=_cmd_verify)
        else:
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--port", type=int, default=8787)
            p.add_argument("--store")
            p.add_argument("--receipts")
            p.add_argument("--tolerance", type=int, default=DEFAULT_TOLERANCE_S)
            p.set_defaults(func=_cmd_serve)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except WebhookError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)},
                         sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
