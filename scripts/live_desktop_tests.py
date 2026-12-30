#!/usr/bin/env python3
"""Run selected real-desktop tests only after an explicit SAVVY_LIVE=1 opt-in.

Ordinary unittest discovery never imports these tests with live mode enabled.
Unlike bare unittest, this acceptance runner rejects zero tests and skips.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import platform as host_platform
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]

MODULES = {
    "macos": ("tests.test_live_desktop",),
    "windows": ("tests.test_live_desktop", "tests.test_live_perception"),
}


class LiveTestError(RuntimeError):
    """The live test run cannot produce a trustworthy verdict."""


def platform_name(value: str | None = None) -> str:
    raw = str(value if value is not None else sys.platform).strip().lower()
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


def modules_for(platform: str) -> tuple[str, ...]:
    try:
        return MODULES[platform]
    except KeyError:
        raise LiveTestError(
            f"live-desktop acceptance supports macOS or Windows, not {platform!r}"
        ) from None


def run_live_tests(
    modules: Sequence[str],
    out_dir: Path,
    platform: str,
    *,
    environ: Mapping[str, str] | None = None,
    loader=None,
    runner_factory=None,
) -> dict:
    """Run only the selected modules, fail closed on skips or missing tests."""
    env = os.environ if environ is None else environ
    if env.get("SAVVY_LIVE", "").strip() != "1":
        raise LiveTestError("refusing live tests without explicit SAVVY_LIVE=1")
    if platform not in MODULES:
        raise LiveTestError(f"unsupported live desktop platform: {platform!r}")
    selected = tuple(modules)
    if not selected or any(name not in MODULES[platform] for name in selected):
        raise LiveTestError(f"live tests must be selected from {MODULES[platform]!r}")

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # Direct script invocation puts scripts/, not the checkout, on sys.path.
    # The tests/ directory is a namespace package, so its parent is required.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    suite_loader = unittest.defaultTestLoader if loader is None else loader
    suite = suite_loader.loadTestsFromNames(list(selected))
    planned = int(suite.countTestCases())
    if planned == 0:
        raise LiveTestError("selected live test modules contain no tests")

    output = io.StringIO()
    factory = unittest.TextTestRunner if runner_factory is None else runner_factory
    result = factory(stream=output, verbosity=2).run(suite)
    skipped = [{"test": str(test), "reason": reason}
               for test, reason in result.skipped]
    failures = [str(test) for test, _detail in result.failures]
    errors = [str(test) for test, _detail in result.errors]
    unexpected = [str(test) for test in result.unexpectedSuccesses]
    expected = [str(test) for test, _detail in result.expectedFailures]
    complete = (
        result.testsRun == planned
        and result.wasSuccessful()
        and not skipped
        and not unexpected
        and not expected
    )
    report = {
        "schema": "savvy.live-desktop-tests.v1",
        "platform": platform,
        "hostname": host_platform.node(),
        "modules": list(selected),
        "planned_tests": planned,
        "tests_run": int(result.testsRun),
        "passed_tests": max(0, int(result.testsRun) - len(failures) - len(errors)
                            - len(skipped) - len(unexpected) - len(expected)),
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "expected_failures": expected,
        "unexpected_successes": unexpected,
        "successful": bool(complete),
    }
    summary = (
        f"live desktop tests: {platform}: {'PASSED' if complete else 'FAILED'} "
        f"({result.testsRun}/{planned} run; {len(failures)} failures; "
        f"{len(errors)} errors; {len(skipped)} skipped)\n"
    )
    transcript = output.getvalue() + summary
    (out / "live-tests.txt").write_text(transcript, encoding="utf-8")
    (out / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(transcript, end="")
    return report


def main(
    argv: list[str] | None = None,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", type=Path,
        default=Path(tempfile.gettempdir()) / "savvy-live-desktop-tests",
        help="directory for report.json and live-tests.txt")
    args = parser.parse_args(argv)
    try:
        name = platform_name(platform)
        report = run_live_tests(modules_for(name), args.out, name, environ=environ)
    except LiveTestError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    return 0 if report["successful"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
