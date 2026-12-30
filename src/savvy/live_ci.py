"""Live-device / live-desktop CI verification: aggregate live-gate evidence.

Reads one ``report.json`` + ``receipts.jsonl`` per platform (the files
``savvy live-gate --live`` writes) from a collected evidence directory,
checks each report is a passed live-gate report, verifies every hash-chained
receipt log through :func:`savvy.receipts.verify`, records per-platform
status, evidence digests and the exact commit/run metadata when given, and
emits one hash-chained verification receipt. Fail closed on a missing
platform, a failed or malformed check, or a broken receipt chain. Offline:
no network, no OS probes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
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

    def to_dict(self) -> dict:
        return {"platform": self.platform, "status": self.status,
                "report_sha256": self.report_sha256,
                "receipts_sha256": self.receipts_sha256,
                "receipts_records": self.receipts_records, "checks": self.checks,
                "counts": self.counts, "errors": list(self.errors)}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    try:
        return _sha256(path.read_bytes())
    except OSError:
        return ""


def _resolve_receipts(report_path: Path, raw: object) -> Path | None:
    """Find the receipts file: the gate's path or the same file relocated
    beside the report by a CI artifact download."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    for candidate in (Path(raw), report_path.parent / raw,
                      report_path.parent / Path(raw).name,
                      report_path.parent / "receipts.jsonl"):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _verify_receipts(path: Path | None) -> tuple[bool, str, int, str]:
    if path is None:
        return False, "receipts file missing", 0, ""
    try:
        digest = _sha256_file(path)
        ok, message = verify(path)
        records = sum(1 for line in path.read_text(encoding="utf-8").splitlines()
                      if line.strip())
    except Exception as exc:  # malformed JSON, bad encoding, unreadable file
        return False, f"receipts unreadable: {type(exc).__name__}: {exc}"[:200], 0, ""
    if not ok:
        return False, message, records, digest
    if records == 0:
        return False, "receipts chain is empty", 0, digest
    return True, message, records, digest


def evaluate_report(report_path: Path) -> PlatformResult:
    """Verify one live-gate report and its receipt chain; fail closed."""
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
        failed = [c["name"] for c in result.checks if c["status"] == FAIL]
        result.errors.append("failed checks: " + ", ".join(failed))
    if result.counts[PASS] == 0:
        result.errors.append("no passing check")
    ok, message, records, receipts_digest = _verify_receipts(
        _resolve_receipts(report_path, report.get("receipts")))
    result.receipts_sha256, result.receipts_records = receipts_digest, records
    if not ok:
        result.errors.append(f"receipts: {message}")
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
    found = set(results)
    missing = [p for p in required_set if p not in found]
    for platform in missing:
        results[platform] = PlatformResult(platform, errors=["missing platform report"])
    for platform, result in results.items():
        if platform not in required_set:
            result.errors.append("unexpected platform: not in required set")
            result.status = FAIL
    entries = [results[key].to_dict() for key in sorted(results)]
    passed = (bool(entries) and not missing
              and all(entry["status"] == PASS for entry in entries))
    return {"version": 1, "passed": passed, "status": PASS if passed else FAIL,
            "required": list(required_set), "missing": missing,
            "platforms": entries, "metadata": dict(metadata or {})}


def emit_receipts(receipts_path: Path, bundle: dict) -> tuple[bool, str]:
    """Append one hash-chained verification receipt per platform plus a summary."""
    try:
        log = ReceiptLog(receipts_path)
        for entry in bundle["platforms"]:
            log.append("live_ci.platform", {
                "platform": entry["platform"], "status": entry["status"],
                "report_sha256": entry["report_sha256"],
                "receipts_sha256": entry["receipts_sha256"],
                "receipts_records": entry["receipts_records"],
                "checks": entry["counts"], "errors": len(entry["errors"])})
        meta = bundle.get("metadata", {})
        run_url = str(meta.get("run_url", ""))
        log.append("live_ci.summary", {
            "status": bundle["status"], "required": list(bundle["required"]),
            "missing": list(bundle["missing"]),
            "platforms": [entry["platform"] for entry in bundle["platforms"]],
            "commit": str(meta.get("commit", "")),
            "run_id": str(meta.get("run_id", "")),
            "run_url_sha256": _sha256(run_url.encode("utf-8")) if run_url else ""})
        ok, message = verify(receipts_path)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]
    return (True, message) if ok else (False, message)


