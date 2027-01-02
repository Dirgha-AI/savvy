"""Live-device / live-desktop CI verification: aggregate live-gate evidence.

Reads one ``report.json`` + ``receipts.jsonl`` per platform (what ``savvy
live-gate --live`` writes) from a collected evidence directory, verifies each
report is a passed live-gate report bound record-for-record to its
hash-chained receipt log, records per-platform status, evidence digests and
commit/run metadata, and emits a hash-chained verification receipt. Fails
closed on a missing platform, failed/malformed check or broken/mismatched
chain. Offline: no network, no OS probes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .receipts import ReceiptLog, verify

PASS, FAIL, SKIP = "pass", "fail", "skip"
VALID_STATUSES = frozenset({PASS, FAIL, SKIP})
DEFAULT_REQUIRED = ("linux", "macos", "windows")
_PLATFORM_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@dataclass
class PlatformResult:
    platform: str
    status: str = FAIL
    report_sha256: str = ""
    receipts_sha256: str = ""
    receipts_records: int = 0
    checks: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=lambda: {PASS: 0, FAIL: 0, SKIP: 0})
    errors: list[str] = field(default_factory=list)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_receipts(report_path: Path, raw: object) -> Path | None:
    """The gate's receipts path, or the same file relocated beside the report,
    confined to the report's own directory."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    base = report_path.parent.resolve()
    for candidate in (Path(raw), report_path.parent / raw,
                      report_path.parent / Path(raw).name,
                      report_path.parent / re.split(r"[\\/]", raw)[-1],
                      report_path.parent / "receipts.jsonl"):
        try:
            resolved = candidate.resolve()
            if resolved.parent == base and resolved.is_file():
                return resolved
        except (OSError, ValueError):
            continue
    return None


def _verify_receipts(path: Path | None) -> tuple[bool, str, int, str]:
    if path is None:
        return False, "receipts file missing", 0, ""
    try:
        digest = _sha256(path.read_bytes())
        ok, message = verify(path)
        records = sum(1 for line in path.read_text(encoding="utf-8").splitlines()
                      if line.strip())
    except Exception as exc:  # malformed JSON, bad encoding, unreadable file
        return False, f"receipts unreadable: {type(exc).__name__}: {exc}"[:200], 0, ""
    if not ok or records == 0:
        return False, message if not ok else "receipts chain is empty", 0, ""
    return True, message, records, digest


def _chain_checks(path: Path) -> Counter:
    """Multiset of (name, status, code, evidence, platform) live_gate.check records."""
    tuples: Counter = Counter()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("kind") != "live_gate.check":
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        tuples[(str(payload.get("name", "")), str(payload.get("status", "")),
                str(payload.get("code", "")), str(payload.get("evidence", "")),
                str(payload.get("platform", "")))] += 1
    return tuples


def evaluate_report(report_path: Path) -> PlatformResult:
    """Verify one live-gate report bound to its receipt chain; fail closed."""
    try:
        raw = report_path.read_bytes()
        report = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return PlatformResult("unknown",
                              errors=[f"report unreadable: {type(exc).__name__}: {exc}"[:200]])
    if not isinstance(report, dict):
        return PlatformResult("unknown", errors=["report is not a JSON object"])
    digest = _sha256(raw)
    platform = report.get("platform")
    if not isinstance(platform, str) or not _PLATFORM_RE.fullmatch(platform):
        return PlatformResult("unknown", report_sha256=digest,
                              errors=[f"invalid platform: {platform!r}"])
    result = PlatformResult(platform=platform, report_sha256=digest)
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        result.errors.append("report has no checks")
        checks = []
    for index, check in enumerate(checks):
        if not isinstance(check, dict) or not isinstance(check.get("name"), str) \
                or not check["name"]:
            result.errors.append(f"malformed check at index {index}")
            continue
        status = check.get("status")
        if status not in VALID_STATUSES:
            result.errors.append(f"invalid status for check {check['name']!r}: {status!r}")
            continue
        result.counts[status] += 1
        result.checks.append({"name": check["name"], "status": status,
                              "code": str(check.get("code", "")),
                              "evidence": str(check.get("evidence", ""))})
    if report.get("passed") is not True:
        result.errors.append("report does not declare passed")
    if result.counts[FAIL]:
        result.errors.append("failed checks: " + ", ".join(
            c["name"] for c in result.checks if c["status"] == FAIL))
    if result.counts[PASS] == 0:
        result.errors.append("no passing check")
    gate_checks = [c for c in result.checks if c["name"] != "receipts"]
    if not gate_checks:
        result.errors.append("report has no live gate checks")
    elif not any(c["status"] == PASS for c in gate_checks):
        result.errors.append("no live gate check passed")
    receipts_checks = [c for c in result.checks if c["name"] == "receipts"]
    if (len(receipts_checks) != 1 or result.checks[-1]["name"] != "receipts"
            or receipts_checks[0]["status"] != PASS
            or receipts_checks[0]["code"] != "receipts_verified"):
        result.errors.append("missing or invalid receipts check")
    receipts_path = _resolve_receipts(report_path, report.get("receipts"))
    ok, message, records, receipts_digest = _verify_receipts(receipts_path)
    result.receipts_sha256, result.receipts_records = receipts_digest, records
    if not ok:
        result.errors.append(f"receipts: {message}")
    else:
        try:
            body = result.checks[:-1] if receipts_checks else result.checks
            expected = Counter((c["name"], c["status"], c["code"], c["evidence"], platform)
                               for c in body)
            if expected != _chain_checks(receipts_path):
                result.errors.append("report checks do not match receipt records")
        except Exception as exc:
            result.errors.append(f"receipts unreadable: {type(exc).__name__}: {exc}"[:200])
    result.status = PASS if not result.errors else FAIL
    return result


