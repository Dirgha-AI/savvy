"""``savvy task`` CLI: task lifecycle, operator controls and a local API server.

Verbs: ``start|status|pause|resume|stop|inject|respond|events|screenshots``
plus explicit extensions ``action`` (submit one gated action), ``approve``
(mint a host approval id) and ``serve`` (run the loopback HTTP/SSE server).

Transport rule: when a local task server is discovered (``--url``,
``SAVVY_TASK_URL`` or a reachable ``<state-dir>/server.json``), verbs call the
authenticated HTTP API; otherwise they run the in-process :class:`TaskService`
over the same state directory. Discovery only falls back to in-process when
the server is unreachable; an auth failure never falls back.

All successful output is JSON on stdout. Errors print a JSON object
``{"error": ..., "code": ...}`` on stderr with a clear exit code:

* ``0`` success
* ``1`` task operation refused/failed (invalid transition, approval required
  or denied, unsupported capability, not found, invalid input)
* ``2`` argparse usage error / unknown verb
* ``3`` auth, token-file, server-discovery or transport error
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

from .gate import Action as GateAction
from .gate import GateDecision, Risk, classify
from .onboarding import default_home
from .task_http import (
    AuthError,
    TaskHttpClient,
    TaskServer,
    TokenFileError,
    TransportError,
    write_token_file,
)
from .task_service import (
    ApprovalRequired,
    InvalidAction,
    TaskError,
    TaskService,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_AUTH = 3


class _LocalTaskClient:
    """Adapter giving :class:`TaskService` the same calls as TaskHttpClient."""

    is_local = True

    def __init__(self, service: TaskService) -> None:
        self.service = service

    def start(self, goal: str = "", *, task_id: str | None = None,
              steps: Any = None, wait: bool = False) -> dict[str, Any]:
        return self.service.start_task(goal, task_id=task_id, steps=steps, wait=wait)

    def status(self, task_id: str | None = None) -> dict[str, Any]:
        return self.service.status(task_id)

    def pause(self, task_id: str | None = None) -> dict[str, Any]:
        return self.service.pause(task_id)

    def resume(self, task_id: str | None = None) -> dict[str, Any]:
        return self.service.resume(task_id)

    def stop(self, task_id: str | None = None) -> dict[str, Any]:
        return self.service.stop(task_id)

    def inject(self, message: str, task_id: str | None = None) -> dict[str, Any]:
        return self.service.inject(task_id, message)

    def respond(self, message: str, *, task_id: str | None = None,
                request_id: str | None = None) -> dict[str, Any]:
        return self.service.respond(task_id, request_id, message)

    def events(self, task_id: str | None = None, *, after: int | None = None,
               limit: int | None = None) -> dict[str, Any]:
        return self.service.events(task_id, after=after, limit=limit)

    def screenshots(self, task_id: str | None = None) -> dict[str, Any]:
        return self.service.screenshots(task_id)

    def capture_screenshot(self, task_id: str | None = None, *,
                           name: str = "screenshot") -> dict[str, Any]:
        return self.service.capture_screenshot(task_id, name=name)

    def submit_action(self, action: Mapping[str, Any], *,
                      task_id: str | None = None,
                      approval_id: str | None = None) -> dict[str, Any]:
        return self.service.submit_action(task_id, action, approval_id=approval_id)

    def issue_approval(self, action: Mapping[str, Any], *,
                       task_id: str | None = None,
                       source: str = "human") -> dict[str, Any]:
        return self.service.issue_approval(action, task_id=task_id, source=source)

    def decide_approval(self, approval_id: str, decision: str, *,
                        action: Mapping[str, Any] | None = None,
                        task_id: str | None = None,
                        actor: str = "human") -> dict[str, Any]:
        return self.service.decide_approval(
            approval_id, decision, action_payload=action,
            actor=actor, task_id=task_id,
        )


def _state_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "state_dir", None) or os.environ.get("SAVVY_TASK_STATE_DIR")
    if raw:
        return Path(raw)
    return default_home() / "task"


def _token_file(args: argparse.Namespace, state_dir: Path) -> Path:
    raw = getattr(args, "token_file", None)
    return Path(raw) if raw else state_dir / "token"


def _server_reachable(url: str, timeout: float = 0.3) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((parts.hostname, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_discovery(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise TaskError(f"invalid server discovery file {path}") from None
    url = data.get("url") if isinstance(data, dict) else None
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise TaskError(f"invalid server discovery file {path}")
    return url


def _resolve_client(args: argparse.Namespace, adapter_kind: str | None = None,
                    *, live_capture: bool = False):
    state_dir = _state_dir(args)
    token_file = _token_file(args, state_dir)
    timeout = float(getattr(args, "timeout", 10.0) or 10.0)
    explicit_url = getattr(args, "url", None) or os.environ.get("SAVVY_TASK_URL")
    remote = None
    if explicit_url:
        remote = TaskHttpClient(explicit_url, token_file, timeout=timeout)
    else:
        discovered = _read_discovery(state_dir / "server.json")
        if discovered and _server_reachable(discovered):
            remote = TaskHttpClient(discovered, token_file, timeout=timeout)
    if remote is not None:
        if adapter_kind not in (None, "dry-run"):
            # The server owns its adapter; selecting one per request would
            # bypass its configured safety stack.
            raise InvalidAction(
                "adapter selection is only available in in-process mode"
            )
        return remote, state_dir
    # In-process CLI invocations are short-lived, one-verb clients sharing the
    # state directory. They keep the persisted state as-is (no crash-recovery
    # transition) so the documented CLI contract is unchanged; the long-lived
    # `savvy task serve` process and TaskService startup reload non-terminal
    # tasks as paused.
    return _LocalTaskClient(
        TaskService(
            state_dir,
            recover_on_start=False,
            adapter_kind=adapter_kind or "dry-run",
            live_capture=live_capture,
        )
    ), state_dir


def _require_actuator_approval(action: Mapping[str, Any],
                               approval_id: str | None) -> None:
    """The live actuator refuses an unapproved write before dispatch."""
    inner = action.get("action") if isinstance(action.get("action"), Mapping) else action
    kind = inner.get("kind")
    text = inner.get("text", "")
    target = inner.get("target", "")
    if not isinstance(kind, str) or not isinstance(text, str) \
            or not isinstance(target, str):
        return  # the service validates and fails closed
    risk, decision, _reason = classify(GateAction(kind, text, target))
    if decision is GateDecision.BLOCK:
        return  # the gate block is the clearer error
    embedded = action.get("approval_id")
    if (decision is GateDecision.CONFIRM or risk is not Risk.READ) \
            and not (approval_id or embedded):
        raise ApprovalRequired(
            "approval id required for mutating action with the actuator adapter"
        )


def _load_steps(path: str) -> Any:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskError(f"cannot read steps file: {type(exc).__name__}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise TaskError("steps file is not valid JSON") from None
    if isinstance(data, dict):
        if "steps" not in data:
            raise TaskError("steps file object must contain 'steps'")
        return data["steps"]
    return data


def _load_action(json_text: str | None, action_file: str | None) -> Mapping[str, Any]:
    if json_text is None and action_file is None:
        raise TaskError("--json or --action-file is required")
    if json_text is not None and action_file is not None:
        raise TaskError("pass only one of --json and --action-file")
    if action_file is not None:
        try:
            json_text = Path(action_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise TaskError(f"cannot read action file: {type(exc).__name__}") from None
    try:
        data = json.loads(json_text or "")
    except ValueError:
        raise TaskError("action is not valid JSON") from None
    if not isinstance(data, dict):
        raise TaskError("action must be a JSON object")
    return data


def _pick_message(args: argparse.Namespace) -> str:
    positional = getattr(args, "message", None)
    option = getattr(args, "message_text", None)
    if positional is not None and option is not None:
        raise TaskError("pass the message either positionally or with --message, not both")
    message = option if option is not None else positional
    if not isinstance(message, str) or not message.strip():
        raise TaskError("a non-empty message is required")
    return message


def _wait_http(client, task_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        status = client.status(task_id)
        if status.get("state") in ("stopped", "failed", "completed"):
            return status
        if time.monotonic() >= deadline:
            return status
        time.sleep(0.05)


# -- subcommands ------------------------------------------------------------

def _cmd_start(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    steps = _load_steps(args.steps_file) if args.steps_file else None
    if isinstance(client, _LocalTaskClient):
        # Without a server there is no long-lived worker: run queued steps
        # before this process exits.
        result = client.start(args.goal, task_id=args.task_id, steps=steps,
                              wait=True)
    else:
        result = client.start(args.goal, task_id=args.task_id, steps=steps)
        if args.wait and result.get("task_id"):
            result = _wait_http(client, result["task_id"])
    print(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_status(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    print(json.dumps(client.status(args.task_id), indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_pause(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    print(json.dumps(client.pause(args.task_id), indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_resume(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    print(json.dumps(client.resume(args.task_id), indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_stop(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    print(json.dumps(client.stop(args.task_id), indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_inject(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    message = _pick_message(args)
    print(json.dumps(client.inject(message, task_id=args.task_id),
                     indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_respond(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    message = _pick_message(args)
    result = client.respond(message, task_id=args.task_id,
                            request_id=args.request_id)
    print(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_events(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    result = client.events(args.task_id, after=args.after, limit=args.limit)
    print(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_OK


def _live_capture_requested(args: argparse.Namespace) -> bool:
    return (
        bool(getattr(args, "live", False))
        or os.environ.get("SAVVY_MODE", "").strip().lower() == "live"
        or os.environ.get("SAVVY_LIVE", "").strip() == "1"
    )


def _cmd_screenshots(args: argparse.Namespace) -> int:
    live = _live_capture_requested(args) if args.capture else False
    client, _ = _resolve_client(args, live_capture=live)
    if args.capture:
        result = client.capture_screenshot(args.task_id, name=args.name)
        if getattr(args, "include_base64", False):
            artifact = result.get("artifact_path") or result.get("path")
            if isinstance(artifact, str) and artifact and Path(artifact).is_file():
                result = dict(result)
                result["data_base64"] = base64.b64encode(
                    Path(artifact).read_bytes()
                ).decode("ascii")
    else:
        result = client.screenshots(args.task_id)
    print(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_OK


def _cmd_action(args: argparse.Namespace) -> int:
    adapter = getattr(args, "adapter", "dry-run") or "dry-run"
    client, _ = _resolve_client(args, adapter_kind=adapter)
    action = _load_action(args.json, args.action_file)
    if adapter == "actuator":
        _require_actuator_approval(action, args.approval_id)
    result = client.submit_action(
        action, task_id=args.task_id, approval_id=args.approval_id
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    status = result.get("status")
    return EXIT_OK if status in ("executed", "dry_run") else EXIT_ERROR


def _cmd_approve(args: argparse.Namespace) -> int:
    client, _ = _resolve_client(args)
    approval_id = getattr(args, "approval_id", None)
    decision = getattr(args, "decision", None)
    if approval_id is not None or decision is not None:
        if approval_id is None:
            raise TaskError("--approval-id is required when --decision is given")
        action = None
        if args.json is not None or args.action_file is not None:
            action = _load_action(args.json, args.action_file)
        result = client.decide_approval(
            approval_id,
            decision or "approved",
            action=action,
            task_id=args.task_id,
            actor=getattr(args, "actor", None) or "human",
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK
    action = _load_action(args.json, args.action_file)
    result = client.issue_approval(action, task_id=args.task_id, source=args.source)
    print(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_OK


def _write_discovery(state_dir: Path, payload: dict[str, Any]) -> Path:
    path = state_dir / "server.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = state_dir / f".server.json.{os.getpid()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _cmd_serve(args: argparse.Namespace) -> int:
    state_dir = _state_dir(args)
    token_file = _token_file(args, state_dir)
    if args.init_token:
        if not token_file.exists():
            write_token_file(token_file)
    service = TaskService(state_dir)
    server = TaskServer(service, token_file, host=args.host, port=args.port)
    server.start()
    info = {
        "url": server.url,
        "host": server.host,
        "port": server.port,
        "pid": os.getpid(),
        "state_dir": str(state_dir),
    }
    discovery = _write_discovery(state_dir, info)
    print(json.dumps(info, sort_keys=True), flush=True)
    stop_requested = {"flag": False}

    def _handle_signal(signum, frame):
        stop_requested["flag"] = True

    previous = {}
    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            try:
                previous[name] = signal.signal(getattr(signal, name), _handle_signal)
            except (ValueError, OSError):
                pass
    try:
        while not stop_requested["flag"]:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            discovery.unlink()
        except OSError:
            pass
        server.stop()
        for name, handler in previous.items():
            try:
                signal.signal(getattr(signal, name), handler)
            except (ValueError, OSError):
                pass
    return EXIT_OK


def _add_common(parser: argparse.ArgumentParser, *,
                suppress: bool) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--state-dir", default=default,
                        help="task state directory (default: $SAVVY_TASK_STATE_DIR or $SAVVY_HOME/task)")
    parser.add_argument("--url", default=default,
                        help="local task server URL (default: discover or in-process)")
    parser.add_argument("--token-file", default=default,
                        help="0600 bearer token file (default: <state-dir>/token)")
    parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS if suppress else 10.0,
                        help="HTTP timeout in seconds")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="savvy task",
        description="Computer-use task surface: lifecycle, operator controls, "
                    "screenshots and a loopback HTTP/SSE API.",
    )
    _add_common(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, help_text: str, *,
            json_output: bool = True) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text)
        _add_common(child, suppress=True)
        if json_output:
            child.add_argument("--json", action="store_true", dest="json_output",
                               help="print the result as JSON (the default for task verbs)")
        child.set_defaults(func=func)
        return child

    p = add("start", _cmd_start, "start a task (pending -> running)")
    p.add_argument("--goal", default="", help="task goal text")
    p.add_argument("--task-id", default=None, help="explicit task id")
    p.add_argument("--steps-file", default=None,
                   help="JSON list of actions to run in order")
    p.add_argument("--wait", action="store_true",
                   help="wait for queued steps to finish (in-process runs synchronously)")

    p = add("status", _cmd_status, "show task state and counters")
    p.add_argument("--task-id", default=None)

    p = add("pause", _cmd_pause, "pause a running task")
    p.add_argument("--task-id", default=None)

    p = add("resume", _cmd_resume, "resume a paused task")
    p.add_argument("--task-id", default=None)

    p = add("stop", _cmd_stop, "cancel a pending/running/paused task")
    p.add_argument("--task-id", default=None)

    p = add("inject", _cmd_inject, "inject an operator message into a live task")
    p.add_argument("message", nargs="?", default=None)
    p.add_argument("--message", dest="message_text", default=None)
    p.add_argument("--task-id", default=None)

    p = add("respond", _cmd_respond, "answer a pending input request")
    p.add_argument("message", nargs="?", default=None)
    p.add_argument("--message", dest="message_text", default=None)
    p.add_argument("--request-id", default=None)
    p.add_argument("--task-id", default=None)

    p = add("events", _cmd_events, "list task events (monotonic per-task seq)")
    p.add_argument("--task-id", default=None)
    p.add_argument("--after", type=int, default=None)
    p.add_argument("--limit", type=int, default=None)

    p = add("screenshots", _cmd_screenshots, "list screenshots or capture one")
    p.add_argument("--task-id", default=None)
    p.add_argument("--capture", action="store_true",
                   help="capture a screenshot through the configured adapter")
    p.add_argument("--live", action="store_true",
                   help="enable live OS screen capture for this invocation")
    p.add_argument("--include-base64", action="store_true",
                   help="embed PNG bytes as data_base64 in the JSON reply (receipt stays hash-only)")
    p.add_argument("--name", default="screenshot")

    p = add("action", _cmd_action, "submit one gated action to a running task",
            json_output=False)
    p.add_argument("--task-id", default=None)
    p.add_argument("--json", default=None, help='action JSON, e.g. {"kind":"observe"}')
    p.add_argument("--action-file", default=None)
    p.add_argument("--approval-id", default=None)
    p.add_argument("--adapter", choices=("dry-run", "actuator"), default="dry-run",
                   help="action adapter (default: dry-run; actuator dispatches "
                        "through the live ladder and needs an approval id for writes)")

    p = add("approve", _cmd_approve, "issue a host approval id for one action",
            json_output=False)
    p.add_argument("--task-id", default=None)
    p.add_argument("--json", default=None)
    p.add_argument("--action-file", default=None)
    p.add_argument("--source", default="human")
    p.add_argument("--approval-id", default=None,
                   help="explicit approval id (idempotent decision replay)")
    p.add_argument("--decision", default=None, choices=("approved", "denied"),
                   help="record an explicit decision for --approval-id")
    p.add_argument("--actor", default=None, help="actor recorded for --decision")

    p = add("serve", _cmd_serve, "run the loopback HTTP/SSE task server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--init-token", action="store_true",
                   help="create the 0600 token file if it does not exist")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (TokenFileError, AuthError, TransportError) as exc:
        print(json.dumps({"error": str(exc), "code": getattr(exc, "code", type(exc).__name__)},
                         sort_keys=True), file=sys.stderr)
        return EXIT_AUTH
    except TaskError as exc:
        print(json.dumps({"error": str(exc), "code": getattr(exc, "code", "task_error")},
                         sort_keys=True), file=sys.stderr)
        return EXIT_ERROR
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}",
                          "code": "invalid_request"}, sort_keys=True), file=sys.stderr)
        return EXIT_ERROR
