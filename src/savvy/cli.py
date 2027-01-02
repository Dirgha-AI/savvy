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


def _resolve_twinsight_dataset(explicit: str | None) -> Path | None:
    candidates = ([Path(explicit)] if explicit else
                  [Path("datasets/twinsight-v0.3"),
                   Path("packages/savvy-twinsight/datasets/twinsight-v0.3")])
    for candidate in candidates:
        if (candidate / "tasks.jsonl").is_file():
            return candidate
    return None


def _cmd_evaluate_pair(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy evaluate-pair",
        description="Score one counterfactual pair (base + twin) against the TwinSight "
                    "pack and emit bounded evidence. Needs the savvy-twinsight package.")
    parser.add_argument("--dataset", default=None,
                        help="TwinSight dataset directory (default: datasets/twinsight-v0.3 "
                             "or packages/savvy-twinsight/datasets/twinsight-v0.3)")
    parser.add_argument("--pair-id", required=True, help="pair id from tasks.jsonl")
    parser.add_argument("--base", required=True, help="model answer for the base frame")
    parser.add_argument("--twin", required=True, help="model answer for the twin frame")
    parser.add_argument("--json", action="store_true", help="print the evidence record as JSON")
    parser.add_argument("--out", default=None, help="write the evidence record to this path")
    parser.add_argument("--require-correct", action="store_true",
                        help="exit 1 when the pair is not answered correctly on both frames")
    args = parser.parse_args(argv)
    try:
        from twinsight.evaluate import evaluate_pair
    except ImportError:
        print("savvy evaluate-pair needs the savvy-twinsight package: "
              "pip install ./packages/savvy-twinsight", file=sys.stderr)
        return 2
    dataset = _resolve_twinsight_dataset(args.dataset)
    if dataset is None:
        print("savvy evaluate-pair: dataset not found; pass --dataset <dir> with tasks.jsonl",
              file=sys.stderr)
        return 2
    try:
        record = evaluate_pair(dataset, args.pair_id, args.base, args.twin)
    except (ValueError, FileNotFoundError) as exc:
        print(f"savvy evaluate-pair: {exc}", file=sys.stderr)
        return 2
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
    else:
        verdict = ("paired correct" if record["paired_correct"]
                   else f"not paired correct ({record['decomposition']})")
        print(f"{record['pair_id']} [{record['property']}]: {verdict}; "
              f"base {record['base']['answer']!r} vs {record['base']['ground_truth']!r}, "
              f"twin {record['twin']['answer']!r} vs {record['twin']['ground_truth']!r}")
    if args.require_correct and not record["paired_correct"]:
        return 1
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
        if any(flag in ("-h", "--help") for flag in args[1:]):
            print(
                "usage: savvy mcp [--help] [--version]\n"
                "\n"
                "Serve the dry-run Savvy MCP surface over stdio (newline-delimited\n"
                "JSON-RPC 2.0, one request line in and one reply line out).\n"
                "No tool executes an action in dry-run mode."
            )
            return 0
        if any(flag in ("--version", "-V") for flag in args[1:]):
            from . import __version__

            print(f"savvy {__version__}")
            return 0
        from .mcp_server import serve_stdio

        serve_stdio()
        return 0
    if args[0] == "noca":
        from .noca_cli import main as noca_main

        return noca_main(args[1:])
    if args[0] == "instabox":
        from .instabox_cli import main as instabox_main

        return instabox_main(args[1:])
    if args[0] == "task":
        from .task_cli import main as task_main

        return task_main(args[1:])
    if args[0] == "voice":
        from .voice_cli import main as voice_main

        return voice_main(args[1:])
    if args[0] == "totp":
        from .totp_cli import main as totp_main

        return totp_main(args[1:])
    if args[0] == "preflight":
        from .preflight import main as preflight_main

        return preflight_main(args[1:])
    if args[0] == "live-gate":
        from .live_gate import main as live_gate_main

        return live_gate_main(args[1:])
    if args[0] == "live-browser":
        from .live_browser import main as live_browser_main

        return live_browser_main(args[1:])
    if args[0] == "live-ci":
        from .live_ci import main as live_ci_main

        return live_ci_main(args[1:])
    if args[0] == "desktop-seat":
        from .desktop_seat import main as desktop_seat_main

        return desktop_seat_main(args[1:])
    if args[0] == "schedule":
        from .schedule_cli import main as schedule_main

        return schedule_main(args[1:])
    if args[0] == "webhook":
        from .webhook_cli import main as webhook_main

        return webhook_main(args[1:])
    if args[0] == "osworld":
        from .osworld_cli import main as osworld_main

        return osworld_main(args[1:])
    if args[0] == "audit":
        from .audit_cli import main as audit_main

        return audit_main(args[1:])
    if args[0] == "pool":
        from .pool_cli import main as pool_main

        return pool_main(args[1:])
    if args[0] == "record":
        from .recording_cli import main as recording_main

        return recording_main(args[1:])
    if args[0] == "clipboard":
        from .clipboard_cli import main as clipboard_main

        return clipboard_main(args[1:])
    if args[0] == "memory":
        from .memory_cli import main as memory_main

        return memory_main(args[1:])
    if args[0] == "parse-screen":
        from .screen_parse import main as parse_screen_main

        return parse_screen_main(args[1:])
    if args[0] == "bridge":
        from .bridge_cli import main as bridge_main

        return bridge_main(args[1:])
    if args[0] == "cdp":
        from .cdp_cli import main as cdp_main

        return cdp_main(args[1:])
    if args[0] == "a11y":
        from .a11y_cli import main as a11y_main

        return a11y_main(args[1:])
    if args[0] == "capture":
        from .screen_cli import main as capture_main

        return capture_main(args[1:])
    if args[0] == "evaluate-pair":
        return _cmd_evaluate_pair(args[1:])
    if args[0] == "grounding-eval":
        from .grounding_eval import main as grounding_eval_main

        return grounding_eval_main(args[1:])
    if args[0] == "workflow":
        from .workflow_cli import main as workflow_main

        return workflow_main(args[1:])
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
    if args[0] in ("--version", "-V", "version"):
        from . import __version__

        print(f"savvy {__version__}")
        return 0
    if args[0] in ("-h", "--help", "help"):
        print("usage: savvy [doctor [--fix] [--json] | demo [--out DIR] [--quiet] | mcp] | noca ...")
        print("       savvy task start|status|pause|resume|stop|inject|respond|events"
              "|screenshots|serve ...")
        print("       savvy schedule add|list|remove|tick ...")
        print("       savvy webhook sign|verify|serve ...")
        print("       savvy run --instruction TEXT (--script FILE | --base-url URL)")
        print("       savvy voice doctor [--json] | selftest [--json] | transcribe WAV [--stt ...]")
        print("       savvy models list|show|serve <id>|default")
        print("       savvy parse TEXT [--native] [--json]")
        print("       savvy trajectories show <path> [--json]")
        print("       savvy instabox machines|get|usage|create|exec|suspend|resume|stop|start|delete|offload ...")
        print("       savvy totp code <handle> | verify <handle> <code> [--secrets-file PATH] [--json]")
        print("       savvy preflight [--json]")
        print("       savvy live-gate [--live] [--out DIR] [--json]")
        print("       savvy live-browser [--live] [--profile DIR] [--out DIR] [--json]")
        print("       savvy live-ci report --dir DIR [--out FILE] [--json]")
        print("       savvy desktop-seat [up|down] [--live] [--id ID] [--out DIR]")
        print("       savvy osworld list --tasks PATH | classify --results DIR [--json]")
        print("       savvy osworld live --target NAME --tasks PATH [--live] [--json]")
        print("       savvy audit export --receipts FILE [--format bundle|jsonl|cef] [--out FILE]")
        print("       savvy audit verify BUNDLE [--public-key HEX]")
        print("       savvy audit metrics --receipts FILE [--format prometheus|json|otlp]")
        print("       savvy pool plan --jobs FILE [--workers N] [--json]")
        print("       savvy record verify DIR | video DIR --out FILE [--fps N] [--json]")
        print("       savvy clipboard read|write|notify [--live] [--receipts FILE] [--json]")
        print("       savvy evaluate-pair --pair-id ID --base ANSWER --twin ANSWER [--json]")
        print("       savvy grounding-eval --dataset FILE [--threshold 0.55] [--json]")
        print("       savvy workflow validate|plan FILE [--json]")
        return 0
    print(
        f"unknown command: {args[0]} (available: doctor, demo, mcp, noca, task, voice, schedule, "
        "webhook, audit, clipboard, pool, record, osworld, run, models, parse, instabox, totp, "
        "preflight, live-gate, live-browser, live-ci, desktop-seat, evaluate-pair, grounding-eval)",
        file=sys.stderr,
    )
    print("Run `savvy --help` for usage.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
