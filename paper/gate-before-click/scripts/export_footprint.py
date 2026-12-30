#!/usr/bin/env python3
"""Export the footprint receipt for Table 1 (wheel, installed size, Rust binary, RSS).

Measures on the host it runs on:
  * Python wheel built from the checkout (bytes, sha256)
  * ``pip install --no-deps --target`` installed tree (bytes, files, distributions)
  * release Rust binary (bytes, sha256, rustc version)
  * peak RSS of a minimal Python import+gate task and of the Rust ``doctor`` command
    (``resource.getrusage(RUSAGE_CHILDREN).ru_maxrss`` per child)

Usage: python export_footprint.py [--repo /data/savvy] [--out <path>]
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found")


def git_head(root: Path) -> str:
    p = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                       text=True, capture_output=True)
    return p.stdout.strip()


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dir_bytes(root: Path) -> tuple[int, int]:
    total = 0
    files = 0
    for p in root.rglob("*"):
        if p.is_file():
            files += 1
            total += p.stat().st_size
    return total, files


_RSS_WRAPPER = (
    "import json, resource, subprocess, sys\n"
    "p = subprocess.run(sys.argv[2:], capture_output=True, text=True)\n"
    "rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
    "json.dump({'rc': p.returncode, 'rss': rss, 'stdout': p.stdout, 'stderr': p.stderr},"
    " open(sys.argv[1], 'w'))\n"
)


def run_measured(cmd: list[str], cwd: Path) -> dict:
    """Run a command in a fresh wrapper and return exit code, stdout tail and child peak RSS (KiB)."""
    fd, out_path = tempfile.mkstemp(prefix="savvy-rss-", suffix=".json")
    os.close(fd)
    try:
        wrapper = subprocess.run(
            [sys.executable, "-c", _RSS_WRAPPER, out_path, *cmd],
            cwd=str(cwd), text=True, capture_output=True)
        if wrapper.returncode != 0:
            raise SystemExit(f"rss wrapper failed: {wrapper.stderr[-800:]}")
        with open(out_path, encoding="utf-8") as fh:
            res = json.load(fh)
    finally:
        os.unlink(out_path)
    return {
        "cmd": " ".join(str(c) for c in cmd),
        "exit_code": res["rc"],
        "stdout_tail": res["stdout"].strip()[-400:],
        "stderr_tail": res["stderr"].strip()[-400:],
        "children_peak_rss_kib": int(res["rss"]),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    repo = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    out_path = Path(args.out) if args.out else (
        repo / "paper" / "gate-before-click" / "receipts" / "footprint.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    py = sys.executable

    work = Path(tempfile.mkdtemp(prefix="savvy-footprint-"))
    try:
        wheel_dir = work / "wheel"
        wheel_dir.mkdir()
        build = subprocess.run(
            [py, "-m", "pip", "wheel", "--no-deps", "-w", str(wheel_dir), str(repo)],
            text=True, capture_output=True)
        wheels = sorted(wheel_dir.glob("*.whl"))
        if build.returncode != 0 or not wheels:
            raise SystemExit(f"wheel build failed: {build.stderr[-800:]}")
        wheel = wheels[0]

        target = work / "target"
        install = subprocess.run(
            [py, "-m", "pip", "install", "--no-cache-dir", "--no-deps",
             "--target", str(target), str(wheel)],
            text=True, capture_output=True)
        if install.returncode != 0:
            raise SystemExit(f"target install failed: {install.stderr[-800:]}")
        installed_bytes, installed_files = dir_bytes(target)
        dists = sorted({p.name for p in target.glob("*.dist-info")})

        cargo = subprocess.run(
            ["cargo", "build", "--release", "--manifest-path", str(repo / "rust" / "Cargo.toml")],
            text=True, capture_output=True)
        if cargo.returncode != 0:
            raise SystemExit(f"cargo build failed: {cargo.stderr[-800:]}")
        binary = repo / "rust" / "target" / "release" / "savvy"
        rustc = subprocess.run(["rustc", "--version"], text=True, capture_output=True).stdout.strip()

        rs_files = sorted((repo / "rust" / "src").glob("*.rs"))
        rs_lines = sum(len(p.read_text(encoding="utf-8", errors="replace").splitlines())
                       for p in rs_files)

        py_task = run_measured(
            [py, "-c",
             "import savvy, savvy.gate, savvy.action_receipts; "
             "from savvy.gate import Action, classify; "
             "r = classify(Action(kind='click', text='ok')); "
             "print(r[1].value)"],
            repo)
        rust_task = run_measured([str(binary), "doctor", "--format", "json"], repo)

        version = "unknown"
        pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
        if m:
            version = m.group(1)

        receipt = {
            "schema": "savvy.paper_receipt/1",
            "experiment": "footprint",
            "generated_at": utc_now(),
            "commit": git_head(repo),
            "host": {
                "cpu_count": os.cpu_count(),
                "cpu_model": cpu_model(),
                "platform": platform.platform(),
                "python": platform.python_version(),
                "rustc": rustc,
            },
            "commands": [
                f"python -m pip wheel --no-deps -w <tmp> .",
                f"python -m pip install --no-cache-dir --no-deps --target <tmp> <wheel>",
                "cargo build --release --manifest-path rust/Cargo.toml",
                "python paper/gate-before-click/scripts/export_footprint.py "
                "--out paper/gate-before-click/receipts/footprint.json",
            ],
            "data": {
                "version": version,
                "wheel": {
                    "name": wheel.name,
                    "bytes": wheel.stat().st_size,
                    "mib": round(wheel.stat().st_size / (1024 * 1024), 3),
                    "sha256": sha256_file(wheel),
                },
                "installed_target": {
                    "bytes": installed_bytes,
                    "mib": round(installed_bytes / (1024 * 1024), 3),
                    "files": installed_files,
                    "distributions": len(dists),
                    "distribution_names": dists,
                },
                "rust": {
                    "binary_bytes": binary.stat().st_size,
                    "binary_mib": round(binary.stat().st_size / (1024 * 1024), 3),
                    "binary_sha256": sha256_file(binary),
                    "rustc": rustc,
                    "source_files": len(rs_files),
                    "source_lines": rs_lines,
                },
                "runtime": {
                    "python_task": py_task,
                    "rust_doctor": rust_task,
                    "method": "peak child RSS from resource.getrusage(RUSAGE_CHILDREN).ru_maxrss "
                              "in a fresh wrapper process per command; KiB (1024 bytes)",
                },
                "reference_sanc443_2026_12_29": {
                    "wheel_bytes": 553239,
                    "installed_bytes": 4380129,
                    "rust_binary_bytes": 579248,
                    "python_cpu_task_rss_mib": 23,
                    "note": "Earlier head; current receipt is the measured source of truth for the paper.",
                },
            },
        }
        out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps({"out": str(out_path),
                          "wheel_bytes": receipt["data"]["wheel"]["bytes"],
                          "installed_bytes": installed_bytes,
                          "binary_bytes": receipt["data"]["rust"]["binary_bytes"],
                          "python_task_rss_kib": py_task["children_peak_rss_kib"],
                          "rust_doctor_rss_kib": rust_task["children_peak_rss_kib"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
