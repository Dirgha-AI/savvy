"""Conformance runner for Dirgha Science style tasks.

A task is a directory holding ``task.md``, ``spec.json`` (metric, direction,
budgets), a sealed ``evaluate.py``, a baseline ``program_0/`` and a negative
control ``broken_program/``.  A task is *conformant* when the baseline runs and
scores while the broken control fails or scores strictly worse (respecting the
spec direction).  A task that fails conformance is not run.

Programs only ever execute inside a temporary copy of the task; the evaluator
runs as a subprocess (never through a shell) with a minimal allowlisted
environment: only ``PATH``, ``SYSTEMROOT``, ``COMSPEC``, ``TEMP``, ``TMP``,
``USERPROFILE``, ``HOME`` (when set) plus ``PYTHONDONTWRITEBYTECODE``.  API keys,
tokens, ``PYTHONPATH``/``PYTHONHOME`` and everything else are dropped.  This is
not an OS sandbox: task directories are trusted input and their code still runs
with the user's filesystem access.  Stdlib only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REQUIRED_FILES = ("task.md", "spec.json", "evaluate.py")
REQUIRED_DIRS = ("program_0", "broken_program")
TIMEOUT_TAIL = "timeout"
# The only host variables the evaluator child may inherit (plus
# PYTHONDONTWRITEBYTECODE, set below). Everything else - API keys, tokens,
# PYTHONPATH/PYTHONHOME - is dropped at the boundary.
CHILD_ENV_ALLOWLIST = ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "USERPROFILE", "HOME")

CONFORMANT = "conformant"
NONCONFORMANT = "nonconformant"
ERROR = "error"


@dataclass
class TaskResult:
    """Outcome of checking one conformance task."""

    name: str
    baseline_ok: bool = False
    broken_ok: bool = False
    baseline_score: float | None = None
    broken_score: float | None = None
    status: str = ERROR
    detail: str = ""

    @property
    def counts_toward_exit(self) -> bool:
        return self.status in (NONCONFORMANT, ERROR)


def load_task(path) -> dict:
    """Validate a task directory and return its parsed description.

    Raises ``FileNotFoundError`` when the directory or any required file or
    subdirectory is missing, and ``ValueError`` when ``spec.json`` is not a
    usable object.
    """
    task_dir = Path(path)
    if not task_dir.is_dir():
        raise FileNotFoundError(f"task directory not found: {task_dir}")
    missing = [name for name in REQUIRED_FILES if not (task_dir / name).is_file()]
    missing += [name for name in REQUIRED_DIRS if not (task_dir / name).is_dir()]
    if missing:
        raise FileNotFoundError(f"{task_dir.name or task_dir}: missing {', '.join(missing)}")
    try:
        spec = json.loads((task_dir / "spec.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{task_dir.name}: invalid spec.json: {exc}") from exc
    if not isinstance(spec, dict):
        raise ValueError(f"{task_dir.name}: spec.json must be a JSON object")
    direction = str(spec.get("direction", "maximize")).strip().lower()
    if direction not in ("maximize", "minimize"):
        raise ValueError(f"{task_dir.name}: unknown direction {direction!r} in spec.json")
    return {
        "name": task_dir.name,
        "path": task_dir,
        "spec": spec,
        "direction": direction,
        "metric": spec.get("metric", "score"),
    }


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def _parse_last_line(text: str) -> tuple[bool | None, float | None]:
    """Parse the last line as ``{"score", "passed"}``, a bare number, or a float."""
    line = _last_line(text)
    if not line:
        return None, None
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        score = value.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return None, None
        passed = value.get("passed")
        return (passed if isinstance(passed, bool) else None), float(score)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None, float(value)
    try:
        return None, float(line)
    except ValueError:
        return None, None


def _tail(stdout: str, stderr: str, limit: int = 800) -> str:
    parts = [part.strip() for part in (stdout, stderr) if part and part.strip()]
    return "\n".join(parts)[-limit:]


def run_program(task_dir, program_dir, timeout_s: float = 300) -> tuple[bool, float | None, str]:
    """Run ``evaluate.py`` against one program inside a temp copy of the task.

    Returns ``(ok, score, tail)`` where ``ok`` means the evaluator reported a
    passing program, ``score`` is the parsed metric (or ``None``), and ``tail``
    is the tail of the evaluator output (``"timeout"`` when it ran too long).
    """
    task_dir = Path(task_dir)
    program_dir = Path(program_dir)
    if not task_dir.is_dir():
        return False, None, f"task directory not found: {task_dir}"
    if not program_dir.is_dir():
        return False, None, f"program directory not found: {program_dir}"

    temp_root = Path(tempfile.mkdtemp(prefix="savvy-conformance-"))
    try:
        work = temp_root / (task_dir.name or "task")
        shutil.copytree(task_dir, work)
        target = work / program_dir.name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(program_dir, target)

        env = {key: os.environ[key] for key in CHILD_ENV_ALLOWLIST if key in os.environ}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            proc = subprocess.run(
                [sys.executable, "evaluate.py", program_dir.name],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return False, None, TIMEOUT_TAIL
        except OSError as exc:
            return False, None, f"could not run evaluate.py: {exc}"

        stdout, stderr = proc.stdout or "", proc.stderr or ""
        passed, score = _parse_last_line(stdout)
        if passed is None and score is None:
            passed, score = _parse_last_line(stderr)
        if passed is not None:
            ok = passed and proc.returncode == 0
        else:
            ok = proc.returncode == 0 and score is not None
        return ok, score, _tail(stdout, stderr)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def _fmt_score(score: float | None) -> str:
    return "-" if score is None else f"{score:g}"


def check(path, timeout_s: float = 300) -> TaskResult:
    """Check one task for conformance and return a :class:`TaskResult`."""
    try:
        task = load_task(path)
    except (OSError, ValueError) as exc:
        return TaskResult(name=Path(path).name or str(path), status=ERROR, detail=str(exc))

    task_dir, direction = task["path"], task["direction"]
    base_ok, base_score, base_tail = run_program(task_dir, task_dir / "program_0", timeout_s)
    broken_ok, broken_score, broken_tail = run_program(task_dir, task_dir / "broken_program", timeout_s)
    result = TaskResult(
        name=task["name"],
        baseline_ok=base_ok,
        broken_ok=broken_ok,
        baseline_score=base_score,
        broken_score=broken_score,
    )

    if base_tail == TIMEOUT_TAIL or broken_tail == TIMEOUT_TAIL:
        which = "baseline" if base_tail == TIMEOUT_TAIL else "broken control"
        result.status = ERROR
        result.detail = f"{which} timed out after {timeout_s:g}s"
    elif base_score is None:
        result.status = ERROR
        result.detail = f"baseline produced no score: {base_tail}"
    elif not base_ok:
        result.status = NONCONFORMANT
        result.detail = f"baseline did not pass (score {_fmt_score(base_score)})"
    elif broken_ok:
        result.status = NONCONFORMANT
        result.detail = f"broken control passed (score {_fmt_score(broken_score)})"
    elif broken_score is None:
        result.status = ERROR
        result.detail = f"broken control produced no score: {broken_tail}"
    else:
        worse = (broken_score < base_score if direction == "maximize"
                 else broken_score > base_score)
        if worse:
            result.status = CONFORMANT
            result.detail = (f"{direction}: baseline {_fmt_score(base_score)} "
                             f"vs broken {_fmt_score(broken_score)}")
        else:
            result.status = NONCONFORMANT
            result.detail = (f"broken control {_fmt_score(broken_score)} not worse than "
                             f"baseline {_fmt_score(base_score)} ({direction})")
    return result


def main(argv=None) -> int:
    """CLI: check one or more task dirs; exit code = nonconformant + error tasks."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print("usage: savvy conformance TASK_DIR [TASK_DIR ...]")
        return 0
    if not args:
        print("usage: python -m savvy.conformance TASK_DIR [TASK_DIR ...]", file=sys.stderr)
        return 2
    results = [check(arg) for arg in args]
    header = f"{'task':<28} {'status':<14} {'baseline':>10} {'broken':>10}  detail"
    print(header)
    print("-" * len(header))
    for result in results:
        print(f"{result.name:<28} {result.status:<14} "
              f"{_fmt_score(result.baseline_score):>10} {_fmt_score(result.broken_score):>10}  "
              f"{result.detail}")
    return sum(1 for result in results if result.counts_toward_exit)


if __name__ == "__main__":
    raise SystemExit(main())
