"""``savvy noca`` CLI: drive a NOCA target, import traces, export task traces.

Subcommands (dry-run is the default for ``send``):

* ``tools``  -- fetch and validate the target tool catalog, or print the
  local Savvy registry catalog with ``--local``;
* ``health`` -- probe one service's documented health routes (one attempt);
* ``send``  -- gate + allowlist + approval + state_id, then dry-run or live
  dispatch through :class:`savvy.noca_plug.NocaPlug`;
* ``import`` -- import ``traj.jsonl`` + ``summary.json`` into hash-chained
  receipts and print the deterministic replay plan;
* ``export`` -- export a persisted task event stream as ``traj.jsonl`` +
  ``summary.json``.

All output is JSON on stdout; errors go to stderr with a nonzero exit code.
Tokens are only ever passed to the transport, never printed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .gate import ActuationMode
from .noca_controllers import ArtifactStore, RouteCatalog
from .noca_plug import NocaPlug
from .noca_tasks import TaskStore, export_trace
from .noca_trace import compile_replay_plan, import_trace
from .noca_transport import UrllibNocaTransport
from .tool_registry import ToolRegistry, builtin_specs


def _transport(args: argparse.Namespace) -> UrllibNocaTransport:
    return UrllibNocaTransport(
        args.base_url, token=getattr(args, "token", "") or "",
        ca_path=getattr(args, "ca", None))


def _fetch_catalog(args: argparse.Namespace) -> RouteCatalog:
    transport = _transport(args)
    try:
        response = transport.request("GET", "/v1/tools")
    finally:
        transport.close()
    payload = response.json()
    return RouteCatalog.from_payload(payload)


def _cmd_tools(args: argparse.Namespace) -> int:
    if args.local:
        registry = ToolRegistry()
        for spec in builtin_specs():
            registry.register(spec)
        print(json.dumps(registry.noca_catalog(), indent=2, sort_keys=True))
        return 0
    catalog = _fetch_catalog(args)
    print(json.dumps({"version": catalog.version,
                      "tools": [dict(route.raw) for route in catalog.routes]},
                     indent=2, sort_keys=True))
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    plug = NocaPlug(args.service, transport=_transport(args),
                    unavailable_cooldown_s=0)
    try:
        result = plug.probe()
    finally:
        plug.close()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


def _parse_params(values: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for item in values or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"--param must be key=value, got {item!r}")
        params[key] = value
    return params


def _cmd_send(args: argparse.Namespace) -> int:
    body = json.loads(args.json) if args.json is not None else None
    if body is not None and not isinstance(body, dict):
        raise ValueError("--json must be a JSON object")
    params = _parse_params(args.param or [])
    if args.catalog:
        catalog = RouteCatalog.from_payload(
            json.loads(Path(args.catalog).read_text(encoding="utf-8")))
    else:
        catalog = _fetch_catalog(args)
    mode = ActuationMode.DRY_RUN if args.mode == "dry-run" else ActuationMode.DRIVE
    plug = NocaPlug(args.service, transport=_transport(args), catalog=catalog,
                    mode=mode, unavailable_cooldown_s=0)
    try:
        outcome = plug.act(args.method, args.path, json_body=body, params=params,
                           state_id=args.state_id, approved=args.approved)
    finally:
        plug.close()
    summary: dict[str, Any] = {
        "status": outcome.status,
        "service": outcome.service,
        "method": outcome.method,
        "path": outcome.path,
        "route": outcome.route,
        "mutating": outcome.mutating,
        "reason": outcome.reason,
        "reason_code": outcome.reason_code,
        "receipt_hash": outcome.receipt_hash,
    }
    if outcome.result is not None:
        summary["status_code"] = outcome.result.status_code
        summary["body_sha256"] = outcome.result.body_sha256
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if outcome.status in ("dry_run", "executed") else 1


def _cmd_import(args: argparse.Namespace) -> int:
    artifacts = ArtifactStore(args.artifacts) if args.artifacts else None
    imported = import_trace(
        args.traj, args.summary, receipts_path=args.receipts,
        artifacts=artifacts, secrets=tuple(args.secret or ()))
    ok, detail = imported.verify()
    plan = compile_replay_plan(imported)
    print(json.dumps({
        "events": len(imported.events),
        "redacted_summary": imported.redacted_summary,
        "receipt_ok": ok,
        "receipt_detail": detail,
        "replay_plan": plan,
    }, indent=2, sort_keys=True))
    return 0 if ok else 1


def _cmd_export(args: argparse.Namespace) -> int:
    store = TaskStore(args.store)
    result = export_trace(store, args.task_id, args.out)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="savvy noca",
        description="Drive a NOCA-style target, import traces, export task traces.")
    sub = parser.add_subparsers(dest="command", required=True)

    tools = sub.add_parser("tools", help="print the target or local tool catalog")
    tools.add_argument("--base-url", default="")
    tools.add_argument("--token", default="")
    tools.add_argument("--ca", default=None)
    tools.add_argument("--local", action="store_true")
    tools.set_defaults(func=_cmd_tools)

    health = sub.add_parser("health", help="probe one service's health routes")
    health.add_argument("--base-url", required=True)
    health.add_argument("--service", required=True,
                        choices=("computer", "browser", "terminal"))
    health.add_argument("--token", default="")
    health.add_argument("--ca", default=None)
    health.set_defaults(func=_cmd_health)

    send = sub.add_parser("send", help="gate + dispatch one Lite request")
    send.add_argument("--base-url", required=True)
    send.add_argument("--service", required=True,
                      choices=("computer", "browser", "terminal"))
    send.add_argument("--method", required=True)
    send.add_argument("--path", required=True)
    send.add_argument("--json", default=None)
    send.add_argument("--param", action="append", default=[])
    send.add_argument("--state-id", default=None)
    send.add_argument("--approved", action="store_true")
    send.add_argument("--mode", choices=("dry-run", "live"), default="dry-run")
    send.add_argument("--catalog", default=None)
    send.add_argument("--token", default="")
    send.add_argument("--ca", default=None)
    send.set_defaults(func=_cmd_send)

    imp = sub.add_parser("import", help="import traj.jsonl + summary.json")
    imp.add_argument("--traj", required=True)
    imp.add_argument("--summary", default=None)
    imp.add_argument("--receipts", required=True)
    imp.add_argument("--artifacts", default=None)
    imp.add_argument("--secret", action="append", default=[])
    imp.set_defaults(func=_cmd_import)

    export = sub.add_parser("export", help="export a task store as traj + summary")
    export.add_argument("--store", required=True)
    export.add_argument("--task-id", required=True)
    export.add_argument("--out", required=True)
    export.set_defaults(func=_cmd_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # fail closed with a typed message, never a traceback
        code = getattr(exc, "code", type(exc).__name__)
        print(f"savvy noca: {code}: {exc}", file=sys.stderr)
        return 2