def scan_reports(directory: Path) -> list[Path]:
    if not Path(directory).is_dir():
        return []
    return sorted(p for p in Path(directory).rglob("report.json") if p.is_file())


def build_bundle(directory: Path, *, required=None, metadata: dict | None = None) -> dict:
    """Verify every report under ``directory`` against the required platforms."""
    required_set = tuple(sorted(set(required or DEFAULT_REQUIRED)))
    results: dict[str, PlatformResult] = {}
    for report_path in scan_reports(directory):
        result = evaluate_report(report_path)
        prior = results.get(result.platform)
        if prior is not None:
            for entry in (result, prior):
                entry.errors.append("duplicate report for platform")
                entry.status = FAIL
        results[result.platform] = result
    missing = [p for p in required_set if p not in results]
    for bundle_path in sorted(Path(directory).rglob("live-ci-bundle.json")):
        try:
            payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            results.setdefault("unknown", PlatformResult(
                "unknown", errors=[f"platform bundle unreadable: {exc}"[:160]]))
            continue
        names = [e.get("platform") for e in payload.get("platforms", [])
                 if isinstance(e, dict)] if isinstance(payload, dict) else []
        for name in names or ["unknown"]:
            entry = results.get(str(name))
            if entry is None:
                results[str(name)] = PlatformResult(
                    str(name), errors=["platform bundle without a report"], status=FAIL)
                continue
            if payload.get("passed") is not True or payload.get("status") != PASS:
                entry.errors.append("platform bundle did not pass (gate/wrapper exit)")
                entry.status = FAIL
            if payload.get("receipts_verified") is not True:
                entry.errors.append("platform bundle receipts not verified")
                entry.status = FAIL
            for error in payload.get("errors") or []:
                entry.errors.append(str(error)[:160])
                entry.status = FAIL
    for platform in missing:
        results.setdefault(platform, PlatformResult(platform))
        if "missing platform report" not in results[platform].errors:
            results[platform].errors.append("missing platform report")
    for platform, result in results.items():
        if platform not in required_set:
            result.errors.append("unexpected platform: not in required set"); result.status = FAIL
    entries = [asdict(results[key]) for key in sorted(results)]
    passed = (bool(entries) and not missing
              and all(entry["status"] == PASS for entry in entries))
    return {"version": 1, "passed": passed, "status": PASS if passed else FAIL,
            "required": list(required_set), "missing": missing,
            "platforms": entries, "metadata": dict(metadata or {})}


def emit_receipts(receipts_path: Path, bundle: dict) -> tuple[bool, str]:
    """Append one hash-chained verification receipt per platform plus a summary."""
    try:
        log = ReceiptLog(receipts_path)
        for e in bundle["platforms"]:
            log.append("live_ci.platform", {
                "platform": e["platform"], "status": e["status"],
                "report_sha256": e["report_sha256"], "receipts_sha256": e["receipts_sha256"],
                "receipts_records": e["receipts_records"],
                "checks": e["counts"], "errors": len(e["errors"])})
        meta = bundle.get("metadata", {})
        run_url = str(meta.get("run_url", ""))
        log.append("live_ci.summary", {
            "status": bundle["status"], "required": list(bundle["required"]),
            "missing": list(bundle["missing"]), "commit": str(meta.get("commit", "")),
            "run_id": str(meta.get("run_id", "")),
            "platforms": [e["platform"] for e in bundle["platforms"]],
            "run_url_sha256": _sha256(run_url.encode("utf-8")) if run_url else ""})
        ok, message = verify(receipts_path)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]
    return (True, message) if ok else (False, message)


def _write_bundle(path: Path, bundle: dict) -> str:
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", "utf-8")
    except OSError as exc:
        return f"bundle write failed: {exc}"
    return ""


