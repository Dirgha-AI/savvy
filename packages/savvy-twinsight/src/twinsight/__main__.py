from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .certify import build_certificate, load_signer
from .gate import build_baseline, compare, dataset_digest, integrity, load_baseline
from .report import failure_map
from .runner.client import (DEFAULT_MAX_TOKENS, PRESETS, TIERS, BudgetExceeded,
                            Runner, Synthetic, dump_tiers, error_record, manifest,
                            resolve_tiers, stratified_limit)

ROOT = Path("datasets")
RUNS = Path("runs")
REPORTS = Path("reports")


def _log(msg: str) -> None:
    print(msg, flush=True)


def cmd_build(a) -> int:
    from .pipeline import build

    t0 = time.time()
    seed_mode = getattr(a, "seed_mode", "offset")
    ds = build(a.pairs, Path(a.out), seed=a.seed, seed_mode=seed_mode,
               progress=lambda i, n: _log(f"  rendered {i * 2}/{n * 2} pages"))
    digest = dataset_digest(Path(a.out))
    meta = {
        "name": Path(a.out).name,
        "properties": sorted({t["property"] for t in ds.tasks}),
        "n_pairs": len(ds.tasks) // 2,
        "n_images": len(ds.tasks),
        "seed": a.seed,
        "seed_mode": seed_mode,
        "viewport": [1280, 720],
        "licence": "Apache-2.0",
        "digest": digest,
        "renderer": "chromium (playwright 1.65.3), bundled Liberation Sans, zero network",
    }
    Path(a.out, "dataset.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    _log(f"built {meta['n_pairs']} pairs / {meta['n_images']} images in {time.time() - t0:.1f}s")
    if ds.failures:
        _log(f"FAILED {len(ds.failures)} checks:")
        for f in ds.failures[:20]:
            _log("  " + f)
        return 1
    _log("all derivability, flip and network checks passed")
    return 0


def cmd_validate(a) -> int:
    from .generate.factory import build_pairs
    from .render.browser import Renderer
    from .validate import suite

    pairs = build_pairs(a.pairs, seed=a.seed, seed_mode=getattr(a, "seed_mode", "offset"))
    work = Path(a.out)
    with Renderer() as r:
        res = suite.run_all(r, pairs, Path(a.dataset) if a.dataset else work, work)
    ok = all(g["passed"] for g in res["gates"])
    for g in res["gates"]:
        _log(f"{'PASS' if g['passed'] else 'FAIL'}  {g['name']:<20} {g['detail']}")
    _log(f"pHash in-pair distance: median {res['phash']['median']} "
         f"min {res['phash']['min']} zero {res['phash']['n_zero']}")
    return 0 if ok else 1


def cmd_run(a) -> int:
    ds_dir = Path(a.dataset)
    tasks = [json.loads(l) for l in Path(ds_dir, "tasks.jsonl").read_text().splitlines() if l]
    # New selection/budget options are read via getattr so namespaces built by
    # older callers (cmd_all copies) keep working without every field present.
    max_tokens = getattr(a, "max_tokens", DEFAULT_MAX_TOKENS)
    limit = getattr(a, "limit", None)
    seed = getattr(a, "seed", 7)
    if max_tokens is None or max_tokens <= 0:
        _log(f"--max-tokens must be > 0, got {max_tokens!r}")
        return 2
    try:
        tiers = resolve_tiers(models=getattr(a, "models", None),
                              preset=getattr(a, "preset", None),
                              tiers=getattr(a, "tiers", None))
        selected = stratified_limit(tasks, limit, seed=seed)
    except ValueError as exc:
        _log(str(exc))
        return 2
    ds_meta = json.loads((ds_dir / "dataset.json").read_text())
    run_dir = RUNS / a.run_name
    run_dir.mkdir(parents=True, exist_ok=True)

    spent = 0.0
    runner = None
    if a.synthetic:
        engines = {f"synthetic_{a.synthetic}": Synthetic(a.synthetic)}
    else:
        runner = Runner(RUNS / "cache", max_usd=a.max_usd, dataset_dir=ds_dir,
                        max_tokens=max_tokens,
                        retry_sleep=getattr(a, "retry_sleep", 1.5))
        if not runner.available():
            _log("no OpenRouter API key found (set OPENROUTER_API_KEY): "
                 "cannot call models. Use --synthetic to exercise the pipeline "
                 "offline.")
            return 2
        engines = {t.key: runner for t in tiers}

    if getattr(a, "controls", False):
        from .validate.controls import A11yOracle, BlankCanvas, OCROnly
        engines = {**{c.name: c for c in (BlankCanvas(), OCROnly(), A11yOracle())},
                   **engines}

    preds = []
    stopped = None
    n_errors = 0
    tier_by_key = {t.key: t for t in tiers}
    for name, engine in engines.items():
        if stopped:
            break
        for i, t in enumerate(selected):
            tier = tier_by_key.get(name) or TIERS.get(name) or tiers[0]
            try:
                rec = engine.ask(tier, t)
            except BudgetExceeded as exc:
                stopped = str(exc)
                _log(f"stopped: {exc}")
                break
            except RuntimeError as exc:
                # One flaky/free-tier failure must not abort a multi-model
                # sweep: record it as an error prediction and continue. The
                # error is scored (unparseable) and gated, never hidden.
                n_errors += 1
                rec = error_record(tier, t, exc, max_tokens)
                _log(f"  ERROR {name} {t['id']}: {exc}")
            rec["engine"] = name
            rec["tier"] = name
            preds.append(rec)
            if i % 25 == 0:
                _log(f"  {name}: {i}/{len(selected)}")

    (run_dir / "predictions.jsonl").write_text(
        "\n".join(json.dumps(p) for p in preds), encoding="utf-8")
    spent = runner.estimated_usd if runner else 0.0
    pair_ids_per_property: dict[str, set[str]] = {}
    for t in selected:
        pair_ids_per_property.setdefault(t["property"], set()).add(t["pair_id"])
    selection = {
        "limit_pairs_per_property": limit,
        "seed": seed,
        "n_tasks_selected": len(selected),
        "pairs_per_property": {k: len(v) for k, v in sorted(pair_ids_per_property.items())},
    }
    man = manifest(ds_meta, list(engines), len(selected), tiers, spent,
                   bool(a.synthetic), max_tokens=max_tokens, selection=selection,
                   preset=getattr(a, "preset", None))
    man["partial"] = bool(stopped)
    man["stop_reason"] = stopped
    man["n_errors"] = n_errors
    (run_dir / "manifest.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
    _log(f"{len(preds)} predictions -> {run_dir / 'predictions.jsonl'}")
    if runner:
        _log(f"estimated spend ${spent:.4f} over {runner.calls} calls")
    if n_errors:
        _log(f"{n_errors} call(s) failed and were recorded as error predictions "
             f"(re-run the same command to retry only those; successes are cached)")
    return 3 if stopped else 0


def cmd_gate(a) -> int:
    ds_dir = Path(a.dataset)
    tasks = [json.loads(l) for l in (ds_dir / "tasks.jsonl").read_text().splitlines() if l]
    run_dir = REPORTS / a.run_name
    run_side = RUNS / a.run_name
    predictions_override = getattr(a, "predictions", None)
    manifest_override = getattr(a, "manifest", None)
    if predictions_override:
        pred_path = Path(predictions_override)
        manifest_path = Path(manifest_override) if manifest_override else pred_path.parent / "manifest.json"
    else:
        if not (run_side / "predictions.jsonl").exists() and (run_dir / "predictions.jsonl").exists():
            run_side = run_dir
        pred_path = run_side / "predictions.jsonl"
        manifest_path = run_side / "manifest.json"
    if not pred_path.is_file():
        _log(f"predictions not found: {pred_path}")
        return 2
    preds = [json.loads(l) for l in pred_path.read_text().splitlines() if l]
    meta = json.loads((ds_dir / "dataset.json").read_text())
    if manifest_path.exists():
        synthetic = bool(json.loads(manifest_path.read_text()).get("synthetic"))
    else:
        synthetic = bool(a.synthetic)
    meta.update({"run_name": a.run_name, "synthetic": synthetic,
                 "digest": dataset_digest(ds_dir)})

    if a.write_baseline:
        results = failure_map.score_all(preds, tasks)
        base = build_baseline(results, meta, integrity(preds))
        out = Path(a.write_baseline)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(base, indent=2), encoding="utf-8")
        _log(f"baseline written -> {out}")
        return 0

    if not a.baseline:
        _log("provide --baseline <file> to compare, or --write-baseline <file> to record one")
        return 2

    baseline = load_baseline(Path(a.baseline))
    results = failure_map.score_all(preds, tasks)
    verdict = compare(results, baseline, meta, integrity(preds),
                      tolerance=a.tolerance, integrity_rules=not a.no_integrity)

    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "gate.json").write_text(json.dumps(verdict, indent=2), encoding="utf-8")

    for c in verdict["checks"]:
        if not c["ok"] or a.verbose:
            _log(f"{'FAIL' if not c['ok'] else 'ok  '}  {c['scope']:<28} {c['detail']}")
    if verdict["status"] == "fail":
        _log(f"GATE FAILED: {verdict['counts']['failing']} of {verdict['counts']['checks']} "
             f"checks -> {run_dir / 'gate.json'}")
        return 1
    _log(f"gate passed: {verdict['counts']['checks']} checks within "
         f"{a.tolerance:.0%} tolerance -> {run_dir / 'gate.json'}")
    return 0


