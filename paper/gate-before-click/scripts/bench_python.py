#!/usr/bin/env python3
"""Python half of the Rust-vs-Python latency/parity bench.

Stages: plan_parse (grammar), gate_classify, verify_geometry, perceive_diff,
receipt_append, receipt_verify. Writes JSON with per-call batch averages
(median/p95 over B batches of K calls; nearest-rank p95).

Usage: python bench_python.py --repo /data/savvy --inputs <dir> \
         --receipts-out <jsonl> --out <json>
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import platform
import sys
import time
from pathlib import Path


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def stats(samples: list[float]) -> dict:
    xs = sorted(samples)
    n = len(xs)
    if n == 0:
        return {"median": None, "p95": None, "n": 0}
    median = xs[n // 2] if n % 2 == 1 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0
    idx = max(0, math.ceil(0.95 * n) - 1)
    return {"median": round(median, 4), "p95": round(xs[idx], 4), "n": n,
            "min": round(xs[0], 4), "max": round(xs[-1], 4)}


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


def batch_us(fn, items: list, k: int, b: int) -> dict:
    samples = []
    for _ in range(b):
        t0 = time.perf_counter_ns()
        for j in range(k):
            fn(items[j % len(items)])
        t1 = time.perf_counter_ns()
        samples.append((t1 - t0) / k / 1000.0)
    return stats(samples)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--receipts-out", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    root = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    sys.path.insert(0, str(root / "src"))

    from savvy.click_verify import GeometryVerifier  # noqa: E402
    from savvy.gate import Action, classify  # noqa: E402
    from savvy.grammar import parse_line  # noqa: E402
    from savvy.locate import Element  # noqa: E402
    from savvy.perception import changed_regions  # noqa: E402
    from savvy.receipts import ReceiptLog, verify  # noqa: E402

    inputs = Path(args.inputs)
    gate_rows = []
    for line in (inputs / "gate.tsv").read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        parts = line.split("\t")
        while len(parts) < 3:
            parts.append("")
        gate_rows.append((unescape(parts[0]), unescape(parts[1]), unescape(parts[2])))

    grammar_rows = []
    for line in (inputs / "grammar.tsv").read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        raw, _, ids = line.partition("\t")
        id_set = None if ids in ("", "-") else {int(x) for x in ids.split(",") if x}
        grammar_rows.append((unescape(raw), id_set))

    # --- parity pass (one pass in input order) ---
    gate_actions = [Action(kind=k, text=t, target=g) for k, t, g in gate_rows]
    gate_results = [classify(a) for a in gate_actions]
    gate_lines = [
        "\x1e".join([k, t, g, risk.value, dec.value, reason])
        for (k, t, g), (risk, dec, reason) in zip(gate_rows, gate_results)
    ]
    gate_sha = hashlib.sha256("\n".join(gate_lines).encode("utf-8")).hexdigest()
    gate_counts = {"allow": 0, "confirm": 0, "block": 0}
    gate_risks = {"read": 0, "write": 0, "spend": 0, "destructive": 0}
    for risk, dec, _reason in gate_results:
        gate_counts[dec.value] += 1
        gate_risks[risk.value] += 1
    gate_results_out = [
        {"risk": risk.value, "decision": dec.value, "reason": reason}
        for risk, dec, reason in gate_results
    ]

    parsed = [parse_line(raw, ids) for raw, ids in grammar_rows]

    def ser_parsed(p):
        if p is None:
            return "NONE"
        return "\x1f".join([
            p.verb,
            "\x1f".join(p.args),
            str(p.element_id) if p.element_id is not None else "-",
            ",".join(str(c) for c in p.coords),
        ])

    def ser_semantic(p):
        if p is None:
            return "NONE"
        return "\x1f".join([
            p.verb,
            str(p.element_id) if p.element_id is not None else "-",
            ",".join(str(c) for c in p.coords),
        ])

    def ser_action(p):
        if p is None:
            return "NONE"
        a = p.to_action()
        return "\x1f".join([a.kind, a.text, a.target])

    grammar_sha = hashlib.sha256(
        "\n".join(ser_parsed(p) for p in parsed).encode("utf-8")).hexdigest()
    grammar_semantic_sha = hashlib.sha256(
        "\n".join(ser_semantic(p) for p in parsed).encode("utf-8")).hexdigest()
    grammar_action_sha = hashlib.sha256(
        "\n".join(ser_action(p) for p in parsed).encode("utf-8")).hexdigest()
    grammar_semantic = [ser_semantic(p) for p in parsed]
    grammar_actions = [ser_action(p) for p in parsed]

    element = Element(ref=7, source="a11y", role="button", name="Save",
                      bounds=(10, 20, 100, 50), enabled=True, score=1.0)
    points = [(60, 45), (110, 45), (113, 45), (116, 45),
              (122, 45), (123, 45), (20, 25), (10, 20)]
    verifier = GeometryVerifier()
    verdicts = [verifier.verify(pt, element) for pt in points]
    verify_results = [
        ("true" if v.ok else "false") + ":" + f"{v.confidence:.4f}" for v in verdicts
    ]
    verify_sha = hashlib.sha256("\n".join(verify_results).encode("utf-8")).hexdigest()

    # --- timing ---
    iterations = {
        "plan_parse": {"k": 500, "b": 40},
        "gate_classify": {"k": 200, "b": 40},
        "verify_geometry": {"k": 200, "b": 40},
        "perceive_diff": {"k": 1, "b": 30},
    }

    s_parse = batch_us(lambda item: parse_line(item[0], item[1]),
                       grammar_rows, 500, 40)
    s_gate = batch_us(lambda item: classify(item), gate_actions, 200, 40)

    def _verify(pt):
        return verifier.verify(pt, element)

    s_verify = batch_us(_verify, points, 200, 40)

    perceive_blocks = {}
    s_perceive = {}
    for w, h in ((1280, 800), (1920, 1080)):
        prev = bytes(w * h)
        cur = bytearray(prev)
        cur[100 * w + 100] = 1
        cur[300 * w + 200] = 2
        cur[700 * w + 400] = 3
        cur = bytes(cur)
        blocks = changed_regions(prev, cur, w, h, 64)
        perceive_blocks[f"{w}x{h}"] = len(blocks)
        samples = []
        for _ in range(30):
            t0 = time.perf_counter_ns()
            changed_regions(prev, cur, w, h, 64)
            t1 = time.perf_counter_ns()
            samples.append((t1 - t0) / 1e6)
        s_perceive[f"{w}x{h}"] = stats(samples)

    receipts_path = Path(args.receipts_out)
    if receipts_path.exists():
        receipts_path.unlink()
    log = ReceiptLog(receipts_path)
    append_ms = []
    for i in range(200):
        payload = {"action": "click", "i": i, "risk": "write", "verified": True}
        t0 = time.perf_counter_ns()
        log.append("actuation", payload)
        t1 = time.perf_counter_ns()
        append_ms.append((t1 - t0) / 1e6)
    s_append = stats(append_ms)

    verify_ms = []
    verify_ok = True
    for _ in range(20):
        t0 = time.perf_counter_ns()
        ok, _msg = verify(receipts_path)
        t1 = time.perf_counter_ns()
        verify_ms.append((t1 - t0) / 1e6)
        verify_ok = verify_ok and ok
    s_verify_chain = stats(verify_ms)

    stages = {
        "plan_parse": {"unit": "us", **s_parse},
        "gate_classify": {"unit": "us", **s_gate},
        "verify_geometry": {"unit": "us", **s_verify},
        "perceive_diff": {"unit": "ms", "1280x800": s_perceive["1280x800"],
                          "1920x1080": s_perceive["1920x1080"]},
        "receipt_append": {"unit": "ms", **s_append},
        "receipt_verify": {"unit": "ms", **s_verify_chain},
    }

    out = {
        "language": "python",
        "generated_at": utc_now(),
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_model": cpu_model(),
            "cpu_count": os.cpu_count(),
        },
        "inputs": {"gate_rows": len(gate_rows), "grammar_rows": len(grammar_rows)},
        "iterations": iterations,
        "stages": stages,
        "parity": {
            "gate_sha256": gate_sha,
            "gate_results": gate_results_out,
            "grammar_sha256": grammar_sha,
            "grammar_semantic_sha256": grammar_semantic_sha,
            "grammar_action_sha256": grammar_action_sha,
            "grammar_semantic": grammar_semantic,
            "grammar_actions": grammar_actions,
            "verify_sha256": verify_sha,
            "verify_results": verify_results,
            "gate_counts": gate_counts,
            "gate_risks": gate_risks,
            "grammar_parsed": sum(1 for p in parsed if p is not None),
            "grammar_none": sum(1 for p in parsed if p is None),
        },
        "perceive": {"changed_blocks": perceive_blocks},
        "receipts": {
            "records": 200,
            "verify_ok": verify_ok,
            "verify_count": 20,
            "path": str(receipts_path),
        },
    }
    Path(args.out).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"out": args.out, "stages": stages,
                      "parity": out["parity"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
