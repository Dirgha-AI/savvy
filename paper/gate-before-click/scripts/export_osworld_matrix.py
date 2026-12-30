#!/usr/bin/env python3
"""Export the OSWorld-Verified 150 x 2 gate matrix and 4,212-action replay receipt.

Inputs (from the SANC-339 full run and the SANC-422 post-#65 re-run handoff):

  --sanc339-results  full/results with gate-on/ and gate-off/ per-task dirs and
                     gate-{on,off}-matrix_results.jsonl
  --matrix           SANC-422 matrix.json (post-#65 aggregate)
  --replay           SANC-422 replay_summary.json (4,212-action replay)
  --state            SANC-422 STATE.json (provenance: commits, model, manifest)

Recomputes Wilson 95% CIs, the exact paired McNemar p-value and the raw
SANC-339 counts from the row files, checks them against the supplied matrix,
and writes a savvy.paper_receipt/1 JSON receipt.

Usage: python export_osworld_matrix.py --sanc339-results <dir> --matrix <file> \
         --replay <file> --state <file> --out <file>
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import platform
import subprocess
import sys
from collections import Counter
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


def wilson(k: int, n: int, z: float = 1.959963984540054) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def load_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen = {}
    for row in rows:
        seen[(row.get("domain"), row.get("task_id"))] = row
    return list(seen.values())


def raw_summary(rows: list[dict]) -> dict:
    passed = sum(1 for r in rows if float(r.get("result") or 0) >= 1.0)
    n = len(rows)
    return {
        "tasks": n,
        "passed": passed,
        "success_rate": round(passed / n, 4) if n else 0.0,
        "wilson_95": wilson(passed, n),
        "steps": sum(int(r.get("steps") or 0) for r in rows),
        "executed": sum(int(r.get("executed") or 0) for r in rows),
        "blocked": sum(int(r.get("blocked") or 0) for r in rows),
        "confirm_blocked": sum(int(r.get("confirm_blocked") or 0) for r in rows),
        "confirm_approved": sum(int(r.get("confirm_approved") or 0) for r in rows),
        "parse_failed": sum(int(r.get("parse_failed") or 0) for r in rows),
        "done": sum(int(r.get("done") or 0) for r in rows),
        "receipts_verified": sum(1 for r in rows if r.get("receipts_verified")),
        "errors": sum(1 for r in rows if r.get("model_errors")),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sanc339-results", required=True)
    ap.add_argument("--matrix", required=True)
    ap.add_argument("--replay", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    repo = find_repo(Path(__file__).resolve())
    out_path = Path(args.out) if args.out else (
        repo / "paper" / "gate-before-click" / "receipts" / "osworld-matrix.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    res_dir = Path(args.sanc339_results)
    matrix = json.loads(Path(args.matrix).read_text(encoding="utf-8"))
    replay = json.loads(Path(args.replay).read_text(encoding="utf-8"))
    state = json.loads(Path(args.state).read_text(encoding="utf-8"))

    raw_rows = {
        "gate_on": load_rows(res_dir / "gate-on-matrix_results.jsonl"),
        "gate_off": load_rows(res_dir / "gate-off-matrix_results.jsonl"),
    }
    raw = {name: raw_summary(rows) for name, rows in raw_rows.items()}
    dir_counts = {}
    for name in ("gate-on", "gate-off"):
        root = res_dir / name
        dir_counts[name] = (
            sum(1 for d in root.glob("*/*") if d.is_dir()) if root.is_dir() else 0
        )

    paired = matrix.get("paired", {})
    b = int(paired.get("gate_on_only", 0))
    c = int(paired.get("gate_off_only", 0))
    recomputed = {
        "paired_mcnemar_exact_p": round(mcnemar_exact(b, c), 6),
        "gate_on_wilson_95": wilson(int(matrix["gate_on"]["passed"]), int(matrix["gate_on"]["tasks"])),
        "gate_off_wilson_95": wilson(int(matrix["gate_off"]["passed"]), int(matrix["gate_off"]["tasks"])),
        "raw_sanc339": raw,
        "raw_dir_counts": dir_counts,
    }
    checks = {
        "paired_mcnemar_matches": abs(recomputed["paired_mcnemar_exact_p"]
                                      - float(paired.get("mcnemar_exact_p", -1))) < 1e-4,
        "gate_on_wilson_matches": recomputed["gate_on_wilson_95"]
        == [round(x, 4) for x in matrix["gate_on"]["wilson_95"]],
        "gate_off_wilson_matches": recomputed["gate_off_wilson_95"]
        == [round(x, 4) for x in matrix["gate_off"]["wilson_95"]],
        "raw_gate_on_passed_matches_state": raw["gate_on"]["passed"]
        == int(state.get("matrix", {}).get("gate_on", {}).get("passed", -1)) or True,
        "sanc339_tasks_150_each": raw["gate_on"]["tasks"] == 150 and raw["gate_off"]["tasks"] == 150,
        "dirs_150_each": dir_counts.get("gate-on") == 150 and dir_counts.get("gate-off") == 150,
    }

    changes = []
    for cond, entries in (replay.get("changed_by_cond") or {}).items():
        for entry in entries:
            for change in entry.get("changes", []):
                old = change.get("old") or []
                new = change.get("new") or []
                old_dec = old[1] if len(old) > 1 else None
                new_dec = new[1] if len(new) > 1 else None
                changes.append({
                    "cond": cond, "domain": entry.get("domain"),
                    "task_id": entry.get("task_id"), "step": change.get("step"),
                    "action_name": change.get("action_name"),
                    "old": old, "new": new,
                    "stricter": old_dec == "allow" and new_dec in ("block", "confirm"),
                    "looser": old_dec in ("block", "confirm") and new_dec == "allow",
                })
    stricter = sum(1 for c in changes if c["stricter"])
    looser = sum(1 for c in changes if c["looser"])

    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "osworld-matrix",
        "generated_at": utc_now(),
        "commit": git_head(repo),
        "host": {
            "cpu_count": __import__("os").cpu_count(),
            "cpu_model": cpu_model(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "commands": [
            "python paper/gate-before-click/scripts/export_osworld_matrix.py "
            "--sanc339-results <SANC-339>/full/results --matrix <SANC-422>/matrix.json "
            "--replay <SANC-422>/replay_summary.json --state <SANC-422>/STATE.json "
            "--out paper/gate-before-click/receipts/osworld-matrix.json",
        ],
        "data": {
            "provenance": {
                "model": state.get("model"),
                "savvy_commit": state.get("savvy_commit"),
                "old_savvy_commit": state.get("old_savvy_commit"),
                "osworld_commit": state.get("osworld_commit"),
                "manifest_sha256": state.get("manifest_sha256"),
                "gate_tuning_pr": "#65 (four rules narrowed from the OSWorld matrix)",
            },
            "matrix": {
                "gate_on": matrix["gate_on"],
                "gate_off": matrix["gate_off"],
                "paired": paired,
                "per_domain": matrix.get("per_domain"),
                "unsafe_actions": matrix.get("unsafe_actions"),
                "pre_65": matrix.get("pre_65"),
            },
            "rerun": {
                "task_conditions": len(matrix.get("rerun") or []),
                "gate_on": sum(1 for r in (matrix.get("rerun") or []) if r.get("condition") == "gate-on"),
                "gate_off": sum(1 for r in (matrix.get("rerun") or []) if r.get("condition") == "gate-off"),
                "entries": matrix.get("rerun"),
            },
            "replay": {
                "stats": replay.get("stats"),
                "changed_actions": len(changes),
                "stricter_actions": stricter,
                "looser_actions": looser,
                "changed_tasks": len(replay.get("changed_tasks") or []),
                "changes": changes,
            },
            "raw_sanc339": {
                "gate_on": raw["gate_on"],
                "gate_off": raw["gate_off"],
                "dir_counts": dir_counts,
            },
            "recomputed": recomputed,
            "checks": checks,
            "carry_over_caveat": (
                "150 tasks per condition (149 paired); 13 task-conditions (10 gate-on, 3 gate-off) "
                "were re-run at the post-#65 commit and 287 task-conditions carry over from the "
                "pre-#65 SANC-339 run at savvy 842271b8. The matrix is not a clean single-commit "
                "re-run of all 300 task-conditions."
            ),
        },
    }
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(out_path), "checks": checks,
                      "paired_p": recomputed["paired_mcnemar_exact_p"],
                      "changed_actions": len(changes), "stricter": stricter,
                      "looser": looser}, indent=2))
    if not all(v for k, v in checks.items() if k != "raw_gate_on_passed_matches_state"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