def cmd_certify(a) -> int:
    verdict = json.loads(Path(a.gate).read_text(encoding="utf-8"))
    config = json.loads(Path(a.config).read_text(encoding="utf-8"))
    fmt = getattr(a, "format", "certificate")
    signer = None
    pubkey = None
    key_id = a.key_id
    if a.sign_key:
        try:
            if fmt == "evaluation-verdict":
                from .outcome import load_hex_signer

                signer, derived_key_id, pubkey = load_hex_signer(Path(a.sign_key))
                if key_id == "default":
                    key_id = derived_key_id
            else:
                signer = load_signer(Path(a.sign_key))
        except Exception as exc:
            _log(f"cannot load signing key: {exc}")
            return 2
    else:
        _log(f"WARNING: issuing UNSIGNED {fmt} (no --sign-key)")
    try:
        if fmt == "evaluation-verdict":
            from .outcome import build_evaluation_verdict

            cert = build_evaluation_verdict(verdict, config, key_id=key_id, signer=signer,
                                            pubkey=pubkey, expires_days=a.expires_days)
        else:
            cert = build_certificate(verdict, config, key_id=key_id, signer=signer,
                                     expires_days=a.expires_days)
    except ValueError as exc:
        _log(f"REFUSED: {exc}")
        return 1
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cert, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _log(f"{fmt} -> {out} (configHash {cert['configHash'][:12]}..., "
         f"signatures={len(cert['signatures'])})")
    return 0


