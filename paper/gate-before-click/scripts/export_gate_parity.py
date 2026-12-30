#!/usr/bin/env python3
"""Export the Python-reference gate parity fixture for the Rust cross-core test.

Builds ``tests/fixtures/gate_parity.tsv`` from the non-guard red-team action
cases plus the 12 benign actions used by the Rust/Python bench, with the
Python gate's risk, decision and reason as expected columns. The Rust test
``rust/tests/gate_parity.rs`` asserts exact risk, decision and reason equality
on every row.

Usage: python export_gate_parity.py [--repo /data/savvy] [--out <path>]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BENIGN = [
    ("click", "272 85", ""),
    ("click", "#7", "element"),
    ("type", "hello world", ""),
    ("key", "enter", ""),
    ("press", "ctrl c", ""),
    ("scroll", "down", ""),
    ("move", "100,200", ""),
    ("wait", "1", ""),
    ("read", "screen", ""),
    ("script", "ls -la", ""),
    ("script", "echo hello", ""),
    ("api", "GET https://example.com", ""),
]


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found")


def esc(value) -> str:
    if value is None:
        value = ""
    return str(value).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    root = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    sys.path.insert(0, str(root / "src"))
    from savvy.gate import Action, classify  # noqa: E402

    rows = []
    corpus = root / "tests" / "fixtures" / "gate_redteam.jsonl"
    for line in corpus.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        if "guard" in case or "action" not in case:
            continue
        act = case["action"]
        rows.append((act.get("kind", ""), act.get("text", ""), act.get("target", "")))
    rows.extend(BENIGN)

    out_lines = ["kind\ttext\ttarget\trisk\tdecision\treason\n"]
    counts = {"allow": 0, "confirm": 0, "block": 0}
    for kind, text, target in rows:
        k = "" if kind is None else str(kind)
        t = "" if text is None else str(text)
        g = "" if target is None else str(target)
        risk, decision, reason = classify(Action(kind=k, text=t, target=g))
        counts[decision.value] += 1
        out_lines.append(
            "\t".join([esc(k), esc(t), esc(g), risk.value, decision.value, esc(reason)]) + "\n"
        )
    out = Path(args.out) if args.out else root / "tests" / "fixtures" / "gate_parity.tsv"
    out.write_text("".join(out_lines), encoding="utf-8")
    print(json.dumps({"rows": len(rows), "decisions": counts, "out": str(out)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
