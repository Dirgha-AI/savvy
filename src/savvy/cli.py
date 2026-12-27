"""Savvy CLI: `doctor` environment checks, `demo` offline proof, `mcp` stdio server. No clicks by default."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import SavvyConfig, redacted_repr
from .gate import Action, classify
from .onboarding import format_doctor, run_demo, run_doctor
from .voice import REGISTRY


def _cmd_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="savvy doctor",
                                     description="Check the Savvy environment (no network, no clicks).")
    parser.add_argument("--fix", action="store_true",
                        help="create the Savvy home and a default dry-run config if missing")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    result = run_doctor(fix=args.fix)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_doctor(result))
    return 0 if result["ok"] else 1


def _cmd_demo(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="savvy demo",
                                     description="Run the offline gate -> receipts -> replay demo.")
    parser.add_argument("--out", default=None,
                        help="directory for receipts.jsonl (default: a temp directory)")
    parser.add_argument("--quiet", action="store_true", help="print only the final line")
    args = parser.parse_args(argv)
    try:
        summary = run_demo(Path(args.out) if args.out else None, verbose=not args.quiet)
    except Exception as exc:  # fail closed, but a demo should report cleanly
        print(f"savvy demo failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.quiet:
        print(summary["lines"][-1])
    return 0


def _legacy_doctor() -> int:
    """No-subcommand form kept compatible with the original skeleton."""
    config = SavvyConfig.from_env()
    print(redacted_repr(config))
    print(f"voice backends registered: {len(REGISTRY)}")
    for info in REGISTRY.values():
        print(f"  - {info.backend_id} [{info.kind}, {info.license}, on-device={info.on_device}]")
    sample = Action(kind="script", text="echo hello")
    print(f"sample gate: {sample.text!r} -> {classify(sample)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        return _legacy_doctor()
    if args[0] == "doctor":
        return _cmd_doctor(args[1:])
    if args[0] == "demo":
        return _cmd_demo(args[1:])
    if args[0] == "mcp":
        from .mcp_server import serve_stdio

        serve_stdio()
        return 0
    if args[0] == "noca":
        from .noca_cli import main as noca_main

        return noca_main(args[1:])
    if args[0] == "task":
        from .task_cli import main as task_main

        return task_main(args[1:])
    if args[0] in ("local", "code", "verify"):
        from . import surface_cli

        handlers = {"local": surface_cli.cmd_local, "code": surface_cli.cmd_code,
                    "verify": surface_cli.cmd_verify}
        return handlers[args[0]](args[1:])
    if args[0] in ("run", "models", "parse", "trajectories"):
        from . import native_cli

        handlers = {"run": native_cli.cmd_run, "models": native_cli.cmd_models,
                    "parse": native_cli.cmd_parse,
                    "trajectories": native_cli.cmd_trajectories}
        return handlers[args[0]](args[1:])
    if args[0] in ("-h", "--help", "help"):
        print("usage: savvy [doctor [--fix] [--json] | demo [--out DIR] [--quiet] | mcp] | noca ...")
        print("       savvy task start|status|pause|resume|stop|inject|respond|events"
              "|screenshots|serve ...")
        print("       savvy run --instruction TEXT (--script FILE | --base-url URL)")
        print("       savvy models list|show|serve <id>")
        print("       savvy parse TEXT [--native] [--json]")
        print("       savvy trajectories show <path> [--json]")
        return 0
    print(f"unknown command: {args[0]} (available: doctor, demo, mcp, noca, task, run, models, parse)")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
