"""CLI-Hub executor (CLI-Anything rung, Apache-2.0): a generated CLI is a
device. Commands run as argv lists (never through a shell) with a sanitized
env, every result is recorded, and installed harness entry points can be
discovered from a site-packages root.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .devices import cli_hub_command

HARNESS_PREFIX = "cli-anything-"
MAX_DISCOVERED = 500
TIMEOUT_EXIT = 124
# Fail closed on shell metacharacters in launch extras; covers the listed
# ``;``, ``|``, ``&&``, ``$(`` and backtick forms.
_SHELL_METACHARS = (";", "|", "&", "$", "`", "\n", "\r")


@dataclass(frozen=True)
class CliResult:
    ok: bool
    command: str
    stdout: str
    stderr: str
    exit_code: int


class Runner(Protocol):
    def run(self, argv: list[str], timeout_s: int) -> tuple[int, str, str]:
        ...


class SubprocessRunner:
    """Real runner: argv list only, no shell, sanitized env, never raises."""

    def run(self, argv: list[str], timeout_s: int) -> tuple[int, str, str]:
        env = {key: value for key, value in os.environ.items()
               if key not in ("PYTHONPATH", "PYTHONHOME")}
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                shell=False,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return TIMEOUT_EXIT, "", "timeout"
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, "", str(exc)
        return proc.returncode, proc.stdout or "", proc.stderr or ""


def _validate_extra(args: list[str]) -> None:
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError(f"unsafe launch arg {arg!r}")
        if any(token in arg for token in _SHELL_METACHARS):
            raise ValueError(f"unsafe launch arg {arg!r}")


class CliHubExecutor:
    """Runs cli-hub install/launch/info through a Runner and records results."""

    def __init__(self, runner: Runner | None = None):
        self.runner: Runner = runner if runner is not None else SubprocessRunner()
        self.history: list[CliResult] = []

    def _run(self, verb: str, name: str, extra: list[str] | None = None,
             timeout_s: int = 120) -> CliResult:
        argv = cli_hub_command(verb, name).split(" ")
        if extra:
            _validate_extra(extra)
            argv.extend(extra)
        exit_code, stdout, stderr = self.runner.run(argv, timeout_s)
        result = CliResult(
            ok=exit_code == 0,
            command=" ".join(argv),
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
        )
        self.history.append(result)
        return result

    def install(self, name: str, timeout_s: int = 600) -> CliResult:
        return self._run("install", name, timeout_s=timeout_s)

    def launch(self, name: str, args: list[str], timeout_s: int = 120) -> CliResult:
        return self._run("launch", name, extra=args, timeout_s=timeout_s)

    def info(self, name: str, timeout_s: int = 30) -> CliResult:
        return self._run("info", name, timeout_s=timeout_s)

    def last(self) -> CliResult | None:
        return self.history[-1] if self.history else None


def discover(root: Path) -> list[str]:
    """Sorted unique ``cli-anything-*`` console scripts installed under root."""
    root = Path(root)
    if not root.is_dir():
        return []
    names: set[str] = set()
    for dist_info in sorted(root.rglob("*.dist-info")):
        entry = dist_info / "entry_points.txt"
        try:
            text = entry.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        section = ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip()
                continue
            if section != "console_scripts" or "=" not in stripped:
                continue
            executable = stripped.split("=", 1)[0].strip()
            if executable.startswith(HARNESS_PREFIX) and len(executable) > len(HARNESS_PREFIX):
                names.add(executable)
    return sorted(names)[:MAX_DISCOVERED]
