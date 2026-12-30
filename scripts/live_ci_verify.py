#!/usr/bin/env python3
"""Per-platform live-CI wrapper: run the live gate, then verify its evidence.

Linux runs the gate through scripts/linux_live_gate.sh (private Xvfb + D-Bus
+ AT-SPI); macOS and Windows run savvy.live_gate directly. The wrapper then
aggregates the platform's own report into a verification bundle + hash-chained
receipt and exits non-zero unless the gate passed and the chain verifies.
Usage: python scripts/live_ci_verify.py --platform linux --out live-ci-out
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import live_ci  # noqa: E402
from savvy.live_gate import platform_name  # noqa: E402

PLATFORMS = ("linux", "macos", "windows")


def gate_command(platform: str, out_dir: Path) -> list[str]:
    if platform == "linux":
        return ["bash", str(ROOT / "scripts" / "linux_live_gate.sh"), str(out_dir)]
    return [sys.executable, "-m", "savvy.live_gate", "--live", "--out", str(out_dir)]


def run_gate(platform: str, out_dir: Path, *, run=subprocess.run) -> tuple[int, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    src = str(ROOT / "src")
    previous = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src + (os.pathsep + previous if previous else "")
    try:
        proc = run(gate_command(platform, out_dir), cwd=str(ROOT), env=env, check=False)
        return int(proc.returncode), ""
    except OSError as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def main(argv: list[str] | None = None, *, run=subprocess.run) -> int:
    parser = argparse.ArgumentParser(
        description="Run the live gate for one platform and verify its evidence.")
    parser.add_argument("--platform", default=platform_name())
    parser.add_argument("--out", type=Path, default=Path("live-ci-out"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    platform = args.platform.strip().lower()
    if platform not in PLATFORMS:
        print(f"live-ci-verify: unsupported platform {platform!r}", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    code, error = run_gate(platform, out_dir, run=run)
    if error:
        print(f"live-ci-verify: gate did not run: {error}", file=sys.stderr)
    bundle = live_ci.verify_directory(
        out_dir, required=(platform,),
        receipts_path=out_dir / "live-ci-receipts.jsonl",
        out_path=out_dir / "live-ci-bundle.json", gate_exit=code)
    passed = code == 0 and bool(bundle["passed"])
    if args.json:
        print(json.dumps(bundle, indent=2, sort_keys=True))
    else:
        verdict = "PASSED" if passed else "FAILED"
        print(f"live-ci-verify: {platform}: {verdict} "
              f"(gate exit {code}, bundle {bundle['status']})")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