def verify_directory(directory: Path, *, required=None, metadata: dict | None = None,
                     receipts_path: Path | None = None, out_path: Path | None = None,
                     gate_exit: int | None = None) -> dict:
    """Check every platform report under ``directory`` and emit the bundle."""
    directory = Path(directory)
    bundle = build_bundle(directory, required=required, metadata=metadata)
    if gate_exit not in (None, 0):
        bundle["errors"] = [f"gate exited {int(gate_exit)}"]
        bundle["passed"], bundle["status"] = False, FAIL
    bundle["receipts"], bundle["receipts_verified"] = "", False
    if not directory.is_dir():
        bundle["passed"], bundle["status"] = False, FAIL
        bundle["errors"] = ["evidence directory missing"]
        bundle["receipts_message"] = "evidence directory missing"
    else:
        target = (Path(receipts_path) if receipts_path is not None
                  else directory / "live-ci-receipts.jsonl")
        ok, message = emit_receipts(target, bundle)
        bundle["receipts"], bundle["receipts_verified"] = str(target), ok
        bundle["receipts_message"] = message
        if not ok:
            bundle["passed"], bundle["status"] = False, FAIL
    if out_path is not None:
        try:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(
                json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except OSError as exc:
            bundle["passed"], bundle["status"] = False, FAIL
            bundle["receipts_message"] = f"bundle write failed: {exc}"
        bundle["bundle_path"] = str(out_path)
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
        sha = args.commit.strip().lower()
        if not _COMMIT_RE.fullmatch(sha):
            raise ValueError("commit must be 7-40 lowercase hex characters")
        meta["commit"] = sha
    if args.run_id:
        run_id = str(args.run_id).strip()
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("run id must be 1-64 of [A-Za-z0-9._-]")
        meta["run_id"] = run_id
    if args.run_url:
        url = str(args.run_url).strip()
        if not url.startswith("https://") or len(url) > 400:
            raise ValueError("run url must be an https URL under 400 chars")
        meta["run_url"] = url
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy live-ci",
        description="Aggregate live-gate evidence across platforms (offline).")
    sub = parser.add_subparsers(dest="command")
    rep = sub.add_parser("report", help="verify collected reports and receipt logs")
    rep.add_argument("--dir", type=Path, required=True,
                     help="directory holding collected report.json/receipts.jsonl")
    rep.add_argument("--json", action="store_true", help="print the bundle as JSON")
    rep.add_argument("--out", type=Path, help="write the bundle JSON here")
    rep.add_argument("--receipts", type=Path,
                     help="receipt log (default <dir>/live-ci-receipts.jsonl)")
    rep.add_argument("--require", default="",
                     help="required platforms (default: linux,macos,windows)")
    rep.add_argument("--commit", default="", help="exact commit sha for run metadata")
    rep.add_argument("--run-id", default="", help="CI run id for run metadata")
    rep.add_argument("--run-url", default="", help="CI run URL (digest only in the receipt)")
    args = parser.parse_args(argv)
    if args.command != "report":
        parser.print_help()
        return 2
    try:
        required = _parse_required(args.require or None)
        metadata = _parse_metadata(args)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"passed": False, "status": FAIL, "error": str(exc)},
                             sort_keys=True))
        else:
            print(f"live-ci: error: {exc}", file=sys.stderr)
        return 2
    bundle = verify_directory(args.dir, required=required, metadata=metadata,
                              receipts_path=args.receipts, out_path=args.out)
    if args.json:
        print(json.dumps(bundle, indent=2, sort_keys=True))
    else:
        verdict = "PASSED" if bundle["passed"] else "FAILED"
        missing = ", ".join(bundle["missing"]) or "none"
        print(f"live-ci: {verdict} ({len(bundle['platforms'])} platform(s); "
              f"missing: {missing})")
        for entry in bundle["platforms"]:
            counts = entry["counts"]
            line = (f"  [{entry['status']}] {entry['platform']}: {counts['pass']} pass, "
                    f"{counts['fail']} fail, {counts['skip']} skip")
            if entry["errors"]:
                line += "; " + "; ".join(entry["errors"])
            print(line)
    return 0 if bundle["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