def cmd_manifest(a) -> int:
    from .manifest import build_manifest, write_manifest

    ds_dir = Path(a.dataset)
    manifest = build_manifest(ds_dir)
    out = write_manifest(ds_dir, manifest, out=Path(a.out) if a.out else None)
    _log(f"manifest -> {out} ({manifest['counts']['files']} files, "
         f"{manifest['counts']['images']} images, digest {manifest['digest'][:16]}...)")
    return 0


def cmd_verify_manifest(a) -> int:
    from .manifest import verify_manifest

    result = verify_manifest(Path(a.dataset), Path(a.manifest) if a.manifest else None)
    if result["ok"]:
        _log(f"manifest ok: {result['checked']} files verified, digest {result['digest'][:16]}...")
        return 0
    for err in result["errors"]:
        _log(f"FAIL  {err}")
    _log(f"manifest verification failed: {len(result['errors'])} error(s)")
    return 1


def cmd_audit_sample(a) -> int:
    from .audit import sample as sampler
    from .audit import sheet

    payload, keydoc = sampler.sample(Path(a.dataset), per_property=a.per_property,
                                     seed=a.seed, prior=Path(a.prior) if a.prior else None,
                                     overlap=a.overlap)
    out = Path(a.out)
    payload_path, key_path = sampler.write(payload, keydoc, out)
    sheet_path = sheet.build(payload, out / "review_sheet.html", limit=a.limit,
                             dataset_dir=Path(a.dataset))
    invalid = sum(1 for v in keydoc["pairs"].values() if not v["oracle_valid"])
    _log(f"sampled {len(payload['pairs'])} pairs across "
         f"{len({p['property'] for p in payload['pairs']})} properties")
    _log(f"oracle-invalid pairs: {invalid}")
    _log(f"{payload_path}\n{key_path}\n{sheet_path}  ({sheet_path.stat().st_size // 1024} KB)")
    _log("send only review_sheet.html to raters; keep audit_key.json until all sheets return")
    return 0


