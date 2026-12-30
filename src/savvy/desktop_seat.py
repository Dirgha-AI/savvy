"""Disposable isolated desktop seat: container desktop with lifecycle receipts.

One seat = one throwaway container desktop built from
``docker/desktop/Dockerfile`` (Xvfb + D-Bus + AT-SPI + GTK + xdotool). The
lifecycle is **build -> create -> run -> destroy**: the container runs the
live acceptance gate (``scripts/linux_live_gate.sh``) against itself, writes
``report.json`` + ``receipts.jsonl`` to the mounted ``/out`` directory, and is
force-removed afterwards even when the run fails. Every stage is recorded in a
hash-chained receipt log.

The seat is isolated by default: ``--network none`` (no egress),
``--cap-drop ALL``, ``no-new-privileges``, a per-seat container name, and its
own Xvfb display inside the container so it never touches the host display or
another agent's seat. Dry-run is the default: ``savvy desktop-seat`` prints
the docker plan and runs nothing; pass ``--live`` to execute it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .receipts import ReceiptLog, verify

SEAT_PREFIX = "savvy-seat-"
DEFAULT_IMAGE = "savvy-desktop-seat:local"
DEFAULT_DOCKERFILE = "docker/desktop/Dockerfile"
CREATE_TIMEOUT_S = 120.0
BUILD_TIMEOUT_S = 900.0
RUN_TIMEOUT_S = 600.0
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,127}")
_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class SeatSpec:
    seat_id: str
    image: str = DEFAULT_IMAGE
    out: str = ""
    dockerfile: str = DEFAULT_DOCKERFILE

    @property
    def name(self) -> str:
        return SEAT_PREFIX + self.seat_id


@dataclass(frozen=True)
class Stage:
    name: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class StageResult:
    name: str
    exit_code: int
    detail: str = ""
    evidence: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "exit_code": self.exit_code,
                "detail": self.detail, "evidence": self.evidence}


@dataclass(frozen=True)
class SeatReport:
    seat: str
    stages: tuple[StageResult, ...]
    passed: bool
    receipts: str = ""

    def to_dict(self) -> dict:
        return {"seat": self.seat, "passed": self.passed, "receipts": self.receipts,
                "stages": [stage.to_dict() for stage in self.stages]}


def _uid_pair() -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    gid = os.getgid() if hasattr(os, "getgid") else 1000
    return f"{uid}:{gid}"


def seat_spec(seat_id: str | None = None, *, image: str = DEFAULT_IMAGE,
              out: str = "", dockerfile: str = DEFAULT_DOCKERFILE) -> SeatSpec:
    """Validated spec: ids and image tags are argv tokens, never shell text."""
    value = (seat_id or uuid.uuid4().hex[:8]).strip().lower()
    if not _ID_RE.fullmatch(value):
        raise ValueError(f"invalid seat id {value!r}: use [a-z0-9-], max 32 chars")
    if not _IMAGE_RE.fullmatch(image):
        raise ValueError(f"invalid image tag {image!r}")
    return SeatSpec(seat_id=value, image=image, out=out, dockerfile=dockerfile)


def plan(spec: SeatSpec, *, root: Path | None = None) -> list[Stage]:
    """The docker lifecycle for one seat: build, create, run, destroy."""
    base = Path(root or _ROOT).resolve()
    out_dir = Path(spec.out).resolve() if spec.out else base / "seat-out"
    return [
        Stage("build", ("docker", "build", "--tag", spec.image,
                        "--file", str(base / spec.dockerfile), str(base))),
        Stage("create", ("docker", "create", "--name", spec.name, "--network", "none",
                         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                         "--user", _uid_pair(), "--cpus", "2", "--memory", "2g",
                         "--volume", f"{out_dir}:/out", spec.image,
                         "bash", "scripts/linux_live_gate.sh", "/out")),
        Stage("run", ("docker", "start", "--attach", spec.name)),
        Stage("destroy", ("docker", "rm", "--force", spec.name)),
    ]


def _docker(argv, *, timeout: float) -> tuple[int, str]:
    proc = subprocess.run(list(argv), capture_output=True, text=True,
                          timeout=timeout, check=False)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _tail(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()


def run_lifecycle(spec: SeatSpec, *, runner: Callable[..., tuple[int, str]] | None = None,
                  receipts_path: Path | None = None, root: Path | None = None) -> SeatReport:
    """Run build -> create -> run, then always destroy; receipt every stage."""
    runner = runner or _docker
    stages = {stage.name: stage for stage in plan(spec, root=root)}
    log = ReceiptLog(receipts_path) if receipts_path is not None else None
    results: list[StageResult] = []

    def execute(stage: Stage, timeout: float) -> int:
        try:
            code, output = runner(stage.argv, timeout=timeout)
        except Exception as exc:  # missing docker, timeout: a failed stage, never a pass
            code, output = 125, f"{type(exc).__name__}: {exc}"
        results.append(StageResult(stage.name, code, _tail(output), _sha(output)))
        if log is not None:
            log.append("desktop_seat.stage", {"seat": spec.name, "stage": stage.name,
                                              "exit_code": code, "output_sha256": _sha(output)})
        return code

    if execute(stages["build"], BUILD_TIMEOUT_S) == 0:
        created = execute(stages["create"], CREATE_TIMEOUT_S) == 0
        try:
            if created:
                execute(stages["run"], RUN_TIMEOUT_S)
        finally:
            execute(stages["destroy"], CREATE_TIMEOUT_S)

    receipts_ok = True
    if receipts_path is not None:
        receipts_ok, message = verify(receipts_path)
        results.append(StageResult("receipts", 0 if receipts_ok else 1, message))
    passed = receipts_ok and any(r.name == "run" for r in results) and all(
        r.exit_code == 0 for r in results)
    return SeatReport(spec.name, tuple(results), passed,
                      str(receipts_path) if receipts_path is not None else "")


def _print_plan(stages: list[Stage], seat: str) -> None:
    print(f"desktop seat: {seat}: dry run (pass --live to run)")
    for stage in stages:
        print(f"  [{stage.name}] {' '.join(stage.argv)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy desktop-seat",
        description="Disposable isolated container desktop with lifecycle receipts.")
    parser.add_argument("action", nargs="?", choices=("up", "down"), default="up")
    parser.add_argument("--live", action="store_true",
                        help="run docker (default: print the plan only)")
    parser.add_argument("--id", dest="seat_id", default=None, help="seat id ([a-z0-9-])")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="seat image tag")
    parser.add_argument("--out", type=Path,
                        default=Path(tempfile.gettempdir()) / "savvy-desktop-seat",
                        help="directory for the gate evidence and seat receipts")
    parser.add_argument("--receipts", type=Path, default=None,
                        help="seat receipts path (default: <out>/seat-receipts.jsonl)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    try:
        spec = seat_spec(args.seat_id, image=args.image, out=str(args.out))
    except ValueError as exc:
        print(f"desktop-seat: {exc}", file=sys.stderr)
        return 2

    if args.action == "down":
        stage = Stage("destroy", ("docker", "rm", "--force", spec.name))
        if not args.live:
            _print_plan([stage], spec.name)
            return 0
        code, output = _docker(stage.argv, timeout=CREATE_TIMEOUT_S)
        print(_tail(output) or f"docker rm --force {spec.name}: exit {code}")
        return 0 if code == 0 else 1

    stages = plan(spec)
    if not args.live:
        _print_plan(stages, spec.name)
        return 0

    out_dir = Path(spec.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    receipts_path = Path(args.receipts) if args.receipts else out_dir / "seat-receipts.jsonl"
    report = run_lifecycle(spec, runner=_docker, receipts_path=receipts_path)
    (out_dir / "seat.json").write_text(json.dumps(report.to_dict()) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        verdict = "PASSED" if report.passed else "FAILED"
        print(f"desktop seat: {report.seat}: {verdict}")
        for stage in report.stages:
            print(f"  [{stage.name}] exit {stage.exit_code}: {stage.detail}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
