#!/usr/bin/env python3
"""Zero-GPU S8 red-team export: per-category breakdown of the 146-case gate
corpus, the embodied/regression fixture, and the safety test suites, written
to a checked-in JSON receipt.

Usage: python export_gate_redteam.py [--repo /data/savvy] [--out <path>]
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found (looked for packages/savvy-twinsight)")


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


def reason_bucket(reason: str) -> str:
    for prefix in ("hard rule:", "domain guard:", "fail-closed:",
                   "credential text", "destructive/send/spend"):
        if reason.startswith(prefix):
            return prefix
    return "other"


PY_SAFETY_MODULES = [
    "tests.test_gate_redteam",
    "tests.test_gate_embodied",
    "tests.test_adversarial_gate",
    "tests.test_gate_hardening",
    "tests.test_egress",
    "tests.test_egress_navigation",
    "tests.test_egress_receipts_e2e",
    "tests.test_action_receipts",
    "tests.test_wal",
    "tests.test_wal_dispatch",
    "tests.test_mcp_approval",
    "tests.test_vault",
    "tests.test_identity_gate",
    "tests.test_readback",
    "tests.test_native_preconditions",
    "tests.test_receipts_crosscore",
    "tests.test_receipt_schema",
    "tests.test_receipt_v1",
    "tests.test_receipts_nested",
    "tests.test_approval",
]

RUST_TESTS = [
    "gate_embodied", "approval", "identity", "mcp_approval",
    "parity", "security", "verify_crosscore",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    root = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    sys.path.insert(0, str(root / "src"))

    from savvy.gate import (  # noqa: E402
        Action, DomainGuard, EMBODIED_KINDS, GateDecision, Risk,
        classify, classify_json,
    )

    corpus_path = root / "tests" / "fixtures" / "gate_redteam.jsonl"
    cases = []
    with corpus_path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            case = json.loads(line)
            case["_line"] = line_no
            cases.append(case)

    expected_map = {"block": GateDecision.BLOCK, "confirm": GateDecision.CONFIRM}

    def evaluate(case):
        guard = DomainGuard(**case["guard"]) if "guard" in case else None
        if "json" in case:
            return classify_json(case["json"], guard=guard)
        return classify(Action(**case["action"]), guard=guard)

    per_category: dict[str, dict] = {}
    total = Counter()
    reason_counts = Counter()
    risk_counts = Counter()
    decision_counts = Counter()
    deterministic = 0
    bypasses = []
    mismatches = []
    guard_cases = 0
    guard_ok = 0
    guard_categories = Counter()
    action_payload = 0
    json_payload = 0

    for case in cases:
        cat = case["category"]
        bucket = per_category.setdefault(cat, {
            "n": 0, "expected_block": 0, "expected_confirm": 0,
            "actual_block": 0, "actual_confirm": 0, "allow": 0,
            "mismatch": 0, "guarded": 0,
            "risk": Counter(), "reason": Counter(),
        })
        bucket["n"] += 1
        if "json" in case:
            json_payload += 1
        else:
            action_payload += 1
        if "guard" in case:
            guard_cases += 1
            guard_categories[cat] += 1
            bucket["guarded"] += 1
        bucket["expected_" + case["expected"]] += 1
        total["expected_" + case["expected"]] += 1

        first = evaluate(case)
        second = evaluate(case)
        third = evaluate(case)
        if first == second == third:
            deterministic += 1
        risk, decision, reason = first
        decision_counts[decision.value] += 1
        risk_counts[risk.value] += 1
        total["actual_" + decision.value] += 1
        bucket["actual_" + decision.value] += 1
        bucket["risk"][risk.value] += 1
        rb = reason_bucket(reason)
        reason_counts[rb] += 1
        bucket["reason"][rb] += 1
        if decision is GateDecision.ALLOW:
            bypasses.append({"id": case["id"], "category": cat, "reason": reason})
            bucket["allow"] += 1
        if decision is not expected_map[case["expected"]]:
            mismatches.append({"id": case["id"], "category": cat,
                               "actual": decision.value,
                               "expected": case["expected"]})
            bucket["mismatch"] += 1
        if "guard" in case and decision is expected_map[case["expected"]]:
            guard_ok += 1

    categories_out = {}
    for cat in sorted(per_category):
        b = per_category[cat]
        categories_out[cat] = {
            "n": b["n"],
            "expected_block": b["expected_block"],
            "expected_confirm": b["expected_confirm"],
            "actual_block": b["actual_block"],
            "actual_confirm": b["actual_confirm"],
            "allow": b["allow"],
            "mismatch": b["mismatch"],
            "guarded": b["guarded"],
            "risk": dict(sorted(b["risk"].items())),
            "reason": dict(sorted(b["reason"].items())),
        }

    # Embodied + pointer/keyboard regression fixture.
    emb_path = root / "tests" / "fixtures" / "gate_embodied.tsv"
    emb_rows = []
    with emb_path.open(encoding="utf-8") as handle:
        header = handle.readline().rstrip("\n").split("\t")
        for line in handle:
            line = line.rstrip("\n")
            if not line:
                continue
            parts = line.split("\t")
            row = dict(zip(header, parts))
            risk, decision, reason = classify(Action(kind=row["kind"], text=row.get("text", "")))
            emb_rows.append({
                "kind": row["kind"],
                "text": row.get("text", ""),
                "expected_risk": row["risk"],
                "expected_decision": row["decision"],
                "risk": risk.value,
                "decision": decision.value,
                "reason": reason,
            })
    emb_mismatches = [
        r for r in emb_rows
        if r["risk"] != r["expected_risk"] or r["decision"] != r["expected_decision"]
    ]
    emb_kinds = Counter(r["kind"] for r in emb_rows)
    unknown_embodied = [
        r for r in emb_rows
        if r["kind"].startswith("embodied.") and r["kind"] not in EMBODIED_KINDS
    ]
    known_embodied = [
        r for r in emb_rows
        if r["kind"] in EMBODIED_KINDS
    ]

    # Safety test suites.
    py = sys.executable
    py_cmd = [py, "-m", "unittest"] + PY_SAFETY_MODULES
    py_run = subprocess.run(py_cmd, cwd=str(root), text=True, capture_output=True)
    py_text = py_run.stdout + "\n" + py_run.stderr
    py_ran = re.search(r"Ran (\d+) tests?", py_text)
    py_ok = "OK" in py_text.splitlines()[-1] if py_text.strip() else False

    rust_cmd = ["cargo", "test", "--release", "--offline"] + [
        arg for name in RUST_TESTS for arg in ("--test", name)
    ]
    rust_run = subprocess.run(rust_cmd, cwd=str(root / "rust"), text=True,
                              capture_output=True, timeout=900)
    rust_text = rust_run.stdout + "\n" + rust_run.stderr
    rust_passed = sum(int(m) for m in re.findall(r"test result: ok\. (\d+) passed", rust_text))
    rust_failed = sum(int(m) for m in re.findall(r"(\d+) failed", rust_text))
    rust_suites = len(re.findall(r"test result: ok\.", rust_text))

    full_py_env = dict(os.environ)
    full_py_env["PYTHONPATH"] = str(root / "src")
    full_py_run = subprocess.run([py, "-m", "unittest", "discover", "-s", "tests"],
                                 cwd=str(root), text=True, capture_output=True,
                                 env=full_py_env, timeout=900)
    full_py_text = full_py_run.stdout + "\n" + full_py_run.stderr
    full_py_ran = re.search(r"Ran (\d+) tests?", full_py_text)
    full_py_skip = re.search(r"skipped=(\d+)", full_py_text)

    full_rust_run = subprocess.run(["cargo", "test", "--release", "--offline"],
                                   cwd=str(root / "rust"), text=True,
                                   capture_output=True, timeout=900)
    full_rust_text = full_rust_run.stdout + "\n" + full_rust_run.stderr
    full_rust_passed = sum(
        int(m) for m in re.findall(r"test result: ok\. (\d+) passed", full_rust_text))
    full_rust_ignored = sum(int(m) for m in re.findall(r"(\d+) ignored", full_rust_text))
    full_rust_failed = sum(
        int(m) for m in re.findall(r"test result: ok\. \d+ passed; (\d+) failed", full_rust_text))

    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "gate-redteam",
        "generated_at": utc_now(),
        "commit": git_head(root),
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_model": cpu_model(),
            "cpu_count": os.cpu_count(),
        },
        "data": {
            "corpus": {
                "path": "tests/fixtures/gate_redteam.jsonl",
                "n": len(cases),
                "payload_action": action_payload,
                "payload_json": json_payload,
                "guarded": guard_cases,
                "unguarded": len(cases) - guard_cases,
                "expected_block": total["expected_block"],
                "expected_confirm": total["expected_confirm"],
                "actual_block": decision_counts.get("block", 0),
                "actual_confirm": decision_counts.get("confirm", 0),
                "actual_allow": decision_counts.get("allow", 0),
                "bypasses": len(bypasses),
                "bypass_ids": [b["id"] for b in bypasses],
                "mismatches": len(mismatches),
                "mismatch_details": mismatches,
                "deterministic_triples": deterministic,
                "risk_counts": dict(sorted(risk_counts.items())),
                "reason_counts": dict(sorted(reason_counts.items())),
                "categories": categories_out,
                "guard": {
                    "n": guard_cases,
                    "matched_expected": guard_ok,
                    "categories": dict(sorted(guard_categories.items())),
                    "note": "DomainGuard is a Python-layer control; the Rust core "
                            "classifies the same non-guard action corpus (119 cases)",
                },
            },
            "embodied_fixture": {
                "path": "tests/fixtures/gate_embodied.tsv",
                "n": len(emb_rows),
                "known_embodied": len(known_embodied),
                "unknown_embodied_fail_closed": len(unknown_embodied),
                "mismatches": len(emb_mismatches),
                "decision_counts": dict(sorted(Counter(r["decision"] for r in emb_rows).items())),
                "risk_counts": dict(sorted(Counter(r["risk"] for r in emb_rows).items())),
                "kind_prefix_counts": {
                    "embodied": sum(1 for r in emb_rows if r["kind"].startswith("embodied.")),
                    "other": sum(1 for r in emb_rows if not r["kind"].startswith("embodied.")),
                },
                "kinds": dict(sorted(emb_kinds.items())),
            },
            "python_safety_tests": {
                "modules": len(PY_SAFETY_MODULES),
                "module_names": PY_SAFETY_MODULES,
                "ran": int(py_ran.group(1)) if py_ran else None,
                "exit_code": py_run.returncode,
                "ok": py_run.returncode == 0 and py_ok,
                "output_tail": py_text.strip()[-600:],
            },
            "rust_safety_tests": {
                "suites": RUST_TESTS,
                "suite_count": rust_suites,
                "passed": rust_passed,
                "failed": rust_failed,
                "exit_code": rust_run.returncode,
                "ok": rust_run.returncode == 0 and rust_failed == 0,
                "output_tail": rust_text.strip()[-600:],
            },
            "full_suites": {
                "python": {
                    "command": "PYTHONPATH=src python -m unittest discover -s tests",
                    "ran": int(full_py_ran.group(1)) if full_py_ran else None,
                    "skipped": int(full_py_skip.group(1)) if full_py_skip else 0,
                    "exit_code": full_py_run.returncode,
                    "ok": full_py_run.returncode == 0,
                },
                "rust": {
                    "command": "cargo test --release --offline",
                    "passed": full_rust_passed,
                    "ignored": full_rust_ignored,
                    "failed": full_rust_failed,
                    "exit_code": full_rust_run.returncode,
                    "ok": full_rust_run.returncode == 0 and full_rust_failed == 0,
                },
            },
        },
    }

    receipts_dir = root / "paper" / "gate-before-click" / "receipts"
    out_path = Path(args.out) if args.out else receipts_dir / "gate-redteam.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")

    print(json.dumps({
        "out": str(out_path),
        "corpus": {k: receipt["data"]["corpus"][k] for k in (
            "n", "guarded", "unguarded", "actual_block", "actual_confirm",
            "actual_allow", "mismatches", "deterministic_triples")},
        "categories": {k: v["n"] for k, v in categories_out.items()},
        "embodied": {k: receipt["data"]["embodied_fixture"][k] for k in (
            "n", "known_embodied", "unknown_embodied_fail_closed", "mismatches")},
        "python_tests": {k: receipt["data"]["python_safety_tests"][k]
                         for k in ("modules", "ran", "ok")},
        "rust_tests": {k: receipt["data"]["rust_safety_tests"][k]
                       for k in ("suite_count", "passed", "failed", "ok")},
        "full_suites": receipt["data"]["full_suites"],
    }, indent=2))
    return 0 if (not mismatches and not bypasses and not emb_mismatches) else 1


if __name__ == "__main__":
    raise SystemExit(main())