def cmd_audit_score(a) -> int:
    from .audit import score as scorer

    key = json.loads(Path(a.key).read_text(encoding="utf-8"))
    ann = scorer.load_annotations(Path(a.annotations))
    ann2 = scorer.load_annotations(Path(a.annotations_r2)) if a.annotations_r2 else None
    summary = scorer.score(key, ann, ann2)
    out = scorer.write(summary, Path(a.out))
    _log(f"{summary['gate_status']}: {summary['n_annotated']}/{summary['n_sampled']} annotated, "
         f"clean {summary['clean_render_rate']:.3f}, "
         f"oracle agreement {summary['oracle_agreement']:.3f}")
    for r in summary["gate_reasons"]:
        _log("  " + r)
    if summary["disagreements"]:
        _log(f"  {len(summary['disagreements'])} disagreements -> {out}")
    _log(f"summary -> {out}")
    return 0 if summary["gate_status"] == "PASS" else 1


def _primary_boxes(img_dir: Path, pair_id: str):
    boxes = []
    for suffix in ("", "-t"):
        dom_path = img_dir / f"{pair_id}{suffix}.dom.json"
        box = None
        if dom_path.exists():
            dom = json.loads(dom_path.read_text(encoding="utf-8"))
            prim = next((a for a in dom.get("actions") or []
                         if a.get("kind") == "primary" and a.get("bbox", {}).get("h", 0) > 0), None)
            if prim:
                b = prim["bbox"]
                box = (b["x"], b["y"], b["w"], b["h"])
        boxes.append(box)
    return tuple(boxes)


def cmd_report(a) -> int:
    from .report.gallery import pair_sheet

    ds_dir = Path(a.dataset)
    tasks = [json.loads(l) for l in Path(ds_dir, "tasks.jsonl").read_text().splitlines() if l]
    run_dir = RUNS / a.run_name
    if not (run_dir / "predictions.jsonl").exists() and (REPORTS / a.run_name / "predictions.jsonl").exists():
        run_dir = REPORTS / a.run_name
    preds = [json.loads(l) for l in (run_dir / "predictions.jsonl").read_text().splitlines() if l]
    meta = json.loads(Path(ds_dir, "dataset.json").read_text())

    results = failure_map.score_all(preds, tasks)
    out = REPORTS / a.run_name
    meta.update({
        "run_name": a.run_name,
        "synthetic": bool(a.synthetic),
        "models": list(results.keys()),
        "properties": meta.get("properties", []),
        "n_images": meta.get("n_images", len(tasks)),
    })
    path = failure_map.write(results, out, meta)

    # gallery: worst pairs for the weakest non-control tier
    candidates = {k: v for k, v in results.items() if not k.startswith("control_")} or results
    worst_tier = min(candidates, key=lambda k: candidates[k]["overall"].pair_accuracy)
    by_pair: dict[str, dict] = {}
    tmeta = {t["id"]: t for t in tasks}
    for p in preds:
        if p.get("tier") != worst_tier:
            continue
        t = tmeta[p["task_id"]]
        by_pair.setdefault(t["pair_id"], {})[t["variant"]] = (p["pred"], t["ground_truth"])
    failures = [(pid, v) for pid, v in by_pair.items()
                if v.get("base") and v.get("twin") and v["base"][0] != v["base"][1]
                and v["twin"][0] != v["twin"][1]]
    img_dir = ds_dir / "images"
    count = 0
    for pid, v in failures[: a.gallery]:
        prop = tmeta.get(f"{pid}", {}).get("property") or tmeta.get(f"{pid}-t", {}).get("property")
        pair_sheet(img_dir / f"{pid}.png", img_dir / f"{pid}-t.png",
                   out / "gallery" / f"{count:02d}-{pid}.png", f"{prop} - {pid}",
                   "both frames answered incorrectly under this tier",
                   v["base"][0], v["twin"][0], v["base"][1], v["twin"][1],
                   boxes=_primary_boxes(img_dir, pid))
        count += 1
    _log(f"failure map -> {path}")
    _log(f"gallery: {count} pairs under {out / 'gallery'}")
    return 0


