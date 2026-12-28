"""``savvy instabox`` CLI: offload heavy processing to InstaBox machines.

Subcommands (dry-run is the default; pass ``--live`` and ``--approved`` to
dispatch):

* ``machines`` -- list machines in the workspace;
* ``get <machine>`` -- read one machine;
* ``usage`` -- read workspace usage and limits;
* ``create --name N [--vcpus N --mem-mib N] [--template T]``;
* ``exec <machine> [--cwd DIR] [--timeout SECONDS] -- <command...>``;
* ``suspend|resume|stop|start|delete <machine>``;
* ``offload <name> [--create] [--vcpus N --mem-mib N] [--cwd DIR]
  [--timeout SECONDS] -- <command...>`` -- find a machine by name (create it
  with ``--create`` when absent) and run the command.

All output is JSON on stdout; errors go to stderr with a nonzero exit code.
The API key comes from ``INSTABOX_API_KEY`` and is never printed.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

from .gate import ActuationMode
from .instabox import DEFAULT_BASE_URL
from .instabox_plug import MAX_WAIT_S, InstaboxPlug, InstaboxPlugOutcome
from .receipts import ReceiptLog


def _mode(args: argparse.Namespace) -> ActuationMode:
    return ActuationMode.DRIVE if getattr(args, "live", False) else ActuationMode.DRY_RUN


def _receipts_path(args: argparse.Namespace) -> Path:
    explicit = getattr(args, "receipts", None) or os.environ.get("SAVVY_INSTABOX_RECEIPTS")
    if explicit:
        return Path(explicit).expanduser()
    home = os.environ.get("SAVVY_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".savvy"
    return base / "instabox" / "receipts.jsonl"


def _plug(args: argparse.Namespace, *, receipts: ReceiptLog | None = None) -> InstaboxPlug:
    return InstaboxPlug(
        base_url=args.base_url or DEFAULT_BASE_URL,
        api_key=os.environ.get("INSTABOX_API_KEY", ""),
        mode=_mode(args),
        receipts=receipts if receipts is not None else ReceiptLog(_receipts_path(args)),
        unavailable_cooldown_s=0,
    )


def _outcome_dict(outcome: InstaboxPlugOutcome) -> dict[str, Any]:
    data: dict[str, Any] = {
        "status": outcome.status,
        "operation": outcome.operation,
        "machine": outcome.machine,
        "mutating": outcome.mutating,
        "reason": outcome.reason,
        "reason_code": outcome.reason_code,
        "receipt_hash": outcome.receipt_hash,
    }
    if outcome.result is not None:
        data["status_code"] = outcome.result.status_code
        data["ok"] = outcome.result.ok
        data["body_sha256"] = outcome.result.body_sha256
        try:
            data["body"] = outcome.result.json()
        except Exception:
            data["body"] = outcome.result.text[:2000]
    return data


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _command_parts(values: list[str]) -> list[str]:
    parts = list(values or [])
    if parts and parts[0] == "--":
        parts = parts[1:]
    return parts


def _command_params(args: argparse.Namespace) -> dict[str, Any] | None:
    parts = _command_parts(args.command)
    if not parts:
        return None
    params: dict[str, Any] = {"cmd": parts[0]} if len(parts) == 1 else {"argv": parts}
    if getattr(args, "cwd", None):
        params["cwd"] = args.cwd
    if getattr(args, "timeout", None) is not None:
        params["timeoutSeconds"] = args.timeout
    return params


def _machines_from(outcome: InstaboxPlugOutcome) -> list[dict[str, Any]] | None:
    """Machines from a list outcome; None when the body is unreadable."""
    if outcome.result is None:
        return None
    try:
        body = outcome.result.json()
    except Exception:
        return None
    if not isinstance(body, dict) or not isinstance(body.get("machines"), list):
        return None
    machines = body["machines"]
    if not all(isinstance(m, dict) for m in machines):
        return None
    return machines


def _find_by_name(machines: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    for machine in machines:
        if machine.get("name") == name:
            return machine
    return None


def _remote_exit_code(outcome: InstaboxPlugOutcome) -> int | None:
    """exitCode from an exec response body, when the body carries one."""
    if outcome.operation != "exec" or outcome.result is None:
        return None
    try:
        body = outcome.result.json()
    except Exception:
        return None
    code = body.get("exitCode", body.get("exit_code")) if isinstance(body, dict) else None
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return code


def _cmd_simple(args: argparse.Namespace, operation: str, *, machine: str = "",
                params: dict[str, Any] | None = None) -> int:
    plug = _plug(args)
    try:
        outcome = plug.act(operation, machine=machine, params=params,
                           approved=getattr(args, "approved", False))
    finally:
        plug.close()
    _print(_outcome_dict(outcome))
    if outcome.status not in ("dry_run", "executed"):
        return 1
    return 1 if _remote_exit_code(outcome) not in (None, 0) else 0


def _machine_id_from(outcome: InstaboxPlugOutcome) -> str:
    if outcome.result is None:
        return ""
    try:
        body = outcome.result.json()
    except Exception:
        return ""
    if isinstance(body, dict):
        if isinstance(body.get("machineId"), str):
            return body["machineId"]
        machine = body.get("machine")
        if isinstance(machine, dict) and isinstance(machine.get("id"), str):
            return machine["id"]
        if isinstance(body.get("id"), str) and body["id"].startswith("m_"):
            return body["id"]
    return ""


def _preflight(args: argparse.Namespace, params: dict[str, Any], *,
               receipts: ReceiptLog | None = None) -> InstaboxPlugOutcome:
    """Gate, validation and approval check for the exec step, without dispatching."""
    probe = InstaboxPlug(
        base_url=args.base_url or DEFAULT_BASE_URL, mode=ActuationMode.DRY_RUN,
        receipts=receipts if receipts is not None else ReceiptLog(_receipts_path(args)),
        unavailable_cooldown_s=0)
    return probe.act("exec", machine="m_planned", params=params, approved=args.approved)


def _validate_offload_args(args: argparse.Namespace) -> str | None:
    wait = args.wait_timeout
    if not math.isfinite(wait) or not 0 <= wait <= MAX_WAIT_S:
        return f"--wait-timeout must be finite and in [0, {MAX_WAIT_S}], got {wait}"
    return None


def _cmd_offload(args: argparse.Namespace) -> int:
    params = _command_params(args)
    if params is None:
        plug = _plug(args)
        try:
            outcome = plug.act("exec", machine="m_planned", params={}, approved=args.approved)
        finally:
            plug.close()
        _print(_outcome_dict(outcome))
        print("error: offload needs a command after --", file=sys.stderr)
        return 2
    receipts = ReceiptLog(_receipts_path(args))
    plug = _plug(args, receipts=receipts)
    try:
        if _mode(args) is ActuationMode.DRY_RUN:
            steps: list[dict[str, Any]] = []
            if args.create:
                steps.append(_outcome_dict(plug.act(
                    "create", params={"name": args.name, "vcpus": args.vcpus,
                                      "mem_mib": args.mem_mib, "template_id": args.template},
                    approved=args.approved)))
            steps.append(_outcome_dict(plug.act(
                "exec", machine="m_planned", params=params, approved=args.approved)))
            ok = all(step["status"] == "dry_run" for step in steps)
            blocked = next((step for step in steps if step["status"] == "blocked"), None)
            payload: dict[str, Any] = {
                "status": "dry_run" if ok else ("blocked" if blocked else "needs_approval"),
                "name": args.name, "steps": steps}
            if blocked is not None:
                payload["reason_code"] = blocked["reason_code"]
                payload["reason"] = blocked["reason"]
            _print(payload)
            return 0 if ok else 1
        problem = _validate_offload_args(args)
        if problem is not None:
            receipt_hash = receipts.append("instabox", {
                "dispatch": 0.0, "provider": "instabox", "operation": "exec",
                "machine_sha256": "", "mutating": True, "mode": _mode(args).value,
                "status": "blocked", "reason_code": "validation",
                "request_sha256": "", "response_sha256": ""})["hash"]
            _print({"status": "blocked", "operation": "offload", "machine": args.name,
                    "reason_code": "validation", "reason": problem, "receipt_hash": receipt_hash})
            return 1
        checked = _preflight(args, params, receipts=receipts)
        if checked.status != "dry_run":
            _print({"status": checked.status, "operation": "offload", "machine": args.name,
                    "reason_code": checked.reason_code, "reason": checked.reason,
                    "receipt_hash": checked.receipt_hash})
            return 1
        listed = plug.act("list")
        if listed.status != "executed":
            _print(_outcome_dict(listed))
            return 1
        machines = _machines_from(listed)
        if machines is None:
            _print({"status": "blocked", "operation": "offload", "machine": args.name,
                    "reason_code": "bad_response",
                    "reason": "machine list response is not readable; refusing to create"})
            return 1
        machine = _find_by_name(machines, args.name)
        machine_id = str(machine.get("id", "")) if machine else ""
        if machine is None and args.create:
            created = plug.act("create", params={
                "name": args.name, "vcpus": args.vcpus,
                "mem_mib": args.mem_mib, "template_id": args.template},
                approved=args.approved)
            if created.status != "executed":
                _print(_outcome_dict(created))
                return 1
            machine_id = _machine_id_from(created)
            if not machine_id:
                relisted = plug.act("list")
                relisted_machines = _machines_from(relisted) if relisted.status == "executed" else None
                found = _find_by_name(relisted_machines, args.name) if relisted_machines is not None else None
                machine_id = str(found.get("id", "")) if found else ""
            if not machine_id:
                _print({"status": "blocked", "operation": "offload", "machine": args.name,
                        "reason_code": "machine_not_found",
                        "reason": "create returned no machineId and the machine is not listed yet"})
                return 1
        if not machine_id:
            _print({"status": "blocked", "operation": "offload", "machine": args.name,
                    "reason_code": "machine_not_found",
                    "reason": f"no machine named {args.name!r}; pass --create to make one"})
            return 1
        if machine is not None:
            state = str(machine.get("state", ""))
            if state == "stopped":
                started = plug.act("start", machine=machine_id, approved=args.approved)
                if started.status != "executed":
                    _print(_outcome_dict(started))
                    return 1
            elif state in ("paused", "suspended"):
                resumed = plug.act("resume", machine=machine_id, approved=args.approved)
                if resumed.status != "executed":
                    _print(_outcome_dict(resumed))
                    return 1
        ready = plug.wait_ready(machine_id, timeout_s=args.wait_timeout)
        if not ready.get("ok"):
            _print({"status": "blocked", "operation": "offload", "machine": machine_id,
                    "reason_code": ready.get("reason_code", "not_ready"),
                    "reason": ready.get("reason", "machine not ready"),
                    "state": ready.get("state", "")})
            return 1
        outcome = plug.act("exec", machine=machine_id, params=params, approved=args.approved)
    finally:
        plug.close()
    _print(_outcome_dict(outcome))
    if outcome.status != "executed":
        return 1
    return 1 if _remote_exit_code(outcome) not in (None, 0) else 0


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--live", action="store_true",
                        help="dispatch for real (default: dry-run, nothing sent)")
    parser.add_argument("--approved", action="store_true",
                        help="human approval for mutating operations")
    parser.add_argument("--base-url", default=os.environ.get("INSTABOX_API_URL", DEFAULT_BASE_URL),
                        help="API base URL (default https://api.instabox.sh)")
    parser.add_argument("--receipts", default=None,
                        help="receipts JSONL path (default: $SAVVY_HOME/instabox/receipts.jsonl)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="savvy instabox", description=__doc__)
    sub = parser.add_subparsers(dest="command_name", required=True)

    machines = sub.add_parser("machines", help="list machines in the workspace")
    _add_common(machines)
    machines.set_defaults(func=lambda a: _cmd_simple(a, "list"))

    get = sub.add_parser("get", help="read one machine")
    get.add_argument("machine")
    _add_common(get)
    get.set_defaults(func=lambda a: _cmd_simple(a, "get", machine=a.machine))

    usage = sub.add_parser("usage", help="read workspace usage and limits")
    _add_common(usage)
    usage.set_defaults(func=lambda a: _cmd_simple(a, "usage"))

    create = sub.add_parser("create", help="create a machine for heavy processing")
    create.add_argument("--name", required=True)
    create.add_argument("--vcpus", type=int, default=None)
    create.add_argument("--mem-mib", dest="mem_mib", type=int, default=None)
    create.add_argument("--template", default=None)
    _add_common(create)
    create.set_defaults(func=lambda a: _cmd_simple(
        a, "create",
        params={"name": a.name, "vcpus": a.vcpus, "mem_mib": a.mem_mib,
                "template_id": a.template}))

    run = sub.add_parser("exec", help="run a command in a machine")
    run.add_argument("machine")
    run.add_argument("--cwd", default=None)
    run.add_argument("--timeout", type=int, default=None)
    run.add_argument("command", nargs="*")
    _add_common(run)
    run.set_defaults(func=lambda a: _cmd_simple(a, "exec", machine=a.machine,
                                                params=_command_params(a)))

    for action in ("suspend", "resume", "stop", "start", "delete"):
        lifecycle = sub.add_parser(action, help=f"{action} a machine")
        lifecycle.add_argument("machine")
        _add_common(lifecycle)
        lifecycle.set_defaults(func=lambda a, op=action: _cmd_simple(a, op, machine=a.machine))

    offload = sub.add_parser("offload", help="find (or create) a machine and run a command")
    offload.add_argument("name")
    offload.add_argument("--create", action="store_true")
    offload.add_argument("--vcpus", type=int, default=None)
    offload.add_argument("--mem-mib", dest="mem_mib", type=int, default=None)
    offload.add_argument("--template", default=None)
    offload.add_argument("--cwd", default=None)
    offload.add_argument("--timeout", type=int, default=None)
    offload.add_argument("--wait-timeout", dest="wait_timeout", type=float, default=180.0,
                         help="seconds to wait for the machine to be running (default 180)")
    offload.add_argument("command", nargs="*")
    _add_common(offload)
    offload.set_defaults(func=_cmd_offload)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
