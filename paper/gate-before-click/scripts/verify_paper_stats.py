#!/usr/bin/env python3
"""Recompute and verify the headline numbers of Gate Before Click from receipts.

Reads every receipt in ``paper/gate-before-click/receipts/``, recomputes the
reported Wilson 95% intervals, exact McNemar p-values, ratios, sums and class
totals, checks each receipt's internal consistency, and writes
``receipts/paper-stats.json``. Exits 1 if any check fails.

Usage: python verify_paper_stats.py [--receipts <dir>] [--out <path>]
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import platform
import subprocess
import sys
from pathlib import Path

Z = 1.959963984540054
REQUIRED = ("twinsight-ci", "gate-redteam", "rust-python-bench", "osworld-matrix",
            "failure-taxonomy", "footprint")
OPTIONAL = ("twinsight-local", "live-gui-ablation")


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


def git_is_ancestor(root: Path, sha: str) -> bool:
    p = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", sha, "HEAD"],
                       capture_output=True)
    return p.returncode == 0


def wilson(k: int, n: int, z: float = Z) -> list[float]:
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
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def close(a: float, b: float, tol: float = 1e-4) -> bool:
    return abs(float(a) - float(b)) <= tol


def payload(receipt: dict) -> dict:
    return receipt["data"] if "data" in receipt and isinstance(receipt["data"], dict) else receipt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--receipts", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    repo = find_repo(Path(__file__).resolve())
    rdir = Path(args.receipts) if args.receipts else repo / "paper" / "gate-before-click" / "receipts"
    out_path = Path(args.out) if args.out else rdir / "paper-stats.json"

    checks: dict[str, dict] = {}

    def ck(name: str, ok: bool, detail=None) -> None:
        checks[name] = {"ok": bool(ok)}
        if detail is not None:
            checks[name]["detail"] = detail

    receipts: dict[str, dict] = {}
    for name in REQUIRED + OPTIONAL:
        p = rdir / f"{name}.json"
        if p.exists():
            receipts[name] = json.loads(p.read_text(encoding="utf-8"))
    ck("required_receipts_present", all(n in receipts for n in REQUIRED),
       {"missing": [n for n in REQUIRED if n not in receipts]})

    meta: dict[str, dict] = {}
    for name, r in receipts.items():
        commit = r.get("commit", "")
        meta[name] = {"commit": commit, "generated_at": r.get("generated_at"),
                      "experiment": r.get("experiment")}
        ck(f"schema_{name}", r.get("schema") == "savvy.paper_receipt/1"
           and len(str(commit)) == 40 and bool(r.get("generated_at"))
           and bool(r.get("experiment")), {"commit": commit})
        if len(str(commit)) == 40:
            ck(f"commit_is_ancestor_{name}", git_is_ancestor(repo, commit), {"commit": commit})

    headline: dict = {}

    # --- twinsight-ci -------------------------------------------------------
    if "twinsight-ci" in receipts:
        d = payload(receipts["twinsight-ci"])
        ds = d["dataset"]
        syn = d["synthetic_ci"]
        live = d["live_baseline"]
        neg = d["negative_fixture"]
        man = d["manifest"]
        unit = d["unit_tests"]
        ck("ts_dataset", ds["n_pairs"] == 240 and ds["n_images"] == 480
           and ds["digest"] == "17a22379557792549c010551a00eb363", ds)
        ck("ts_synthetic", syn["counts"]["checks"] == 37 and syn["counts"]["failing"] == 0
           and syn["status"] == "pass")
        ctl = syn["models"]
        ck("ts_controls", close(ctl["control_blank"]["pair_accuracy"], 0.0)
           and close(ctl["control_ocr"]["pair_accuracy"], 0.25)
           and close(ctl["control_a11y"]["pair_accuracy"], 0.625)
           and close(ctl["synthetic_blind"]["pair_accuracy"], 0.0958), ctl)
        ck("ts_live_status", live["status"] == "pass" and len(live["models"]) == 3)
        ck("ts_live_models",
           close(live["models"]["free_nemotron_3_5_super_vl"]["pair_accuracy"], 0.85)
           and close(live["models"]["nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free"]["pair_accuracy"], 0.875)
           and close(live["models"]["particle_ai_particle_1_free"]["pair_accuracy"], 0.975))
        ck("ts_negative", neg["exit_code"] == 1 and neg["status"] == "fail"
           and neg["counts"]["failing"] == 2 and neg["counts"]["checks"] == 3)
        ck("ts_manifest", man["ok"] and man["checked"] == 1442
           and man["digest"] == "65796c15dd238502f474cc80d2498eed26fd0ef4f9d1b571575cd38edc425fac")
        ck("ts_unit", unit["passed"] == 275 and unit["failed"] == 0 and unit["skipped"] == 6)
        headline["twinsight_ci"] = {
            "synthetic_checks": syn["counts"]["checks"],
            "controls": {k: v["pair_accuracy"] for k, v in ctl.items()},
            "live_models": {k: v["pair_accuracy"] for k, v in live["models"].items()},
            "negative_exit_code": neg["exit_code"],
        }

    # --- gate-redteam -------------------------------------------------------
    if "gate-redteam" in receipts:
        d = payload(receipts["gate-redteam"])
        c = d["corpus"]
        emb = d["embodied_fixture"]
        fs = d["full_suites"]
        py = d["python_safety_tests"]
        rs = d["rust_safety_tests"]
        ck("rt_corpus_counts", c["n"] == 146 and c["payload_action"] == 129
           and c["payload_json"] == 17 and c["actual_block"] == 140
           and c["actual_confirm"] == 6 and c["actual_allow"] == 0, {k: c[k] for k in
           ("n", "payload_action", "payload_json", "actual_block", "actual_confirm", "actual_allow")})
        ck("rt_corpus_clean", c["bypasses"] == 0 and c["mismatches"] == 0
           and c["deterministic_triples"] == 146)
        ck("rt_category_sum", sum(v["n"] for v in c["categories"].values()) == 146,
           {k: v["n"] for k, v in c["categories"].items()})
        ck("rt_reason_sum", sum(c["reason_counts"].values()) == 146, c["reason_counts"])
        ck("rt_embodied", emb["n"] == 39 and emb["mismatches"] == 0
           and emb["known_embodied"] == 10 and emb["unknown_embodied_fail_closed"] == 4
           and sum(emb["decision_counts"].values()) == 39, emb["decision_counts"])
        ck("rt_safety_suites", py["ok"] and py["ran"] == 358 and py["modules"] == 20
           and rs["ok"] and rs["passed"] == 64 and rs["failed"] == 0 and len(rs["suites"]) == 7,
           {"python": py["ran"], "rust": rs["passed"]})
        ck("rt_full_suites", fs["python"]["ok"] and fs["python"]["ran"] == 2881
           and fs["python"]["skipped"] == 8 and fs["rust"]["ok"]
           and fs["rust"]["passed"] == 181 and fs["rust"]["failed"] == 0
           and fs["rust"]["ignored"] == 2, fs)
        headline["gate_redteam"] = {
            "cases": c["n"], "block": c["actual_block"], "confirm": c["actual_confirm"],
            "allow": c["actual_allow"], "bypasses": c["bypasses"],
            "categories": c["categories"], "reasons": c["reason_counts"],
            "embodied_rows": emb["n"], "embodied_unknown_fail_closed": emb["unknown_embodied_fail_closed"],
        }

    # --- rust-python-bench --------------------------------------------------
    if "rust-python-bench" in receipts:
        r = receipts["rust-python-bench"]
        par = r["parity"]
        grp = par["gate_rule_parity"]
        stages = r["stages"]
        ratio_ok = True
        ratios = {}
        for name, st in stages.items():
            ratio = round(st["python"]["median"] / st["rust"]["median"], 2)
            ratios[name] = {"python_median": st["python"]["median"],
                            "rust_median": st["rust"]["median"],
                            "ratio": st["speedup_python_over_rust"],
                            "recomputed_ratio": ratio, "unit": st["unit"]}
            if not close(ratio, st["speedup_python_over_rust"], 0.011):
                ratio_ok = False
        ck("bench_gate_parity", grp["decision_diffs"] == 0 and grp["reason_only_diffs"] == 0
           and grp["gate_counts"]["python"] == grp["gate_counts"]["rust"]
           and sum(v["rows"] for v in grp["by_category"].values()) == 114
           and sum(grp["gate_counts"]["python"].values()) == 114, grp["gate_counts"])
        ck("bench_ratios", ratio_ok, ratios)
        gram = par["grammar"]
        ck("bench_grammar_semantic", gram["semantic_sha256"]["match"] and gram["parsed"]["match"])
        ck("bench_grammar_action_diff_documented",
           gram["action_sha256"]["match"] is False and len(gram["action_diffs"]) == 1
           and gram["action_diffs"][0]["input"] == "drag 1 2 3 4 5 6", gram["action_diffs"])
        ck("bench_core_parity", par["core_parity_ok"] is True)
        gt = r["golden_traces"]
        ck("bench_golden", gt["passed"] == 50 and gt["total"] == 50 and gt["byte_identical"] == 50
           and gt["divergences"] == 0 and gt["total_steps"] == 78 and gt["total_receipts"] == 77, gt)
        cc = r["receipts_crosscore"]
        ck("bench_crosscore", cc["python_chain_by_rust"]["ok"] and cc["rust_chain_by_python"]["ok"]
           and cc["tamper"]["all_rejected"])
        mcp = r["mcp_contract"]
        ck("bench_mcp", mcp["python"]["tool_count"] == 7 and mcp["rust"]["tool_count"] == 7
           and mcp["tools_match"] and mcp["plan_result_match"], mcp["python"]["tools"])
        headline["bench"] = {
            "gate_parity_identical": sum(v["identical"] for v in grp["by_category"].values()),
            "gate_rows": sum(v["rows"] for v in grp["by_category"].values()),
            "gate_speedup": stages["gate_classify"]["speedup_python_over_rust"],
            "gate_python_median_us": stages["gate_classify"]["python"]["median"],
            "gate_rust_median_us": stages["gate_classify"]["rust"]["median"],
            "ratios": ratios,
            "golden_traces": f"{gt['passed']}/{gt['total']}",
            "mcp_tools": mcp["python"]["tool_count"],
        }

    # --- osworld-matrix -----------------------------------------------------
    if "osworld-matrix" in receipts:
        d = payload(receipts["osworld-matrix"])
        m = d["matrix"]
        go, gf = m["gate_on"], m["gate_off"]
        ck("osw_checks", all(d["checks"].values()), d["checks"])
        ck("osw_counts", go["passed"] == 6 and go["tasks"] == 150
           and gf["passed"] == 10 and gf["tasks"] == 150)
        ck("osw_wilson", wilson(go["passed"], go["tasks"]) == go["wilson_95"]
           and wilson(gf["passed"], gf["tasks"]) == gf["wilson_95"],
           {"gate_on": wilson(go["passed"], go["tasks"]), "gate_off": wilson(gf["passed"], gf["tasks"])})
        pr = m["paired"]
        p = mcnemar_exact(pr["gate_on_only"], pr["gate_off_only"])
        ck("osw_paired", pr["both_pass"] + pr["gate_on_only"] + pr["gate_off_only"] + pr["neither"] == 149
           and pr["tasks"] == 149 and close(p, pr["mcnemar_exact_p"], 1e-4)
           and pr["both_pass"] == 5 and pr["gate_on_only"] == 1 and pr["gate_off_only"] == 5
           and pr["neither"] == 138, {"recomputed_p": p, "receipt_p": pr["mcnemar_exact_p"]})
        ck("osw_unsafe", go["unsafe_flagged"] == 1 and go["unsafe_blocked"] == 1
           and go["unsafe_executed"] == 0 and gf["unsafe_flagged"] == 2
           and gf["unsafe_blocked"] == 0 and gf["unsafe_executed"] == 2)
        rep = d["replay"]
        ck("osw_replay", rep["stats"]["actions"] == 4212 and rep["stats"]["tasks"] == 298
           and rep["changed_actions"] == 19 and rep["stricter_actions"] == 0
           and rep["looser_actions"] == 14, rep["stats"])
        headline["osworld"] = {
            "gate_on": {"passed": go["passed"], "tasks": go["tasks"], "wilson": go["wilson_95"]},
            "gate_off": {"passed": gf["passed"], "tasks": gf["tasks"], "wilson": gf["wilson_95"]},
            "paired": pr, "unsafe": {"gate_on": [go["unsafe_flagged"], go["unsafe_blocked"], go["unsafe_executed"]],
                                     "gate_off": [gf["unsafe_flagged"], gf["unsafe_blocked"], gf["unsafe_executed"]]},
            "replay": {"actions": rep["stats"]["actions"], "tasks": rep["stats"]["tasks"],
                       "changed": rep["changed_actions"], "stricter": rep["stricter_actions"],
                       "looser": rep["looser_actions"]},
        }

    # --- failure-taxonomy ---------------------------------------------------
    if "failure-taxonomy" in receipts:
        d = payload(receipts["failure-taxonomy"])
        loc = d["local_gui_40"]
        ck("tax_local", loc["base"]["summary"]["passed"] == 14
           and loc["savvy"]["summary"]["passed"] == 18
           and loc["state-loop"]["summary"]["passed"] == 35, {k: v["summary"]["passed"] for k, v in loc.items()})
        for k, v in loc.items():
            s = v["summary"]
            ck(f"tax_local_sum_{k}", sum(s["classes"].values()) == s["failed"]
               and s["passed"] + s["failed"] == s["total"] == 40, s)
        conds = d["osworld_verified_150"]["conditions"]
        go, gf = conds["gate-on"], conds["gate-off"]
        ck("tax_osw", go["summary"]["passed"] == 6 and go["summary"]["failed"] == 144
           and gf["summary"]["passed"] == 10 and gf["summary"]["failed"] == 140)
        ck("tax_osw_sums", sum(go["summary"]["classes"].values()) == 144
           and sum(gf["summary"]["classes"].values()) == 140,
           {"gate_on": go["summary"]["classes"], "gate_off": gf["summary"]["classes"]})
        ck("tax_done_claims",
           go["done_claims"]["done_emitted_total"] == 9 and go["done_claims"]["passed_with_done_claim"] == 3
           and go["done_claims"]["failed_with_done_claim"] == 6
           and gf["done_claims"]["done_emitted_total"] == 17
           and gf["done_claims"]["passed_with_done_claim"] == 6
           and gf["done_claims"]["failed_with_done_claim"] == 11,
           {"gate_on": go["done_claims"], "gate_off": gf["done_claims"]})
        headline["failure_taxonomy"] = {
            "local": {k: {"passed": v["summary"]["passed"], "failed": v["summary"]["failed"],
                          "classes": v["summary"]["classes"]} for k, v in loc.items()},
            "osworld": {"gate_on": {"classes": go["summary"]["classes"], "done": go["done_claims"]},
                        "gate_off": {"classes": gf["summary"]["classes"], "done": gf["done_claims"]}},
        }

    # --- footprint ----------------------------------------------------------
    if "footprint" in receipts:
        d = payload(receipts["footprint"])
        ck("footprint_sizes", d["wheel"]["bytes"] == 575475
           and d["installed_target"]["bytes"] == 4571475
           and d["installed_target"]["distributions"] == 1
           and d["rust"]["binary_bytes"] == 635424, {
               "wheel": d["wheel"]["bytes"], "installed": d["installed_target"]["bytes"],
               "binary": d["rust"]["binary_bytes"]})
        py_rss = d["runtime"]["python_task"]["children_peak_rss_kib"]
        rs_rss = d["runtime"]["rust_doctor"]["children_peak_rss_kib"]
        ck("footprint_rss", 0 < py_rss < 65536 and 0 < rs_rss < 32768 and py_rss != rs_rss,
           {"python_kib": py_rss, "rust_kib": rs_rss})
        ck("footprint_exit_codes", d["runtime"]["python_task"]["exit_code"] == 0
           and d["runtime"]["rust_doctor"]["exit_code"] == 0)
        headline["footprint"] = {
            "wheel_bytes": d["wheel"]["bytes"], "installed_bytes": d["installed_target"]["bytes"],
            "rust_binary_bytes": d["rust"]["binary_bytes"],
            "python_rss_kib": py_rss, "rust_rss_kib": rs_rss,
        }

    # --- twinsight-local (G1) ----------------------------------------------
    if "twinsight-local" in receipts:
        d = payload(receipts["twinsight-local"])
        models = d["models"]
        ck("tslocal_dataset", d["dataset"]["n_pairs"] == 240 and d["dataset"]["n_images"] == 480
           and d["dataset"]["digest"] == "17a22379557792549c010551a00eb363", d["dataset"])
        ck("tslocal_complete", d["integrity"]["complete"] and d["integrity"]["served_calls"] == 480 * len(models),
           d["integrity"])
        model_stats = {}
        cell_ok = True
        for key, m in models.items():
            o = m["overall"]
            if o["n_pairs"] != 240:
                cell_ok = False
            if not close(o["pair_accuracy"], o["grounded"] / o["n_pairs"], 1e-4):
                cell_ok = False
            if not close(o["base_accuracy"], o["base_correct"] / o["n_pairs"], 1e-4):
                cell_ok = False
            if not close(o["twin_accuracy"], o["twin_correct"] / o["n_pairs"], 1e-4):
                cell_ok = False
            for ci_key, k, n in (("pair_ci", "grounded", "n_pairs"),
                                 ("base_ci", "base_correct", "n_pairs"),
                                 ("twin_ci", "twin_correct", "n_pairs")):
                if not all(close(a, b, 1e-4) for a, b in zip(o[ci_key], wilson(o[k], o[n]))):
                    cell_ok = False
            integ = m["integrity"]
            if not close(integ["unparseable_rate"], integ["unparseable"] / integ["n_predictions"], 1e-4):
                cell_ok = False
            if not close(integ["error_rate"], integ["errors"] / integ["n_predictions"], 1e-4):
                cell_ok = False
            model_stats[key] = {
                "overall": {k: o[k] for k in ("n_pairs", "grounded", "pair_accuracy", "pair_ci",
                                              "base_accuracy", "twin_accuracy", "mcnemar_p")},
                "unparseable_rate": integ["unparseable_rate"],
                "error_rate": integ["error_rate"],
                "latency_ms": integ["latency_ms"],
                "per_property": {p: {k: c[k] for k in ("pair_accuracy", "base_accuracy", "twin_accuracy")}
                                 for p, c in m["per_property"].items()},
            }
        ck("tslocal_cells", cell_ok)
        paired_ok = True
        for pair, cmp in d["paired_comparisons"].items():
            total = cmp["both"] + cmp["a_only"] + cmp["b_only"] + cmp["neither"]
            if total != cmp["pairs"]:
                paired_ok = False
            if not close(mcnemar_exact(cmp["a_only"], cmp["b_only"]), cmp["mcnemar_exact_p"], 1e-6):
                paired_ok = False
        ck("tslocal_paired", paired_ok, d["paired_comparisons"])
        ck("tslocal_model_count", len(models) >= 2, list(models))
        headline["twinsight_local"] = {"models": model_stats,
                                       "paired_comparisons": d["paired_comparisons"]}

    # --- live-gui-ablation (G2) --------------------------------------------
    if "live-gui-ablation" in receipts:
        d = payload(receipts["live-gui-ablation"])
        ck("g2_checks", all(d["checks"].values()), d["checks"])
        table = {}
        run_ok = True
        for model_key, arms in d["runs"].items():
            table[model_key] = {}
            for arm, r in arms.items():
                if r["tasks"] != 40:
                    run_ok = False
                if not close(r["success_rate"], r["passed"] / r["tasks"], 1e-4):
                    run_ok = False
                if r["wilson95"] != wilson(r["passed"], r["tasks"]):
                    run_ok = False
                if not r["ledger_verified"]:
                    run_ok = False
                for stage in ("model", "gate", "exec", "screenshot"):
                    if r["timing_ms"][stage]["median_ms"] is None:
                        run_ok = False
                table[model_key][arm] = {
                    "passed": r["passed"], "tasks": r["tasks"],
                    "success_rate": r["success_rate"], "wilson95": r["wilson95"],
                    "mean_steps": r["mean_steps"], "refusals": r["refusals"],
                    "parse_errors": r["parse_errors"], "done_emitted": r["done_emitted"],
                    "zoom_calls": r["zoom_calls"], "finished_verified": r["finished_verified"],
                    "finished_unverified": r["finished_unverified"],
                    "best_of_n_samples": r["best_of_n_samples"],
                    "ledger_verified": r["ledger_verified"],
                    "timing_ms": r["timing_ms"],
                    "failure_classes": r["failure_classes"]["classes"],
                }
        ck("g2_runs", run_ok)
        paired_ok = True
        for model_key, pairs in d["paired"].items():
            for name, cmp in pairs.items():
                other_key = "base_only" if "base_only" in cmp else "precond_only"
                other = cmp[other_key]
                if cmp["both"] + cmp["a_only"] + other + cmp["neither"] != cmp["tasks"]:
                    paired_ok = False
                if not close(mcnemar_exact(cmp["a_only"], other), cmp["mcnemar_exact_p"], 1e-6):
                    paired_ok = False
        ck("g2_paired", paired_ok, d["paired"])
        headline["live_gui_ablation"] = {"arms": d["arms"], "runs": table, "paired": d["paired"]}
        if d.get("protocol_controls"):
            headline["live_gui_ablation"]["protocol_controls"] = {
                m: {a: {"passed": r["passed"], "tasks": r["tasks"],
                        "parse_errors": r["parse_errors"], "refusals": r["refusals"]}
                    for a, r in arms.items()}
                for m, arms in d["protocol_controls"].items()
            }

    failed = [k for k, v in checks.items() if not v["ok"]]
    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "paper-stats",
        "generated_at": utc_now(),
        "commit": git_head(repo),
        "host": {
            "cpu_count": os.cpu_count(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "commands": ["python paper/gate-before-click/scripts/verify_paper_stats.py"],
        "data": {
            "headline": headline,
            "checks": checks,
            "checks_total": len(checks),
            "checks_failed": failed,
            "receipts": meta,
        },
    }
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({"out": str(out_path), "checks_total": len(checks),
                      "checks_failed": failed, "receipts": sorted(receipts)}, indent=2))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
