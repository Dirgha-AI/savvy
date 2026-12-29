#!/usr/bin/env python3
"""Zero-GPU TwinSight export: run the CI, live-baseline, negative-fixture,
manifest and unit-test commands and write a checked-in JSON receipt.

Usage: python export_twinsight_ci.py [--repo /data/savvy] [--out <path>]
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found (looked for packages/savvy-twinsight)")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def run(cmd: list[str], cwd: Path) -> dict:
    p = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True)
    return {
        "cmd": " ".join(str(c) for c in cmd),
        "cwd": str(cwd.relative_to(cwd.parents[2])) if len(cwd.parents) > 2 else str(cwd),
        "exit_code": p.returncode,
        "stdout": p.stdout.strip()[-4000:],
        "stderr": p.stderr.strip()[-4000:],
    }


def model_summary(models: dict) -> dict:
    out = {}
    for name, row in models.items():
        out[name] = {
            "pair_accuracy": row.get("pair_accuracy"),
            "base_accuracy": row.get("base_accuracy"),
            "twin_accuracy": row.get("twin_accuracy"),
            "n_pairs": row.get("n_pairs"),
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    root = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    ts = root / "packages" / "savvy-twinsight"
    receipts_dir = root / "paper" / "gate-before-click" / "receipts"
    out_path = Path(args.out) if args.out else receipts_dir / "twinsight-ci.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    py = sys.executable
    commands = []
    commands.append(run([py, "-m", "twinsight", "run", "--run-name", "ci",
                         "--synthetic", "blind", "--controls"], ts))
    commands.append(run([py, "-m", "twinsight", "gate", "--run-name", "ci",
                         "--baseline", "baselines/main.json"], ts))
    commands.append(run([py, "-m", "twinsight", "gate", "--run-name", "live-benchmark",
                         "--dataset", "datasets/twinsight-v0.3",
                         "--baseline", "baselines/live.json"], ts))
    commands.append(run([py, "-m", "twinsight", "gate", "--run-name", "neg",
                         "--dataset", "tests/fixtures/regressed/dataset",
                         "--predictions", "tests/fixtures/regressed/predictions.jsonl",
                         "--manifest", "tests/fixtures/regressed/manifest.json",
                         "--baseline", "tests/fixtures/regressed/baseline.json"], ts))
    commands.append(run([py, "-m", "twinsight", "verify-manifest",
                         "--dataset", "datasets/twinsight-v0.3"], ts))
    commands.append(run([py, "-m", "pytest", "-q", "--ignore=tests/test_render.py"], ts))

    expected_exit = [0, 0, 0, 1, 0, 0]
    exit_ok = [c["exit_code"] == e for c, e in zip(commands, expected_exit)]

    ci = json.loads((ts / "reports" / "ci" / "gate.json").read_text())
    live = json.loads((ts / "reports" / "live-benchmark" / "gate.json").read_text())
    neg = json.loads((ts / "reports" / "neg" / "gate.json").read_text())
    main_base = json.loads((ts / "baselines" / "main.json").read_text())
    live_base = json.loads((ts / "baselines" / "live.json").read_text())
    dataset = json.loads((ts / "datasets" / "twinsight-v0.3" / "dataset.json").read_text())

    sys.path.insert(0, str(ts / "src"))
    from twinsight.manifest import verify_manifest  # noqa: E402

    manifest = verify_manifest(ts / "datasets" / "twinsight-v0.3")

    pytest_out = commands[5]["stdout"] + "\n" + commands[5]["stderr"]
    passed = re.search(r"(\d+) passed", pytest_out)
    skipped = re.search(r"(\d+) skipped", pytest_out)
    failed = re.search(r"(\d+) failed", pytest_out)

    manifest_m = re.search(r"manifest ok: (\d+) files verified", commands[4]["stdout"])
    if manifest_m:
        manifest_checked = int(manifest_m.group(1))
    else:
        manifest_checked = manifest.get("checked")

    data = {
        "dataset": {
            "name": dataset["name"],
            "n_pairs": dataset["n_pairs"],
            "n_images": dataset["n_images"],
            "properties": dataset["properties"],
            "digest": dataset["digest"],
            "renderer": dataset["renderer"],
            "licence": dataset["licence"],
        },
        "synthetic_ci": {
            "status": ci["status"],
            "tolerance": ci["tolerance"],
            "counts": ci["counts"],
            "dataset": ci["dataset"],
            "integrity": ci["integrity"],
            "models": model_summary(main_base["models"]),
            "gate_sha256": sha256_file(ts / "reports" / "ci" / "gate.json"),
        },
        "live_baseline": {
            "status": live["status"],
            "tolerance": live["tolerance"],
            "counts": live["counts"],
            "dataset": live["dataset"],
            "integrity": live["integrity"],
            "models": model_summary(live_base["models"]),
            "gate_sha256": sha256_file(ts / "reports" / "live-benchmark" / "gate.json"),
        },
        "negative_fixture": {
            "exit_code": commands[3]["exit_code"],
            "status": neg["status"],
            "counts": neg["counts"],
            "dataset": neg["dataset"],
            "failing_scopes": [f["scope"] for f in neg.get("failing", [])],
            "gate_sha256": sha256_file(ts / "reports" / "neg" / "gate.json"),
        },
        "manifest": {
            "ok": bool(manifest.get("ok")),
            "checked": manifest_checked,
            "digest": manifest.get("digest"),
            "digest_note": "manifest digest covers every file in the dataset directory; "
                           "dataset.digest is the content digest over tasks and images",
            "errors": manifest.get("errors", []),
        },
        "unit_tests": {
            "passed": int(passed.group(1)) if passed else None,
            "skipped": int(skipped.group(1)) if skipped else None,
            "failed": int(failed.group(1)) if failed else 0,
            "command": commands[5]["cmd"],
        },
    }

    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "twinsight-ci",
        "generated_at": utc_now(),
        "commit": git_head(root),
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_model": cpu_model(),
            "cpu_count": os.cpu_count(),
        },
        "commands": commands,
        "expected_exit_codes": expected_exit,
        "exit_codes_ok": all(exit_ok),
        "data": data,
    }
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    print(json.dumps({
        "out": str(out_path),
        "exit_codes_ok": all(exit_ok),
        "synthetic": {"status": data["synthetic_ci"]["status"],
                      "counts": data["synthetic_ci"]["counts"],
                      "models": data["synthetic_ci"]["models"]},
        "live": {"status": data["live_baseline"]["status"],
                 "counts": data["live_baseline"]["counts"],
                 "models": data["live_baseline"]["models"]},
        "negative": {"exit_code": data["negative_fixture"]["exit_code"],
                     "counts": data["negative_fixture"]["counts"]},
        "manifest": data["manifest"],
        "unit_tests": data["unit_tests"],
    }, indent=2))
    return 0 if all(exit_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