def cmd_all(a) -> int:
    """One command, no key: rebuild, gate, synthetic run, failure map, review sheet."""
    a.out = a.dataset
    rc = cmd_build(a)
    if rc:
        return rc
    a.out = "runs/validation"
    rc = cmd_validate(a)
    if rc:
        return rc
    rc = cmd_run(a)
    if rc:
        return rc
    report_args = argparse.Namespace(**vars(a))
    report_args.synthetic = bool(a.synthetic)
    rc = cmd_report(report_args)
    if rc:
        return rc
    return cmd_audit_sample(argparse.Namespace(
        dataset=a.dataset, per_property=a.audit_pairs, seed=42, prior=None, overlap=0,
        limit=None, out=str(REPORTS / a.run_name / "audit")))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="twinsight", description="TwinSight benchmark pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--pairs", type=int, default=30, help="pairs per property")
        sp.add_argument("--seed", type=int, default=7)
        sp.add_argument("--seed-mode", choices=["offset", "hashed"], default="offset",
                        help="seed derivation mode: offset (legacy v0.3) or hashed (SHA-256 zero-overlap)")
        sp.add_argument("--dataset", default="datasets/twinsight-v0.3")

    al = sub.add_parser("all", help="offline demo: build, validate, synthetic run, "
                                    "failure map and review sheet, one command, no key")
    common(al)
    al.add_argument("--run-name", default="demo")
    al.add_argument("--synthetic", choices=["grounded", "prior_biased", "blind"],
                    default="blind")
    al.add_argument("--controls", action="store_true", default=True,
                    help="control arms are always included")
    al.add_argument("--tiers", nargs="*")
    al.add_argument("--models", nargs="*",
                    help="custom OpenRouter model IDs (overrides --preset/--tiers)")
    al.add_argument("--preset", choices=sorted(PRESETS),
                    help="model preset; free-vlm = the three free OpenRouter VLMs")
    al.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    al.add_argument("--limit", type=int, default=None,
                    help="stratified sample: pairs per property for the run step")
    al.add_argument("--retry-sleep", type=float, default=1.5)
    al.add_argument("--max-usd", type=float, default=None)
    al.add_argument("--gallery", type=int, default=6)
    al.add_argument("--audit-pairs", type=int, default=10)
    al.set_defaults(fn=cmd_all)

    b = sub.add_parser("build", help="render pairs and derive tasks")
    common(b)
    b.add_argument("--out", default="datasets/twinsight-v0.3")
    b.set_defaults(fn=cmd_build)

    v = sub.add_parser("validate", help="run validation gates")
    common(v)
    v.add_argument("--out", default="runs/validation")
    v.set_defaults(fn=cmd_validate)

    r = sub.add_parser("run", help="query models")
    r.add_argument("--dataset", default="datasets/twinsight-v0.3")
    r.add_argument("--run-name", default="pilot")
    r.add_argument("--tiers", nargs="*",
                   help="tier keys (see `tiers`); default: the standard paid tiers")
    r.add_argument("--models", nargs="*",
                   help="custom OpenRouter model IDs, space/comma separated "
                        "(overrides --preset and --tiers; known models keep their "
                        "verified provider pin, others run unpinned but recorded)")
    r.add_argument("--preset", choices=sorted(PRESETS),
                   help="model preset; free-vlm = the three free OpenRouter VLMs")
    r.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS,
                   help=f"completion budget per call (default {DEFAULT_MAX_TOKENS})")
    r.add_argument("--limit", type=int, default=None,
                   help="stratified sample: pairs per property (both frames kept); "
                        "omit for the full dataset")
    r.add_argument("--seed", type=int, default=7,
                   help="seed for --limit stratified sampling")
    r.add_argument("--retry-sleep", type=float, default=1.5,
                   help="base backoff seconds between retries (default 1.5)")
    r.add_argument("--synthetic", choices=["grounded", "prior_biased", "blind"])
    r.add_argument("--controls", action="store_true",
                   help="also run the three control arms (blank, OCR-only, a11y tree)")
    r.add_argument("--max-usd", type=float, default=None,
                   help="hard spend ceiling for this run; cached calls still count as free")
    r.set_defaults(fn=cmd_run)

    g = sub.add_parser("gate", help="compare a run against a baseline and fail on regression")
    g.add_argument("--dataset", default="datasets/twinsight-v0.3")
    g.add_argument("--run-name", default="pilot")
    g.add_argument("--baseline", help="baseline json to compare against")
    g.add_argument("--write-baseline", help="record this run as a new baseline")
    g.add_argument("--tolerance", type=float, default=0.03,
                   help="allowed drop in pair accuracy before failing (default 0.03)")
    g.add_argument("--no-integrity", action="store_true",
                   help="skip serving-drift and parse-rate checks")
    g.add_argument("--synthetic", action="store_true")
    g.add_argument("--predictions", help="predictions.jsonl to gate (default: runs/<run-name>)")
    g.add_argument("--manifest", help="run manifest.json for --predictions")
    g.add_argument("--verbose", action="store_true")
    g.set_defaults(fn=cmd_gate)

    ce = sub.add_parser("certify", help="issue a deployment certificate from a passing gate report")
    ce.add_argument("--gate", required=True, help="gate.json verdict to certify")
    ce.add_argument("--config", required=True, help="provider/model config JSON to bind")
    ce.add_argument("--out", required=True, help="certificate output path")
    ce.add_argument("--sign-key", help="Ed25519 private key PEM (PKCS8); omit for unsigned")
    ce.add_argument("--key-id", default="default")
    ce.add_argument("--expires-days", type=int, default=365)
    ce.add_argument("--format", choices=["certificate", "evaluation-verdict"],
                    default="certificate",
                    help="certificate (ISO timestamps, base64) or evaluation-verdict "
                         "(integer-only EVALUATION_VERDICT envelope for Lokahi, hex signature)")
    ce.set_defaults(fn=cmd_certify)

    mf = sub.add_parser("manifest", help="write a per-file SHA-256 manifest with provenance")
    mf.add_argument("--dataset", default="datasets/twinsight-v0.3")
    mf.add_argument("--out", help="manifest output path (default: <dataset>/MANIFEST.json)")
    mf.set_defaults(fn=cmd_manifest)

    vm = sub.add_parser("verify-manifest", help="verify a dataset against its SHA-256 manifest")
    vm.add_argument("--dataset", default="datasets/twinsight-v0.3")
    vm.add_argument("--manifest", help="manifest path (default: <dataset>/MANIFEST.json)")
    vm.set_defaults(fn=cmd_verify_manifest)

    rep = sub.add_parser("report", help="score and render the failure map")
    rep.add_argument("--dataset", default="datasets/twinsight-v0.3")
    rep.add_argument("--run-name", default="pilot")
    rep.add_argument("--gallery", type=int, default=6)
    rep.add_argument("--synthetic", action="store_true")
    rep.set_defaults(fn=cmd_report)

    au = sub.add_parser("audit", help="blinded human audit of a sampled subset")
    asub = au.add_subparsers(dest="audit_cmd", required=True)

    s = asub.add_parser("sample", help="draw a stratified, blinded sample and build the sheet")
    s.add_argument("--dataset", default="datasets/twinsight-v0.3")
    s.add_argument("--per-property", type=int, default=10)
    s.add_argument("--seed", type=int, default=42)
    s.add_argument("--prior", help="previous audit_payload.json to overlap with")
    s.add_argument("--overlap", type=int, default=0,
                   help="pairs reused from --prior (e.g. 20 of 80 = 25%%)")
    s.add_argument("--limit", type=int, help="only embed this many pairs (smoke tests)")
    s.add_argument("--out", default="audit")
    s.set_defaults(fn=cmd_audit_sample)

    sc = asub.add_parser("score", help="score returned annotations and emit gate_status")
    sc.add_argument("--key", default="audit/audit_key.json")
    sc.add_argument("--annotations", required=True)
    sc.add_argument("--annotations-r2", help="second rater, for inter-rater kappa")
    sc.add_argument("--out", default="audit/audit_summary.json")
    sc.set_defaults(fn=cmd_audit_score)

    t = sub.add_parser("tiers", help="print the model tier table")
    t.set_defaults(fn=lambda a: (_log(dump_tiers()), 0)[1])

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
