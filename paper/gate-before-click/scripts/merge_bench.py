#!/usr/bin/env python3
"""Merge the Python and Rust bench halves into one checked-in receipt:
parity hashes, cross-core receipt verification, tamper rejection, golden-trace
determinism and the MCP stdio contract check.

Usage: python merge_bench.py --repo /data/savvy --inputs <dir> \
         --py-json <json> --rust-json <json> --py-receipts <jsonl> \
         --rust-receipts <jsonl> --out <json>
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
import tempfile
from pathlib import Path


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found")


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


def rust_replay(rust_bin: Path, path: Path) -> dict:
    p = subprocess.run([str(rust_bin), "replay", str(path)], text=True,
                       capture_output=True)
    text = (p.stdout + "\n" + p.stderr).strip()
    m = re.search(r"receipts: (\d+) records, chain OK", text)
    return {
        "exit_code": p.returncode,
        "ok": bool(m),
        "records": int(m.group(1)) if m else None,
        "output": text[-400:],
    }


def tamper_copy(src: Path, dst: Path) -> None:
    lines = src.read_text(encoding="utf-8").splitlines()
    idx = len(lines) // 2
    rec = json.loads(lines[idx])
    rec["payload"]["verified"] = not bool(rec["payload"].get("verified", True))
    lines[idx] = json.dumps(rec, sort_keys=True)
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")


def mcp_call(cmd: list[str], cwd: Path) -> dict:
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "paper-bench", "version": "1"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "savvy_plan", "arguments": {"intent": "open settings"}}},
    ]
    stdin = "".join(json.dumps(r) + "\n" for r in requests)
    p = subprocess.run(cmd, cwd=str(cwd), input=stdin, text=True,
                       capture_output=True, timeout=60)
    responses = {}
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" in obj:
            responses[obj["id"]] = obj
    tools = []
    if 2 in responses:
        tools = [t.get("name") for t in responses[2].get("result", {}).get("tools", [])]
    plan_result = responses.get(3, {}).get("result")
    plan_sha = hashlib.sha256(
        json.dumps(plan_result, sort_keys=True).encode("utf-8")).hexdigest() if plan_result else None
    return {
        "exit_code": p.returncode,
        "ids": sorted(responses),
        "tools": tools,
        "tool_count": len(tools),
        "plan_result": plan_result,
        "plan_result_sha256": plan_sha,
        "stderr_tail": p.stderr.strip()[-300:],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--py-json", required=True)
    ap.add_argument("--rust-json", required=True)
    ap.add_argument("--py-receipts", required=True)
    ap.add_argument("--rust-receipts", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    root = find_repo(Path(args.repo).resolve() if args.repo else Path(__file__).resolve())
    sys.path.insert(0, str(root / "src"))

    from savvy import golden  # noqa: E402
    from savvy.receipts import verify as py_verify  # noqa: E402

    py = json.loads(Path(args.py_json).read_text())
    rs = json.loads(Path(args.rust_json).read_text())
    rust_bin = root / "rust" / "target" / "release" / "savvy"

    py_receipts = Path(args.py_receipts)
    rs_receipts = Path(args.rust_receipts)

    inputs_dir = Path(args.inputs)
    gate_inputs = []
    for line in (inputs_dir / "gate.tsv").read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        parts = line.split("\t")
        while len(parts) < 3:
            parts.append("")
        gate_inputs.append([unescape(x) for x in parts[:3]])
    grammar_inputs = []
    for line in (inputs_dir / "grammar.tsv").read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        raw, _, _ids = line.partition("\t")
        grammar_inputs.append(unescape(raw))

    categories = []
    for line in (root / "tests" / "fixtures" / "gate_redteam.jsonl").read_text(
            encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        if "guard" in case or "action" not in case:
            continue
        categories.append(case["category"])
    categories.extend(["benign"] * 12)

    py_gate = py["parity"]["gate_results"]
    rs_gate = rs["parity"]["gate_results"]
    by_cat = {}
    decision_diffs = []
    reason_diffs = []
    identical_rows = 0
    for i, (a, b) in enumerate(zip(py_gate, rs_gate)):
        cat = categories[i] if i < len(categories) else "unknown"
        st = by_cat.setdefault(cat, {"rows": 0, "decision_diffs": 0,
                                     "reason_only_diffs": 0, "identical": 0})
        st["rows"] += 1
        if a["risk"] != b["risk"] or a["decision"] != b["decision"]:
            st["decision_diffs"] += 1
            decision_diffs.append({"row": i, "category": cat, "input": gate_inputs[i],
                                   "python": a, "rust": b})
        elif a["reason"] != b["reason"]:
            st["reason_only_diffs"] += 1
            reason_diffs.append({"row": i, "category": cat, "input": gate_inputs[i],
                                 "python": a["reason"], "rust": b["reason"]})
        else:
            st["identical"] += 1
            identical_rows += 1

    grammar_semantic_match = (py["parity"]["grammar_semantic_sha256"]
                              == rs["parity"]["grammar_semantic_sha256"])
    grammar_action_match = (py["parity"]["grammar_action_sha256"]
                            == rs["parity"]["grammar_action_sha256"])
    grammar_action_diffs = [
        {"row": i,
         "input": grammar_inputs[i] if i < len(grammar_inputs) else None,
         "python": a, "rust": b}
        for i, (a, b) in enumerate(zip(py["parity"]["grammar_actions"],
                                       rs["parity"]["grammar_actions"]))
        if a != b
    ]

    rust_blocks = {
        key: val["changed_blocks"]
        for key, val in rs["stages"]["perceive_diff"].items()
        if isinstance(val, dict)
    }
    parity = {
        "gate_rule_parity": {
            "rows": len(py_gate),
            "identical": identical_rows,
            "decision_diffs": len(decision_diffs),
            "reason_only_diffs": len(reason_diffs),
            "match": len(decision_diffs) == 0 and len(reason_diffs) == 0,
            "by_category": by_cat,
            "examples": (decision_diffs + reason_diffs)[:12],
            "gate_sha256": {"python": py["parity"]["gate_sha256"],
                            "rust": rs["parity"]["gate_sha256"],
                            "match": py["parity"]["gate_sha256"] == rs["parity"]["gate_sha256"]},
            "gate_counts": {"python": py["parity"]["gate_counts"],
                            "rust": rs["parity"]["gate_counts"]},
            "gate_risks": {"python": py["parity"]["gate_risks"],
                           "rust": rs["parity"]["gate_risks"]},
            "scope": "classify(Action) on the 102 non-guard red-team action cases plus "
                     "the 12 benign bench actions; classify_json and DomainGuard are "
                     "Python-layer controls and are not part of the Rust classify call",
            "note": ("Python and Rust gates return identical risk, decision and reason on "
                     "every row." if len(decision_diffs) == 0 and len(reason_diffs) == 0
                     else "Python reference gate implements the full hard-rule set; the "
                          "Rust core classify currently implements a subset. See "
                          "by_category and examples for the measured divergence."),
        },
        "grammar": {
            "semantic_sha256": {"python": py["parity"]["grammar_semantic_sha256"],
                                "rust": rs["parity"]["grammar_semantic_sha256"],
                                "match": grammar_semantic_match},
            "action_sha256": {"python": py["parity"]["grammar_action_sha256"],
                              "rust": rs["parity"]["grammar_action_sha256"],
                              "match": grammar_action_match},
            "action_diffs": grammar_action_diffs,
            "parsed": {"python": py["parity"]["grammar_parsed"],
                       "rust": rs["parity"]["grammar_parsed"],
                       "match": py["parity"]["grammar_parsed"] == rs["parity"]["grammar_parsed"]},
        },
        "verify_geometry": {
            "sha256": {"python": py["parity"]["verify_sha256"],
                       "rust": rs["parity"]["verify_sha256"],
                       "match": py["parity"]["verify_sha256"] == rs["parity"]["verify_sha256"]},
            "results": {"python": py["parity"]["verify_results"],
                        "rust": rs["parity"]["verify_results"],
                        "match": py["parity"]["verify_results"] == rs["parity"]["verify_results"]},
        },
        "perceive_blocks": {"python": py["perceive"]["changed_blocks"],
                            "rust": rust_blocks},
    }
    parity["perceive_blocks"]["match"] = (
        parity["perceive_blocks"]["python"] == parity["perceive_blocks"]["rust"])
    parity["core_parity_ok"] = bool(
        grammar_semantic_match
        and parity["verify_geometry"]["sha256"]["match"]
        and parity["verify_geometry"]["results"]["match"]
        and parity["perceive_blocks"]["match"]
        and parity["grammar"]["parsed"]["match"]
    )

    stage_names = ["plan_parse", "gate_classify", "verify_geometry",
                   "receipt_append", "receipt_verify"]
    stages = {}
    for name in stage_names:
        p_s = py["stages"][name]
        r_s = rs["stages"][name]
        py_med = p_s["median"]
        rs_med = r_s["median"]
        stages[name] = {
            "unit": p_s["unit"],
            "python": {"median": py_med, "p95": p_s["p95"]},
            "rust": {"median": rs_med, "p95": r_s["p95"]},
            "speedup_python_over_rust": round(py_med / rs_med, 2) if rs_med else None,
        }
    for size in ("1280x800", "1920x1080"):
        p_s = py["stages"]["perceive_diff"][size]
        r_s = rs["stages"]["perceive_diff"][size]
        stages[f"perceive_diff_{size}"] = {
            "unit": "ms",
            "python": {"median": p_s["median"], "p95": p_s["p95"]},
            "rust": {"median": r_s["median"], "p95": r_s["p95"]},
            "speedup_python_over_rust": round(p_s["median"] / r_s["median"], 2) if r_s["median"] else None,
        }

    # Cross-core receipt verification.
    py_chain_by_rust = rust_replay(rust_bin, py_receipts)
    rs_ok, rs_msg = py_verify(rs_receipts)
    rust_chain_by_python = {"ok": bool(rs_ok), "message": rs_msg}

    tamper = {}
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        for label, src in (("python_chain", py_receipts), ("rust_chain", rs_receipts)):
            dst = tdp / f"tampered_{label}.jsonl"
            tamper_copy(src, dst)
            py_ok, py_msg = py_verify(dst)
            rs_res = rust_replay(rust_bin, dst)
            tamper[label] = {
                "python_rejects": not py_ok,
                "python_message": py_msg,
                "rust_rejects": not rs_res["ok"],
                "rust_output": rs_res["output"],
            }
    tamper["all_rejected"] = all(
        v["python_rejects"] and v["rust_rejects"]
        for k, v in tamper.items() if isinstance(v, dict) and "python_rejects" in v)

    # Golden traces: 50 scripted replays, checked + replayed twice for determinism.
    traces_dir = root / "tests" / "golden" / "traces"
    trace_files = sorted(traces_dir.glob("*.json"))
    trace_rows = []
    passed = 0
    byte_identical = 0
    total_steps = 0
    total_receipts = 0
    for path in trace_files:
        errors = golden.check_trace(path)
        trace = golden.load_trace(path)
        first = golden.run_trace(trace)
        second = golden.run_trace(trace)
        same = (first["receipt_sha256"] == second["receipt_sha256"]
                and first["result_sha256"] == second["result_sha256"]
                and first["receipt_hashes"] == second["receipt_hashes"])
        if not errors:
            passed += 1
        if same:
            byte_identical += 1
        steps = int(first["result"].get("steps", 0) or 0)
        total_steps += steps
        total_receipts += len(first.get("receipt_hashes", []))
        trace_rows.append({
            "trace_id": trace.get("trace_id"),
            "ok": not errors,
            "deterministic": same,
            "steps": steps,
            "receipts": len(first.get("receipt_hashes", [])),
            "receipt_sha256": first["receipt_sha256"],
            "result_sha256": first["result_sha256"],
        })
    golden_summary = {
        "total": len(trace_files),
        "passed": passed,
        "byte_identical": byte_identical,
        "divergences": len(trace_files) - byte_identical,
        "total_steps": total_steps,
        "total_receipts": total_receipts,
        "traces": trace_rows,
    }

    # MCP stdio contract: initialize + tools/list + savvy_plan call.
    py_mcp = mcp_call([sys.executable, "-m", "savvy.mcp_server"], root)
    rs_mcp = mcp_call([str(rust_bin), "mcp"], root)
    mcp = {
        "python": {k: v for k, v in py_mcp.items() if k != "plan_result"},
        "rust": {k: v for k, v in rs_mcp.items() if k != "plan_result"},
        "tools_match": py_mcp["tools"] == rs_mcp["tools"],
        "plan_result_match": py_mcp["plan_result"] == rs_mcp["plan_result"],
    }
    if not mcp["plan_result_match"]:
        mcp["python_plan_result"] = py_mcp["plan_result"]
        mcp["rust_plan_result"] = rs_mcp["plan_result"]

    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "rust-python-bench",
        "generated_at": utc_now(),
        "commit": git_head(root),
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_model": cpu_model(),
            "cpu_count": os.cpu_count(),
        },
        "inputs": py["inputs"],
        "method": {
            "timing": "batch averages: B batches of K calls, per-call average; "
                      "median and nearest-rank p95 over batches; "
                      "receipt_append and receipt_verify are single-call samples",
            "plan_parse": {"k": 500, "b": 40},
            "gate_classify": {"k": 200, "b": 40},
            "verify_geometry": {"k": 200, "b": 40},
            "perceive_diff": {"k": 1, "b": 30},
            "receipt_append": {"n": 200},
            "receipt_verify": {"n": 20, "records": 200},
        },
        "parity": parity,
        "stages": stages,
        "receipts_crosscore": {
            "python_chain_by_rust": py_chain_by_rust,
            "rust_chain_by_python": rust_chain_by_python,
            "tamper": tamper,
        },
        "golden_traces": golden_summary,
        "mcp_contract": mcp,
    }
    Path(args.out).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    print(json.dumps({
        "out": args.out,
        "core_parity_ok": parity["core_parity_ok"],
        "gate_rule_parity": {
            "match": parity["gate_rule_parity"]["match"],
            "rows": parity["gate_rule_parity"]["rows"],
            "identical": parity["gate_rule_parity"]["identical"],
            "decision_diffs": parity["gate_rule_parity"]["decision_diffs"],
            "reason_only_diffs": parity["gate_rule_parity"]["reason_only_diffs"],
            "by_category": parity["gate_rule_parity"]["by_category"],
        },
        "grammar_semantic_match": parity["grammar"]["semantic_sha256"]["match"],
        "grammar_action_match": parity["grammar"]["action_sha256"]["match"],
        "stages": stages,
        "python_chain_by_rust": py_chain_by_rust,
        "rust_chain_by_python": rust_chain_by_python,
        "tamper_all_rejected": tamper["all_rejected"],
        "golden": {k: golden_summary[k] for k in (
            "total", "passed", "byte_identical", "divergences",
            "total_steps", "total_receipts")},
        "mcp": {k: mcp[k] for k in ("tools_match", "plan_result_match")},
        "mcp_tools": py_mcp["tools"],
    }, indent=2))
    ok = (parity["core_parity_ok"] and py_chain_by_rust["ok"] and rust_chain_by_python["ok"]
          and tamper["all_rejected"] and golden_summary["passed"] == len(trace_files)
          and golden_summary["divergences"] == 0 and mcp["tools_match"]
          and mcp["plan_result_match"])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