def verify_directory(directory: Path, *, required=None, metadata: dict | None = None,
                     receipts_path: Path | None = None, out_path: Path | None = None,
                     gate_exit: int | None = None) -> dict:
    """Check every platform report under ``directory`` and emit the bundle."""
    directory = Path(directory)
    bundle = build_bundle(directory, required=required, metadata=metadata)
    bundle["receipts"], bundle["receipts_verified"], problem, target = "", False, "", None
    if gate_exit not in (None, 0):
        bundle["errors"] = [f"gate exited {int(gate_exit)}"]
    if not directory.is_dir():
        bundle["errors"], problem = ["evidence directory missing"], "evidence directory missing"
    else:
        target = Path(receipts_path) if receipts_path else directory / "live-ci-receipts.jsonl"
        bundle["receipts"] = str(target)
    bundle["passed"] = bundle["passed"] and not problem and not bundle.get("errors")
    bundle["status"] = PASS if bundle["passed"] else FAIL
    if target is not None:
        if out_path is not None:
            problem = _write_bundle(out_path, bundle)  # pre-write before receipts
        if not problem:
            ok, message = emit_receipts(target, bundle)
            bundle["receipts_verified"] = ok
            if not ok:
                problem = message
                bundle["passed"], bundle["status"] = False, FAIL
    bundle["receipts_message"] = problem
    if out_path is not None:
        bundle["bundle_path"] = str(out_path)
        error = _write_bundle(out_path, bundle) if (problem or target is not None) else ""
        if error:
            bundle["passed"], bundle["status"] = False, FAIL
            bundle["receipts_message"] = error
    return bundle


def _parse_required(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_REQUIRED
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise ValueError("empty required platform list")
    if any(not _PLATFORM_RE.fullmatch(item) for item in items):
        raise ValueError(f"invalid platform names: {raw!r}")
    return tuple(sorted(set(items)))


def _parse_metadata(args) -> dict:
    meta: dict[str, str] = {}
    if args.commit:
        meta["commit"] = args.commit.strip().lower()
        if not _COMMIT_RE.fullmatch(meta["commit"]):
            raise ValueError("commit must be 7-40 lowercase hex characters")
    if args.run_id:
        meta["run_id"] = str(args.run_id).strip()
        if not _RUN_ID_RE.fullmatch(meta["run_id"]):
            raise ValueError("run id must be 1-64 of [A-Za-z0-9._-]")
    if args.run_url:
        meta["run_url"] = str(args.run_url).strip()
        if not meta["run_url"].startswith("https://") or len(meta["run_url"]) > 400:
            raise ValueError("run url must be an https URL under 400 chars")
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="savvy live-ci",
                                     description="Aggregate live-gate evidence (offline).")
    sub = parser.add_subparsers(dest="command")
    rep = sub.add_parser("report", help="verify collected reports and receipt logs")
    rep.add_argument("--dir", type=Path, required=True, help="collected evidence directory")
    rep.add_argument("--json", action="store_true", help="print the bundle as JSON")
    rep.add_argument("--out", type=Path, help="write the bundle JSON here")
    rep.add_argument("--receipts", type=Path, help="receipt log (default <dir>/live-ci-receipts.jsonl)")
    rep.add_argument("--require", default="", help="required platforms (default: linux,macos,windows)")
    rep.add_argument("--commit", default="", help="exact commit sha for run metadata")
    rep.add_argument("--run-id", default="", help="CI run id for run metadata")
    rep.add_argument("--run-url", default="", help="CI run URL (digest only in receipt)")
    args = parser.parse_args(argv)
    if args.command != "report":
        parser.print_help()
        return 2
    try:
        required, metadata = _parse_required(args.require or None), _parse_metadata(args)
    except ValueError as exc:
        text = (json.dumps({"passed": False, "status": FAIL, "error": str(exc)},
                           sort_keys=True) if args.json else f"live-ci: error: {exc}")
        print(text, file=sys.stdout if args.json else sys.stderr)
        return 2
    bundle = verify_directory(args.dir, required=required, metadata=metadata,
                              receipts_path=args.receipts, out_path=args.out)
    if args.json:
        print(json.dumps(bundle, indent=2, sort_keys=True))
    else:
        verdict = "PASSED" if bundle["passed"] else "FAILED"
        missing = ", ".join(bundle["missing"]) or "none"
        print(f"live-ci: {verdict} ({len(bundle['platforms'])} platform(s); missing: {missing})")
        for e in bundle["platforms"]:
            c = e["counts"]
            line = f"  [{e['status']}] {e['platform']}: {c['pass']} pass, {c['fail']} fail, {c['skip']} skip"
            print(line + ("; " + "; ".join(e["errors"]) if e["errors"] else ""))
    return 0 if bundle["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
