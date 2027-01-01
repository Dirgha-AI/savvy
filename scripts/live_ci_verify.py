#!/usr/bin/env python3
"""Per-platform live-CI wrapper: run the live gate, then verify its evidence.

Linux runs scripts/linux_live_gate.sh (Xvfb + D-Bus + AT-SPI); macOS and
Windows run savvy.live_gate directly. The wrapper aggregates the platform's
report into a verification bundle + receipt and exits non-zero unless the
gate passed and the chain verifies.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from savvy import live_ci  # noqa: E402
from savvy.live_gate import platform_name  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402
import live_preflight  # noqa: E402

PLATFORMS = ("linux", "macos", "windows")


def gate_command(platform: str, out_dir: Path) -> list[str]:
    if platform == "linux":
        return ["bash", str(ROOT / "scripts" / "linux_live_gate.sh"), str(out_dir)]
    return [sys.executable, "-m", "savvy.live_gate", "--live", "--out", str(out_dir)]


def run_gate(platform: str, out_dir: Path, *, run=subprocess.run) -> tuple[int, str]:
    env = dict(os.environ)
    src = str(ROOT / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        proc = run(gate_command(platform, out_dir), cwd=str(ROOT), env=env, check=False)
        return int(proc.returncode), ""
    except OSError as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def _selftest_report(directory: Path, platform: str, checks: list[tuple[str, str]]) -> None:
    """Write one hermetic report.json + receipt chain like savvy live-gate."""
    directory.mkdir(parents=True, exist_ok=True)
    rows = [{"name": name, "status": status, "detail": "",
             "code": "receipts_verified" if name == "receipts" else "c",
             "evidence": "" if name == "receipts" else f"evidence-{name}"}
            for name, status in checks]
    receipts = directory / "receipts.jsonl"
    log = ReceiptLog(receipts)
    for row in rows:
        if row["name"] != "receipts":
            log.append("live_gate.check", {k: row[k] for k in
                                           ("name", "status", "code", "evidence")}
                       | {"platform": platform})
    report = {"platform": platform, "passed": True, "receipts": str(receipts),
              "checks": rows}
    (directory / "report.json").write_text(json.dumps(report) + "\n", encoding="utf-8")


def _selftest_status(directory: Path, **kwargs) -> tuple[bool, dict]:
    bundle = live_ci.verify_directory(directory, **kwargs)
    return bool(bundle["passed"]), bundle


def selftest() -> int:
    """Hermetic self-test: zero tests, all skips and a missing platform fail."""
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        passing = [("preflight", "pass"), ("perceive_screen", "pass"), ("receipts", "pass")]
        all_pass = root / "all-pass"
        # 1. A complete, passing three-platform bundle passes.
        for platform in PLATFORMS:
            _selftest_report(all_pass / f"live-ci-{platform}", platform, passing)
        ok, _ = _selftest_status(all_pass)
        if not ok:
            failures.append("complete passing bundle did not pass")
        # 2. A platform that reports only skips (plus the receipts check) fails.
        all_skip = root / "all-skip"
        for platform in PLATFORMS:
            _selftest_report(all_skip / f"live-ci-{platform}", platform,
                             [("preflight", "skip"), ("receipts", "pass")])
        ok, bundle = _selftest_status(all_skip)
        if ok:
            failures.append("all-skip run passed (silent skip)")
        # 3. A platform that collects zero tests fails.
        zero = root / "zero-tests"
        for platform in PLATFORMS:
            _selftest_report(zero / f"live-ci-{platform}", platform, [])
        ok, _ = _selftest_status(zero)
        if ok:
            failures.append("zero-test run passed")
        # 4. An aggregate missing one platform exits non-zero through the CLI.
        partial = root / "missing-platform"
        for platform in ("linux", "macos"):
            _selftest_report(partial / f"live-ci-{platform}", platform, passing)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = live_ci.main(["report", "--dir", str(partial), "--json"])
        if code == 0 or json.loads(buf.getvalue())["passed"]:
            failures.append("aggregate missing a platform did not fail")
    # 5. The preflight fails closed on a missing binary (simulated missing Chrome).
    def no_chrome(target: str) -> str | None:
        return None if "chrom" in target.lower() else target

    results = live_preflight.run_checks(
        "windows", which=no_chrome, importer=lambda module: True,
        runner=lambda argv: (0, "ok"))
    chrome = next(r for r in results if r.name == "chrome")
    if chrome.ok or not chrome.remedy:
        failures.append("preflight did not fail on a missing Chrome")
    if failures:
        for failure in failures:
            print(f"live-ci-verify selftest FAIL: {failure}", file=sys.stderr)
        return 1
    print("live-ci-verify selftest: ok (pass bundle, all-skip fail, zero-test fail, "
          "missing-platform fail, preflight missing-Chrome fail)")
    return 0


def main(argv: list[str] | None = None, *, run=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description="Run the live gate and verify its evidence.")
    parser.add_argument("--platform", default=platform_name())
    parser.add_argument("--out", type=Path, default=Path("live-ci-out"))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true",
                        help="run the hermetic fail-if-skipped self-test and exit")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    platform = args.platform.strip().lower()
    if platform not in PLATFORMS:
        print(f"live-ci-verify: unsupported platform {platform!r}", file=sys.stderr)
        return 2
    out_dir = Path(args.out).resolve()
    code, error = run_gate(platform, out_dir, run=run)
    if error:
        print(f"live-ci-verify: gate did not run: {error}", file=sys.stderr)
    bundle = live_ci.verify_directory(
        out_dir, required=(platform,), receipts_path=out_dir / "live-ci-receipts.jsonl",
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
