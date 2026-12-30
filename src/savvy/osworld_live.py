"""Live OSWorld provider: drive a real container/VM desktop through argv commands.

Implements the ``osworld.OsworldProvider`` reset/evaluate/execute seam over a
``docker``/``podman``/``ssh`` prefix with hash-only receipts; dry-run unless
``--live`` or ``SAVVY_LIVE=1``.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol, Sequence, runtime_checkable

from .os_input import Capability, InjectionFailed, LinuxInputAdapter, OsInputError
from .osworld import OsworldError, OsworldProvider, OsworldTask
from .receipts import ReceiptLog

LIVE_ENV = "SAVVY_LIVE"
TRANSPORTS = ("docker", "podman", "ssh")
DEFAULT_EVALUATOR_SCRIPT = "/tmp/osworld/evaluate.py"
DEFAULT_RESULT_PATH = "/tmp/osworld/result.txt"
MAX_TIMEOUT_S = 3600.0
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,127}$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,200}$")
_ALLOWED_ACTIONS = frozenset({
    "click", "doubleClick", "rightClick", "moveTo", "write", "typewrite",
    "press", "hotkey", "scroll",
})


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@runtime_checkable
class CommandRunner(Protocol):
    """Run one argv vector against the host; implementations never use a shell."""

    def run(self, argv: Sequence[str], *, timeout: float = 60.0) -> CommandResult: ...


class SubprocessCommandRunner:
    def run(self, argv: Sequence[str], *, timeout: float = 60.0) -> CommandResult:
        vector = list(argv)
        if not vector or not all(isinstance(part, str) and part for part in vector):
            raise OsworldError("argv must be a non-empty vector of non-empty strings",
                               "osworld_runner_invalid")
        try:
            proc = subprocess.run(vector, shell=False, capture_output=True, text=True,
                                  timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise OsworldError(f"{vector[0]} timed out", "osworld_runner_timeout") from exc
        except OSError as exc:
            raise OsworldError(f"{vector[0]} could not start: {exc}",
                               "osworld_runner_failed") from exc
        return CommandResult(int(proc.returncode), proc.stdout or "", proc.stderr or "")


def task_digest(task: OsworldTask) -> str:
    """SHA-256 over the canonical task payload (never the raw payload)."""
    payload = json.dumps(task.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class _RemoteArgvRunner:
    """``ArgvRunner`` for ``LinuxInputAdapter``: send every argv through the transport."""

    def __init__(self, invoke: Callable[[Sequence[str]], CommandResult]) -> None:
        self._invoke = invoke

    def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> int:
        result = self._invoke(list(argv))
        if result.returncode != 0:
            tail = (result.stderr or "").strip().replace("\n", " ")[:160]
            raise InjectionFailed(f"{argv[0]} exited {result.returncode}: {tail or 'no stderr'}")
        return int(result.returncode)


def _parse_action(action: str) -> tuple[str, list, dict]:
    """Parse one ``pyautogui.*`` call with literals only; fail closed on the rest."""
    if not isinstance(action, str) or not action.strip():
        raise OsworldError("action must be a non-empty string", "osworld_action_invalid")
    text = action.strip()
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError as exc:
        raise OsworldError("action is not a pyautogui call", "osworld_action_invalid") from exc
    if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute)
            or not isinstance(node.func.value, ast.Name)
            or node.func.value.id != "pyautogui"
            or node.func.attr not in _ALLOWED_ACTIONS
            or any(kw.arg is None for kw in node.keywords)):
        raise OsworldError(f"unsupported action {text[:80]!r}", "osworld_action_invalid")
    try:
        args = [ast.literal_eval(arg) for arg in node.args]
        kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords}
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError) as exc:
        raise OsworldError("action arguments must be literals",
                           "osworld_action_invalid") from exc
    return node.func.attr, args, kwargs


def _parse_score(text: str) -> float:
    raw = (text or "").strip()
    if not raw or len(raw) > 64:
        raise OsworldError("evaluator result is empty or too long", "osworld_evaluate_invalid")
    try:
        score = float(raw.splitlines()[0].strip())
    except (ValueError, IndexError) as exc:
        raise OsworldError("evaluator result is not a float",
                           "osworld_evaluate_invalid") from exc
    if not math.isfinite(score) or score < 0.0 or score > 1.0:
        raise OsworldError(f"evaluator score out of range: {score!r}",
                           "osworld_evaluate_invalid")
    return score


def _is_number(value) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(float(value)))


class LiveOsWorldProvider(OsworldProvider):
    """Reset/evaluate/execute seam against a real container/VM desktop."""

    def __init__(self, target: str, *, transport: str = "docker",
                 runner: CommandRunner | None = None, live: bool | None = None,
                 env: Mapping[str, str] | None = None, timeout: float = 60.0,
                 receipts: ReceiptLog | None = None,
                 reset_commands: Sequence[Sequence[str]] | None = None,
                 evaluator_script: str = DEFAULT_EVALUATOR_SCRIPT,
                 result_path: str = DEFAULT_RESULT_PATH,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not isinstance(target, str) or not _TARGET_RE.fullmatch(target):
            raise OsworldError(f"invalid target {target!r}", "osworld_target_invalid")
        if transport not in TRANSPORTS:
            raise OsworldError(f"transport must be one of {TRANSPORTS}",
                               "osworld_transport_invalid")
        if not _is_number(timeout) or not 0 < float(timeout) <= MAX_TIMEOUT_S:
            raise OsworldError(f"timeout must be in (0, {MAX_TIMEOUT_S}]",
                               "osworld_usage_invalid")
        for value in (evaluator_script, result_path):
            if (not isinstance(value, str) or not _PATH_RE.fullmatch(value)
                    or ".." in value.split("/")):
                raise OsworldError("paths must be absolute without '..'",
                                   "osworld_usage_invalid")
        commands = []
        for command in reset_commands or ():
            if (not isinstance(command, (list, tuple)) or not command
                    or not all(isinstance(part, str) and part for part in command)):
                raise OsworldError("reset commands must be argv lists of non-empty strings",
                                   "osworld_usage_invalid")
            commands.append(tuple(command))
        self.target, self.transport = target, transport
        self.runner = runner if runner is not None else SubprocessCommandRunner()
        self.live, self.env, self.timeout = live, env, float(timeout)
        self.receipts = receipts
        self.reset_commands = tuple(commands)
        self.evaluator_script, self.result_path = evaluator_script, result_path
        self._clock = clock
        self._input: LinuxInputAdapter | None = None
        self.task_digests: dict[str, str] = {}

    @property
    def live_enabled(self) -> bool:
        if self.live is not None:
            return bool(self.live)
        values = self.env if self.env is not None else os.environ
        return str(values.get(LIVE_ENV, "")).strip() == "1"

    def _require_live(self) -> None:
        if not self.live_enabled:
            raise OsworldError(
                "live OSWorld provider is disabled; pass --live or set SAVVY_LIVE=1",
                "osworld_live_disabled")

    def _digest(self, task: OsworldTask) -> str:
        digest = task_digest(task)
        self.task_digests[task.task_id] = digest
        return digest

    def _receipt(self, receipt_kind: str, digest: str, started: float, **fields) -> None:
        if self.receipts is not None:
            elapsed = max(0, int(round((self._clock() - started) * 1000)))
            self.receipts.append(receipt_kind,
                                 {"task_sha256": digest, "duration_ms": elapsed, **fields})

    def _wrap(self, argv: Sequence[str]) -> list[str]:
        tokens = list(argv)
        if self.transport == "ssh":
            remote = " ".join(shlex.quote(token) for token in tokens)
            return ["ssh", "-o", "BatchMode=yes", self.target, remote]
        return [self.transport, "exec", self.target, *tokens]

    def _invoke(self, argv: Sequence[str]) -> CommandResult:
        try:
            result = self.runner.run(list(argv), timeout=self.timeout)
        except OsworldError:
            raise
        except Exception as exc:
            raise OsworldError(f"runner failed: {exc}", "osworld_runner_failed") from exc
        if not isinstance(result, CommandResult):
            raise OsworldError("runner must return CommandResult", "osworld_runner_invalid")
        return result

    def reset_plan(self, task: OsworldTask) -> list[list[str]]:
        """Full argv vectors the reset step would run for ``task``."""
        if self.reset_commands:
            return [self._wrap(command) for command in self.reset_commands]
        inner: list[tuple[str, ...]] = []
        for entry in task.config:
            if not isinstance(entry, dict):
                continue
            params = entry.get("parameters")
            command = params.get("command") if isinstance(params, dict) else None
            if entry.get("type") == "execute" and isinstance(command, str) and command.strip():
                try:
                    inner.append(tuple(shlex.split(command)))
                except ValueError as exc:
                    raise OsworldError(f"bad reset cmd: {exc}", "osworld_reset_invalid") from exc
        if inner:
            return [self._wrap(command) for command in inner]
        if self.transport in ("docker", "podman"):
            return [[self.transport, "restart", self.target]]
        raise OsworldError("no ssh reset command configured", "osworld_reset_unconfigured")

    def evaluator_plan(self, task: OsworldTask) -> tuple[list[str], list[str]]:
        """(run evaluator, read result) argv vectors for ``task``."""
        script = task.evaluator.get("script") if task.evaluator else None
        if script is not None:
            if not isinstance(script, str) or not script.strip():
                raise OsworldError("evaluator script must be a non-empty string",
                                   "osworld_evaluate_invalid")
            try:
                base = shlex.split(script)
            except ValueError as exc:
                raise OsworldError(f"bad evaluator script: {exc}",
                                   "osworld_evaluate_invalid") from exc
        else:
            base = [self.evaluator_script]
        return self._wrap([*base, task.task_id]), self._wrap(["cat", self.result_path])

    def plan(self, task: OsworldTask) -> dict:
        """The argv plan a live run would execute for one task; runs nothing."""
        try:
            reset = self.reset_plan(task)
        except OsworldError as exc:
            reset = [["<unconfigured:%s>" % exc.code]]
        run_argv, read_argv = self.evaluator_plan(task)
        return {"target": self.target, "transport": self.transport, "live": self.live_enabled,
                "timeout_s": self.timeout, "reset": reset,
                "evaluate": [run_argv, read_argv], "execute": self._wrap(["xdotool", "<args>"])}

    def reset(self, task: OsworldTask) -> None:
        self._require_live()
        digest, started = self._digest(task), self._clock()
        commands: list[list[str]] = []
        exit_code = 0
        try:
            commands = self.reset_plan(task)
            for argv in commands:
                result = self._invoke(argv)
                exit_code = result.returncode
                if exit_code != 0:
                    break
        except OsworldError as exc:
            self._receipt("osworld.live.reset", digest, started, ok=False, exit_code=-1,
                          commands=len(commands), error_code=exc.code)
            raise
        ok = exit_code == 0
        self._receipt("osworld.live.reset", digest, started, ok=ok, exit_code=exit_code,
                      commands=len(commands))
        if not ok:
            raise OsworldError(f"reset command exited {exit_code}", "osworld_reset_failed")

    def evaluate(self, task: OsworldTask) -> float:
        self._require_live()
        digest, started = self._digest(task), self._clock()

        def failed(code: str, message: str, exit_code: int = -1) -> OsworldError:
            self._receipt("osworld.live.evaluate", digest, started, ok=False, passed=False,
                          exit_code=exit_code, error_code=code)
            return OsworldError(message, code)

        exit_code = -1
        try:
            run_argv, read_argv = self.evaluator_plan(task)
            result = self._invoke(run_argv)
            exit_code = result.returncode
            if exit_code != 0:
                raise failed("osworld_evaluate_failed",
                             f"evaluator exited {exit_code}", exit_code)
            read = self._invoke(read_argv)
            if read.returncode != 0:
                raise failed("osworld_evaluate_failed",
                             f"result read exited {read.returncode}", read.returncode)
            score = _parse_score(read.stdout)
        except OsworldError as exc:
            if exc.code == "osworld_evaluate_failed":
                raise
            raise failed(exc.code, str(exc), exit_code) from exc
        self._receipt("osworld.live.evaluate", digest, started, ok=True,
                      passed=score >= 1.0, score=score, exit_code=0)
        return score

    def execute(self, action: str, task: OsworldTask) -> None:
        self._require_live()
        digest, started = self._digest(task), self._clock()
        action_sha = hashlib.sha256(str(action).encode("utf-8", "replace")).hexdigest()
        try:
            name, args, kwargs = _parse_action(action)
            self._dispatch_input(name, args, kwargs)
        except OsworldError as exc:
            self._receipt("osworld.live.execute", digest, started, action_sha256=action_sha,
                          ok=False, error_code=exc.code)
            raise
        except OsInputError as exc:
            self._receipt("osworld.live.execute", digest, started, action_sha256=action_sha,
                          ok=False, error_code="osworld_execute_failed")
            raise OsworldError(f"remote input failed: {exc}",
                               "osworld_execute_failed") from exc
        self._receipt("osworld.live.execute", digest, started, action_sha256=action_sha,
                      ok=True, kind=name)

    def _input_adapter(self) -> LinuxInputAdapter:
        if self._input is None:
            capability = Capability("linux", True, "remote xdotool", backend="xdotool")
            remote = lambda argv: self._invoke(self._wrap(argv))  # noqa: E731
            self._input = LinuxInputAdapter(capability, runner=_RemoteArgvRunner(remote))
        return self._input

    def _dispatch_input(self, name: str, args: list, kwargs: dict) -> None:
        allowed = {"button"} if name in ("click", "doubleClick", "rightClick") else set()
        unknown = sorted(set(kwargs) - allowed)
        if unknown:
            raise OsworldError(f"{name}: unsupported keyword(s) {unknown}",
                               "osworld_action_invalid")
        adapter = self._input_adapter()

        def need(count: int) -> None:
            if len(args) != count:
                raise OsworldError(f"{name} takes {count} argument(s)",
                                   "osworld_action_invalid")

        def number(value, label) -> float:
            if not _is_number(value):
                raise OsworldError(f"{name}: {label} must be a finite number",
                                   "osworld_action_invalid")
            return float(value)

        if name in ("click", "doubleClick", "rightClick"):
            need(2)
            button = kwargs.get("button", "right" if name == "rightClick" else "left")
            if button not in ("left", "middle", "right"):
                raise OsworldError(f"unsupported button {button!r}", "osworld_action_invalid")
            x, y = number(args[0], "x"), number(args[1], "y")
            adapter.click(x, y, button=button)
            if name == "doubleClick":
                adapter.click(x, y, button=button)
        elif name == "moveTo":
            need(2)
            adapter.move(number(args[0], "x"), number(args[1], "y"))
        elif name in ("write", "typewrite"):
            need(1)
            if not isinstance(args[0], str) or not args[0]:
                raise OsworldError(f"{name}: text must be a non-empty string",
                                   "osworld_action_invalid")
            adapter.type_text(args[0])
        elif name == "press":
            need(1)
            if not isinstance(args[0], str) or not args[0].strip():
                raise OsworldError("press: key must be a non-empty string",
                                   "osworld_action_invalid")
            adapter.key(args[0])
        elif name == "hotkey":
            if not args or not all(isinstance(a, str) and a.strip() for a in args):
                raise OsworldError("hotkey: keys must be non-empty strings",
                                   "osworld_action_invalid")
            adapter.key("+".join(args))
        elif name == "scroll":
            need(1)
            adapter.scroll(0, -int(number(args[0], "amount")))
        else:
            raise OsworldError(f"unsupported action {name}", "osworld_action_invalid")
