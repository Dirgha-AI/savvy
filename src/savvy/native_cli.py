"""CLI handlers for `savvy run` and `savvy models`.

Kept apart from ``cli.py`` so the dispatcher stays a table. ``savvy run`` is
dry-run only: it parses, gates and receipts every proposed action and never
dispatches to a device (live dispatch needs an executor wired by the
embedding product). ``savvy models`` lists or shows the static model profiles.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from .adaptive_zoom import ZoomPolicy, image_size
from .gate import classify
from .grammar import parse_line
from .model_profiles import (
    DEFAULT_PROFILE_ID,
    GROUNDER_MODEL_ENV,
    LAPTOP_FALLBACK_PROFILE_ID,
    default_profile,
    get_profile,
    grounder_model_source,
    laptop_fallback_profile,
    list_profiles,
    resolve_grounder_model,
    serving_recipe,
)
from .native_actions import parse_native_action
from .native_loop import (
    NativeLoop,
    OpenAICompatibleTransport,
    ScriptedTransport,
    StaticObserver,
)
from .receipts import ReceiptLog
from .task_verify import FileExistsVerifier, TextContainsVerifier
from .native_trajectories import export_trajectory, load_trajectory
from .privacy import known_secret_values
from .memory import SessionMemory

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_models(argv: list[str]) -> int:
    """List known model profiles or show one resolved profile."""
    parser = argparse.ArgumentParser(
        prog="savvy models",
        description="List or show native model profiles (coordinate space, prompt, context, licence).")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="list known model profiles")
    p_list.add_argument("--json", action="store_true", help="print machine-readable output")
    p_show = sub.add_parser("show", help="show one model profile (unknown ids resolve to generic)")
    p_show.add_argument("model", help="model id or family alias")
    p_show.add_argument("--json", action="store_true", help="print machine-readable output")
    p_serve = sub.add_parser("serve", help="print the serving recipe for one profile")
    p_serve.add_argument("model", help="model id or family alias")
    p_serve.add_argument("--runtime", default=None,
                         help="serving runtime (default: the profile's first listed runtime)")
    p_serve.add_argument("--json", action="store_true", help="print machine-readable output")
    p_default = sub.add_parser("default", help="show the default grounder and the env override")
    p_default.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)

    if args.command == "default":
        resolved = resolve_grounder_model()
        payload = {
            "default": DEFAULT_PROFILE_ID,
            "laptop_fallback": LAPTOP_FALLBACK_PROFILE_ID,
            "env": GROUNDER_MODEL_ENV,
            "resolved": resolved,
            "resolved_profile": get_profile(resolved).id,
            "source": grounder_model_source(),
            "default_profile": default_profile().to_dict(),
            "laptop_fallback_profile": laptop_fallback_profile().to_dict(),
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"default: {payload['default']}")
            print(f"laptop_fallback: {payload['laptop_fallback']}")
            print(f"env: {payload['env']}")
            print(f"resolved: {payload['resolved']} (profile {payload['resolved_profile']}, source {payload['source']})")
        return EXIT_OK

    if args.command == "list":
        profiles = [profile.to_dict() for profile in list_profiles()]
        if args.json:
            _print_json({"profiles": profiles})
        else:
            print(f"{'id':<20} {'family':<11} {'coords':<16} {'context':>9}  licence")
            for profile in list_profiles():
                context = str(profile.context_tokens) if profile.context_tokens else "-"
                print(f"{profile.id:<20} {profile.family:<11} "
                      f"{profile.coordinate_space:<16} {context:>9}  {profile.licence}")
        return EXIT_OK

    if args.command == "serve":
        profile = get_profile(args.model)
        try:
            recipe = serving_recipe(profile, args.runtime)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        payload = recipe.to_dict()
        payload["requested"] = args.model
        payload["resolved"] = profile.id
        if args.json:
            _print_json(payload)
        else:
            print(f"runtime: {recipe.runtime}")
            print(f"model: {recipe.model}")
            print(f"endpoint: {recipe.endpoint}")
            if recipe.command:
                print("command: " + " ".join(
                    part if part and all(c.isalnum() or c in "-_./:=<>" for c in part)
                    else repr(part) for part in recipe.command))
            if recipe.env:
                for key, value in recipe.env:
                    print(f"env: {key}={value}")
            print(f"notes: {recipe.notes}")
        return EXIT_OK

    profile = get_profile(args.model)
    payload = profile.to_dict()
    payload["requested"] = args.model
    payload["resolved"] = profile.id
    if args.json:
        _print_json(payload)
    else:
        print(f"id: {profile.id} (requested {args.model!r})")
        print(f"family: {profile.family}")
        print(f"display_name: {profile.display_name}")
        print(f"coordinate_space: {profile.coordinate_space}")
        print(f"prompt_template: {profile.prompt_template}")
        print(f"context_tokens: {profile.context_tokens}")
        print(f"licence: {profile.licence}")
        if profile.hf_id:
            print(f"hf_id: {profile.hf_id}")
        print(f"serving: {', '.join(profile.serving)}")
        if profile.notes:
            print(f"notes: {profile.notes}")
    return EXIT_OK


def cmd_parse(argv: list[str]) -> int:
    """Parse a command line or a native VLM reply without acting."""
    parser = argparse.ArgumentParser(
        prog="savvy parse",
        description="Parse a command line (or a native VLM reply with --native) without acting.")
    parser.add_argument("text", help="command line (e.g. 'click 10, 20') or native reply")
    parser.add_argument("--native", action="store_true",
                        help="parse a native Thought/Action reply")
    parser.add_argument("--model", default=None,
                        help="model id or profile id for --native coordinates "
                             f"(default: {GROUNDER_MODEL_ENV} or {DEFAULT_PROFILE_ID})")
    parser.add_argument("--width", type=int, default=None, help="frame width for pixel targets")
    parser.add_argument("--height", type=int, default=None, help="frame height for pixel targets")
    parser.add_argument("--element-ids", default="",
                        help="comma-separated element ids shown to the planner")
    parser.add_argument("--pyautogui", action="store_true",
                        help="with --native: also render pyautogui code (needs --width/--height)")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)

    if args.native:
        if args.pyautogui and (not args.width or not args.height):
            print("error: --pyautogui requires --width and --height", file=sys.stderr)
            return EXIT_USAGE
        model_id = resolve_grounder_model(args.model)
        native = parse_native_action(args.text, model_id=model_id,
                                     width=args.width, height=args.height)
        if native is None:
            payload = {"parsed": False, "reason": "no valid native action"}
            if args.json:
                _print_json(payload)
            else:
                print("not parsed: no valid native action", file=sys.stderr)
            return EXIT_REFUSED
        action = native.to_action(args.width, args.height)
        risk, decision, reason = classify(action)
        payload = {
            "parsed": True,
            "native": native.to_dict(),
            "action": {"kind": action.kind, "text": action.text, "target": action.target},
            "gate": {"risk": risk.value, "decision": decision.value, "reason": reason},
        }
        if args.pyautogui:
            payload["pyautogui"] = native.to_pyautogui(args.width, args.height)
        if args.json:
            _print_json(payload)
        else:
            print(f"native: {native.name} point={native.point} text={native.text!r}")
            print(f"action: {action.kind} {action.text!r} {action.target!r}")
            print(f"gate: {risk.value}/{decision.value} ({reason})")
            if args.pyautogui:
                print("pyautogui:")
                for line in payload["pyautogui"].splitlines():
                    print(f"  {line}")
        return EXIT_OK

    ids = ({int(part) for part in args.element_ids.split(",") if part.strip()}
           if args.element_ids else None)
    parsed = parse_line(args.text, ids)
    if parsed is None:
        payload = {"parsed": False, "reason": "not a command line"}
        if args.json:
            _print_json(payload)
        else:
            print("not parsed: not a command line", file=sys.stderr)
        return EXIT_REFUSED
    payload = {"parsed": True, "verb": parsed.verb, "args": list(parsed.args),
               "element_id": parsed.element_id, "coords": list(parsed.coords)}
    if args.json:
        _print_json(payload)
    else:
        print(f'ParsedCommand {{ verb: "{parsed.verb}", args: {list(parsed.args)!r}, '
              f"element_id: {parsed.element_id}, coords: {list(parsed.coords)!r} }}")
    return EXIT_OK


def _load_script(path: str) -> list[str]:
    """Read a JSONL script of model replies (a JSON string or {"reply": ...})."""
    replies: list[str] = []
    for lineno, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        if isinstance(obj, str):
            replies.append(obj)
        elif isinstance(obj, dict) and isinstance(obj.get("reply"), str):
            replies.append(obj["reply"])
        else:
            raise ValueError(
                f"{path}:{lineno}: expected a JSON string or {{\"reply\": \"...\"}}")
    if not replies:
        raise ValueError(f"{path}: no replies")
    return replies


def cmd_run(argv: list[str]) -> int:
    """Run one governed native-VLM task loop in dry-run mode."""
    parser = argparse.ArgumentParser(
        prog="savvy run",
        description="Run one governed native-VLM task loop (dry-run: gate and receipts, no dispatch).")
    parser.add_argument("--instruction", required=True, help="task instruction for the model")
    parser.add_argument("--model", default=None,
                        help="model id or profile id (default: SAVVY_GROUNDER_MODEL "
                             "or indeed-ui-8b; laptop-fallback selects qwen3-vl-4b)")
    parser.add_argument("--script", default=None,
                        help="JSONL file of scripted model replies (offline dry run)")
    parser.add_argument("--base-url", default=None,
                        help="OpenAI-compatible endpoint base URL (e.g. http://127.0.0.1:8000/v1)")
    parser.add_argument("--api-key-env", default="SAVVY_API_KEY",
                        help="environment variable holding the endpoint key (never printed)")
    parser.add_argument("--max-tokens", type=int, default=None,
                        help="max_tokens sent to the endpoint")
    parser.add_argument("--max-steps", type=int, default=10, help="step budget")
    parser.add_argument("--max-observations", type=int, default=5,
                        help="frames kept in the history window")
    parser.add_argument("--max-reflections", type=int, default=2,
                        help="retries allowed after a refused or failed action")
    parser.add_argument("--best-of-n", type=int, default=1,
                        help="sample N model replies per step and pick the best (default 1)")
    parser.add_argument("--width", type=int, default=1280, help="dry-run observation width")
    parser.add_argument("--height", type=int, default=800, help="dry-run observation height")
    parser.add_argument("--frame", default=None,
                        help="PNG/JPEG screenshot for the dry-run observation "
                             "(sets width/height from the image)")
    parser.add_argument("--zoom", action="store_true",
                        help="enable adaptive two-pass zoom + click verifier")
    parser.add_argument("--zoom-factor", type=float, default=4.0,
                        help="zoom crop factor when --zoom is enabled (default: 4.0)")
    parser.add_argument("--trace", default=None, help="write a JSONL trace to this path")
    parser.add_argument("--events", default=None,
                        help="write the JSONL event stream (run/step/action events) to this path")
    parser.add_argument("--export-trajectories", default=None,
                        help="write the run as a trajectory JSONL (state-action pairs) to this path")
    parser.add_argument("--memory", default=None,
                        help="SessionMemory JSON file to recall prior experience from")
    parser.add_argument("--memory-write", action="store_true",
                        help="with --memory: store a short outcome note on done and save the file")
    parser.add_argument("--receipts", default=None,
                        help="receipts JSONL path (default: a fresh temp directory)")
    parser.add_argument("--approve", action="store_true",
                        help="approve CONFIRM-class actions for this run (gate still applies)")
    parser.add_argument("--no-preconditions", action="store_true",
                        help="disable precondition/state checks before dispatch")
    parser.add_argument("--verify-file", default=None,
                        help="verify a finished() claim by checking this path exists")
    parser.add_argument("--verify-text", default=None,
                        help="verify a finished() claim by checking the final text contains this")
    parser.add_argument("--live", action="store_true",
                        help="request live dispatch (refused: the CLI has no executor)")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)

    if args.live:
        payload = {
            "status": "refused",
            "reason_code": "live_requires_executor",
            "reason": ("live mode requires an executor wired by the embedding product; "
                       "the CLI runs dry-run only"),
        }
        if args.json:
            _print_json(payload)
        else:
            print("refused: " + payload["reason"], file=sys.stderr)
        return EXIT_REFUSED
    if bool(args.script) == bool(args.base_url):
        print("error: pass exactly one of --script or --base-url", file=sys.stderr)
        return EXIT_USAGE
    if args.max_steps < 1 or args.max_observations < 1 or args.max_reflections < 0:
        print("error: --max-steps and --max-observations must be >= 1; "
              "--max-reflections must be >= 0", file=sys.stderr)
        return EXIT_USAGE
    if args.best_of_n < 1:
        print("error: --best-of-n must be >= 1", file=sys.stderr)
        return EXIT_USAGE
    if args.zoom_factor < 1.0:
        print("error: --zoom-factor must be >= 1.0", file=sys.stderr)
        return EXIT_USAGE
    if args.verify_file and args.verify_text:
        print("error: pass at most one of --verify-file or --verify-text", file=sys.stderr)
        return EXIT_USAGE
    if args.memory_write and not args.memory:
        print("error: --memory-write requires --memory", file=sys.stderr)
        return EXIT_USAGE
    task_verifier = None
    if args.verify_file:
        task_verifier = FileExistsVerifier(args.verify_file)
    elif args.verify_text:
        try:
            task_verifier = TextContainsVerifier(args.verify_text)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
    frame = None
    width, height = args.width, args.height
    if args.frame:
        try:
            frame = Path(args.frame).read_bytes()
            width, height = image_size(frame)
        except (OSError, ValueError) as exc:
            print(f"error: --frame: {exc}", file=sys.stderr)
            return EXIT_USAGE
    model = resolve_grounder_model(args.model)
    if args.script:
        try:
            replies = _load_script(args.script)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        transport = ScriptedTransport(replies)
    else:
        key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""
        transport = OpenAICompatibleTransport(
            args.base_url, model=model, api_key=key, max_tokens=args.max_tokens)

    if args.receipts:
        receipts_path = Path(args.receipts)
    else:
        receipts_path = Path(tempfile.mkdtemp(prefix="savvy-run-")) / "receipts.jsonl"
    receipts = ReceiptLog(receipts_path)
    zoom_policy = ZoomPolicy(zoom=args.zoom_factor) if args.zoom else None
    memory = None
    if args.memory:
        memory_path = Path(args.memory)
        try:
            memory = SessionMemory.load(memory_path) if memory_path.exists() else SessionMemory()
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
    loop = NativeLoop(
        receipts=receipts, transport=transport, model=model,
        observer=StaticObserver(width=width, height=height, frame=frame),
        mode="dry-run", max_steps=args.max_steps,
        max_observations=args.max_observations,
        max_reflections=args.max_reflections, approved=args.approve,
        events_path=args.events, best_of_n=args.best_of_n,
        zoom_policy=zoom_policy, task_verifier=task_verifier, memory=memory,
        memory_write=args.memory_write,
        preconditions=not args.no_preconditions)
    result = loop.run(args.instruction, trace_path=args.trace)
    payload = result.to_dict()
    if args.export_trajectories:
        payload["trajectories_path"] = export_trajectory(
            result, args.export_trajectories,
            secrets=known_secret_values(loop.vault))
    if args.memory and args.memory_write:
        payload["memory_path"] = args.memory
    if args.json:
        _print_json(payload)
    else:
        print(f"status={result.status} steps={len(result.steps)} receipts={result.receipts} "
              f"reflections={result.reflections} receipts_verified={result.receipts_verified}")
        if result.task_verified is not None:
            print(f"task_verified: {result.task_verified}")
        for step in result.steps:
            action = step.action.name if step.action else "-"
            print(f"  {step.index}. {action:<12} {step.status:<18} {step.reason[:80]}")
        if result.final_text:
            print(f"final: {result.final_text}")
        if result.reason:
            print(f"reason: {result.reason}")
        if result.trace_path:
            print(f"trace: {result.trace_path}")
        if args.events:
            print(f"events: {args.events}")
        if args.export_trajectories:
            print(f"trajectories: {args.export_trajectories}")
        print(f"receipts: {result.receipts_path}")
    if args.memory and args.memory_write:
        try:
            memory.save(args.memory)
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
    return EXIT_OK if result.status == "done" else EXIT_REFUSED


def cmd_trajectories(argv: list[str]) -> int:
    """Inspect a trajectory JSONL file written by `savvy run --export-trajectories`."""
    parser = argparse.ArgumentParser(
        prog="savvy trajectories",
        description="Inspect a trajectory JSONL file (state-action pairs).")
    sub = parser.add_subparsers(dest="command", required=True)
    p_show = sub.add_parser("show", help="validate and summarize one trajectory file")
    p_show.add_argument("path", help="trajectory JSONL path")
    p_show.add_argument("--json", action="store_true", help="print machine-readable output")
    args = parser.parse_args(argv)
    try:
        trajectory = load_trajectory(args.path)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if args.json:
        _print_json(trajectory.to_dict())
    else:
        print(f"trajectory_id: {trajectory.trajectory_id}")
        print(f"model: {trajectory.model}")
        print(f"status: {trajectory.status}")
        print(f"task_verified: {trajectory.task_verified}")
        print(f"steps: {len(trajectory.steps)}")
        for step in trajectory.steps:
            action = step.get("action") or {}
            print(f"  {step.get('step')}. {action.get('name', '-'):<12} {step.get('status', '')}")
    return EXIT_OK
