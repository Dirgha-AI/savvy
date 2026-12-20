"""CLI handlers for the v2 depth surfaces: `local`, `code`, `verify`.

Kept apart from ``cli.py`` so the dispatcher stays a table and each surface
keeps its own argument parsing. Every command is read-only or dry-run by
default and returns a non-zero exit code when it refuses.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .completion_verify import ClaimError, verify_claim
from .config import SavvyConfig
from .local_mode import (CloudRequirementRefused, InvalidProfile, LocalModeError,
                         resolve_profile)
from .code_run import CodeRunError, ScriptRunner, bind_dry_run
from .tool_registry import ToolRegistry, UnknownTool

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_local(argv: list[str]) -> int:
    """Report, and optionally enforce, the offline posture of this host."""
    parser = argparse.ArgumentParser(
        prog="savvy local",
        description="Classify every hop as on-device or network, or refuse a local-only run.")
    parser.add_argument("--planner", default=None,
                        help="planner spec to classify (vendor:model); omit if unused")
    parser.add_argument("--local-only", action="store_true",
                        help="refuse unless every hop is on-device (also SAVVY_LOCAL_ONLY=1)")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)
    try:
        config = SavvyConfig.from_env()
        profile = resolve_profile(config, planner_spec=args.planner,
                                  local_only=True if args.local_only else None)
    except CloudRequirementRefused as exc:
        payload = {"status": "refused", "reason_code": "cloud_required",
                   "hops": list(exc.hops)}
        if args.json:
            _print_json(payload)
        else:
            print("refused: network required by " + ", ".join(exc.hops), file=sys.stderr)
        return EXIT_REFUSED
    except (InvalidProfile, LocalModeError) as exc:
        payload = {"status": "error", "reason_code": getattr(exc, "code", "invalid_profile"),
                   "reason": str(exc)}
        if args.json:
            _print_json(payload)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    report = profile.to_dict()
    if args.json:
        _print_json(report)
    else:
        posture = "offline-ready" if report["offline_ready"] else "needs network"
        print(f"mode={report['mode']} local_only={report['local_only']} -> {posture}")
        for hop in report["hops"]:
            mark = "local" if hop["local"] else "cloud"
            print(f"  {hop['hop']:<8} {mark:<6} {hop['reason']}")
        if report["api_key_present"]:
            print("  api key: present (value never shown)")
    return EXIT_OK


def _read_script(args: argparse.Namespace) -> str:
    if args.file is not None:
        return Path(args.file).read_text(encoding="utf-8")
    if args.script == "-":
        return sys.stdin.read()
    return args.script or ""


def cmd_code(argv: list[str]) -> int:
    """Run a bounded code-mode script against dry-run tools (gate in front)."""
    parser = argparse.ArgumentParser(
        prog="savvy code",
        description="Run a bounded code-mode script over allowlisted tools.")
    parser.add_argument("--file", default=None, help="script file to run")
    parser.add_argument("--script", default=None, help="inline script ('-' reads stdin)")
    parser.add_argument("--allow", default="",
                        help="comma-separated tool names the script may call (required)")
    parser.add_argument("--approve", action="store_true",
                        help="approve mutating tools for this run (gate still applies)")
    parser.add_argument("--live", action="store_true",
                        help="request live dispatch; refuses unless a backend is bound")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)

    names = tuple(name.strip() for name in args.allow.split(",") if name.strip())
    if not names:
        print("error: --allow is required (no implicit allow-all)", file=sys.stderr)
        return EXIT_USAGE
    try:
        script = _read_script(args)
    except OSError as exc:
        print(f"error: cannot read script: {exc}", file=sys.stderr)
        return EXIT_USAGE

    registry = ToolRegistry()
    from .tool_registry import builtin_specs

    for spec in builtin_specs():
        registry.register(spec)
    dry_run = not args.live
    try:
        if dry_run:
            bind_dry_run(registry, names)
        runner = ScriptRunner(registry, approved=args.approve, dry_run=dry_run)
        report = runner.run(script, tools=names)
    except UnknownTool as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except CodeRunError as exc:
        payload = {"status": "refused", "reason_code": getattr(exc, "code", "code_run_error"),
                   "reason": str(exc)}
        if args.json:
            _print_json(payload)
        else:
            print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    payload = report.to_dict()
    if args.json:
        _print_json(payload)
    else:
        print(f"status={report.status} calls={len(report.calls)} steps={report.steps} "
              f"dry_run={report.dry_run}")
        if not report.ok:
            print(f"  reason: {report.reason_code}: {report.reason}")
    return EXIT_OK if report.ok else EXIT_REFUSED


def cmd_verify(argv: list[str]) -> int:
    """Verify an evidence-gated completion claim (re-derive, never trust)."""
    parser = argparse.ArgumentParser(
        prog="savvy verify",
        description="Verify a completion claim against its cited evidence.")
    parser.add_argument("what", choices=("completion",),
                        help="what to verify (only 'completion' today)")
    parser.add_argument("--claim", required=True,
                        help="path to the completion claim JSON produced by a run")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)
    try:
        claim = json.loads(Path(args.claim).read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"error: cannot read claim: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ValueError as exc:
        print(f"error: claim is not valid JSON: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        report = verify_claim(claim)
    except ClaimError as exc:
        payload = {"verdict": "refused", "reason_code": "invalid_claim",
                   "reason": str(exc)}
        if args.json:
            _print_json(payload)
        else:
            print(f"refused: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        _print_json(report)
    else:
        print(f"verdict={report['verdict']} claimed={report['claimed_status']} "
              f"reasons={','.join(report['reason_codes'])}")
        if report["missing"]:
            print("  missing: " + ", ".join(report["missing"]))
    return EXIT_OK if report["ok"] else EXIT_REFUSED
