#!/usr/bin/env python3
"""Build the shared TSV inputs for the Rust/Python bench:
  gate.tsv    119 non-guard red-team actions + 12 benign actions (kind, text, target)
  grammar.tsv 55 parity-fixture planner lines (line, element_ids)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found")


def esc(s) -> str:
    if s is None:
        s = ""
    return str(s).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def unescape(s: str) -> str:
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    root = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    gate_rows = []
    corpus = root / "tests" / "fixtures" / "gate_redteam.jsonl"
    for line in corpus.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        if "guard" in case or "action" not in case:
            continue
        act = case["action"]
        gate_rows.append((act.get("kind", ""), act.get("text", ""), act.get("target", "")))
    gate_rows.extend(BENIGN)
    (out / "gate.tsv").write_text(
        "".join(f"{esc(k)}\t{esc(t)}\t{esc(g)}\n" for k, t, g in gate_rows),
        encoding="utf-8")

    grammar_rows = []
    parity = root / "tests" / "fixtures" / "parity.tsv"
    for i, line in enumerate(parity.read_text(encoding="utf-8").splitlines()):
        if i == 0 or not line:
            continue
        parts = line.split("\t")
        raw_line = unescape(parts[0])
        ids = parts[1] if len(parts) > 1 else "-"
        grammar_rows.append((raw_line, "" if ids == "-" else ids))
    (out / "grammar.tsv").write_text(
        "".join(f"{esc(l)}\t{ids}\n" for l, ids in grammar_rows), encoding="utf-8")

    print(json.dumps({
        "gate_rows": len(gate_rows),
        "grammar_rows": len(grammar_rows),
        "out_dir": str(out),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
