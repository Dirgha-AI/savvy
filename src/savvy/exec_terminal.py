"""Terminal executor (ladder rung 1, "generated script/CLI"): the safest way
to run a command. argv lists only (never a shell), an explicit binary
allowlist, the gate classifies before anything spawns, an allowlisted env with
PYTHONPATH stripped, a bounded timeout, and every result recorded.

The model proposes; the gate disposes; the runner executes only what both
allowed. ``shell_quote`` is for display and receipts only - argv is never
built from a string.
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from typing import Protocol

from .gate import Action, GateDecision, Risk

TIMEOUT_EXIT = 124
CONFIRM_EXIT = 125
BLOCKED_EXIT = 126
FAIL_EXIT = 1

DEFAULT_ALLOW = (
    "python", "python3", "node", "npm", "npx", "cargo", "git", "rg", "dirgha",
)
DEFAULT_ENV_ALLOWLIST = (
    "PATH", "HOME", "USERPROFILE", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC",
)


@dataclass
class TermResult:
    ok: bool
    argv: list[str]
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int


class Runner(Protocol):
    def run(self, argv: list[str], timeout_s: int, env: dict[str, str]) -> tuple[int, str, str]:
        ...


class Gate(Protocol):
    def classify(self, action: Action) -> tuple[Risk, GateDecision, str]:
        ...


class SubprocessRunner:
    """Real runner: argv list only, no shell, caller-supplied env, never raises."""

    def run(self, argv: list[str], timeout_s: int, env: dict[str, str]) -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                argv,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return TIMEOUT_EXIT, "", "timeout"
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, "", str(exc)
        return proc.returncode, proc.stdout or "", proc.stderr or ""


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


class TerminalExecutor:
    """Policy-gated, bounded, argv-only terminal execution with an audit trail.

    Rejects (ValueError) argv that is empty, contains a NUL byte, has a
    non-string entry, or starts with a binary outside ``allow``. Gate BLOCK (or
    any unknown/failed gate outcome) returns exit 126 without running; CONFIRM
    returns exit 125 unless ``confirm=True``. Every returned result is kept in
    ``history``.
    """

    def __init__(
        self,
        runner: Runner | None = None,
        gate: Gate | None = None,
        allow: tuple[str, ...] = DEFAULT_ALLOW,
        timeout_s: int = 120,
        env_allowlist: tuple[str, ...] = DEFAULT_ENV_ALLOWLIST,
    ):
        self.runner: Runner = runner if runner is not None else SubprocessRunner()
        self.gate = gate
        self.allow = tuple(allow)
        self.timeout_s = timeout_s
        self.env_allowlist = tuple(env_allowlist)
        self.history: list[TermResult] = []

    def run(self, argv: list[str], confirm: bool = False) -> TermResult:
        args = self._validate(argv)
        gated = self._gate_check(args, confirm)
        if gated is not None:
            return self._record(gated)
        started = time.monotonic()
        try:
            exit_code, stdout, stderr = self.runner.run(list(args), self.timeout_s, self._env())
        except Exception as exc:  # fail closed: a broken runner must never escape
            return self._record(TermResult(
                ok=False, argv=list(args), stdout="", stderr=str(exc),
                exit_code=FAIL_EXIT, duration_ms=_elapsed_ms(started),
            ))
        return self._record(TermResult(
            ok=exit_code == 0, argv=list(args), stdout=stdout, stderr=stderr,
            exit_code=exit_code, duration_ms=_elapsed_ms(started),
        ))

    def last(self) -> TermResult | None:
        return self.history[-1] if self.history else None

    def _validate(self, argv: list[str]) -> list[str]:
        args = list(argv)
        if not args:
            raise ValueError("empty argv")
        for arg in args:
            if not isinstance(arg, str):
                raise ValueError(f"argv entries must be strings, got {arg!r}")
            if "\x00" in arg:
                raise ValueError(f"NUL byte in argv entry {arg!r}")
        if args[0] not in self.allow:
            raise ValueError(f"binary not allowlisted: {args[0]!r}")
        return args

    def _gate_check(self, argv: list[str], confirm: bool) -> TermResult | None:
        if self.gate is None:
            return None
        try:
            _risk, decision, reason = self.gate.classify(
                Action(kind="script", text=" ".join(argv))
            )
        except Exception as exc:  # a failing gate blocks, never allows
            return self._blocked(argv, f"blocked by gate: {exc}")
        if decision == GateDecision.ALLOW:
            return None
        if decision == GateDecision.CONFIRM:
            if confirm:
                return None
            return TermResult(
                ok=False, argv=list(argv), stdout="", stderr="confirmation required",
                exit_code=CONFIRM_EXIT, duration_ms=0,
            )
        # BLOCK, and anything unrecognized, fails closed.
        return self._blocked(argv, f"blocked by gate: {reason}")

    @staticmethod
    def _blocked(argv: list[str], stderr: str) -> TermResult:
        return TermResult(
            ok=False, argv=list(argv), stdout="", stderr=stderr,
            exit_code=BLOCKED_EXIT, duration_ms=0,
        )

    def _env(self) -> dict[str, str]:
        env = {key: os.environ[key] for key in self.env_allowlist if key in os.environ}
        env.pop("PYTHONPATH", None)  # explicit: import path overrides never leak
        return env

    def _record(self, result: TermResult) -> TermResult:
        self.history.append(result)
        return result


_SAFE_SHELL_CHARS = frozenset("@%_+=:,./-")


def shell_quote(s: str) -> str:
    """POSIX single-quote a string for display (receipts, logs, prompts).

    Never used to build the argv this module executes - argv is always a list.
    """
    if s and all(c.isalnum() or c in _SAFE_SHELL_CHARS for c in s):
        return s
    return "'" + s.replace("'", "'\\''") + "'"
