"""Live-CI evidence aggregation tests: hermetic, fake reports and receipts."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from savvy import cli, live_ci  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
import live_ci_verify  # noqa: E402

COMMIT = "a" * 40
PASSING = [("preflight", "pass"), ("perceive_screen", "pass"), ("receipts", "pass")]


def write_gate_run(directory: Path, platform: str, *, checks=None, passed=True,
                   receipts=True, receipts_field=None, tamper=False) -> Path:
    """Write a report.json + hash-chained receipts.jsonl like savvy live-gate."""
    directory.mkdir(parents=True, exist_ok=True)
    rows = [{"name": n, "status": s, "detail": "",
             "code": "receipts_verified" if n == "receipts" else "c",
             "evidence": "" if n == "receipts" else f"evidence-{n}"}
            for n, s in (checks or PASSING)]
    receipts_path = directory / "receipts.jsonl"
    if receipts:
        log = ReceiptLog(receipts_path)
        for row in rows:
            if row["name"] != "receipts":
                log.append("live_gate.check", {k: row[k] for k in
                                               ("name", "status", "code", "evidence")}
                           | {"platform": platform})
    report = {"platform": platform, "passed": passed,
              "receipts": ("/runner/temp/live-gate-out/receipts.jsonl"
                           if receipts_field is None else receipts_field),
              "checks": rows}
    path = directory / "report.json"
    path.write_text(json.dumps(report) + "\n", encoding="utf-8")
    if tamper and receipts:
        text = receipts_path.read_text(encoding="utf-8")
        receipts_path.write_text(text.replace('"status": "pass"', '"status": "fail"', 1),
                                 encoding="utf-8")
    return path


def write_all_platforms(root: Path, platforms=("linux", "macos", "windows"), **kw) -> Path:
    for platform in platforms:
        write_gate_run(root / f"live-ci-{platform}", platform, **kw)
    return root


def run_cli(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = live_ci.main(argv)
    return code, buf.getvalue()


def by_platform(bundle):
    return {p["platform"]: p for p in bundle["platforms"]}


class BundleTests(unittest.TestCase):
    def test_all_platforms_pass_and_receipt_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected")
            bundle = live_ci.verify_directory(
                root, metadata={"commit": COMMIT, "run_id": "42"})
            self.assertTrue(bundle["passed"])
            self.assertEqual((bundle["status"], bundle["missing"]), ("pass", []))
            self.assertEqual([p["platform"] for p in bundle["platforms"]],
                             ["linux", "macos", "windows"])
            for entry in bundle["platforms"]:
                self.assertEqual((entry["status"], entry["receipts_records"]), ("pass", 2))
                self.assertEqual(entry["counts"], {"pass": 3, "fail": 0, "skip": 0})
                self.assertEqual([len(entry[k]) for k in
                                  ("report_sha256", "receipts_sha256")], [64, 64])
            ok, message = verify(bundle["receipts"])
            self.assertTrue(ok, message)
            lines = Path(bundle["receipts"]).read_text(encoding="utf-8").splitlines()
            self.assertEqual([json.loads(line)["kind"] for line in lines],
                             ["live_ci.platform"] * 3 + ["live_ci.summary"])
            summary = json.loads(lines[-1])["payload"]
            self.assertEqual((summary["commit"], summary["run_id"]), (COMMIT, "42"))

    def test_receipts_only_report_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected",
                                       checks=[("receipts", "pass")])
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            for entry in bundle["platforms"]:
                self.assertTrue(any("no live gate check" in e for e in entry["errors"]),
                                entry["errors"])

    def test_all_skip_report_fails_closed_never_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(
                Path(tmp) / "collected",
                checks=[("preflight", "skip"), ("perceive_screen", "skip"),
                        ("receipts", "pass")])
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            self.assertEqual(bundle["status"], "fail")
            for entry in bundle["platforms"]:
                self.assertEqual(entry["status"], "fail")
                self.assertEqual(entry["counts"], {"pass": 1, "fail": 0, "skip": 2})
                self.assertTrue(any("no live gate check passed" in e
                                    for e in entry["errors"]), entry["errors"])

    def test_zero_test_report_fails_closed_never_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "collected"
            for platform in ("linux", "macos", "windows"):
                directory = root / f"live-ci-{platform}"
                directory.mkdir(parents=True)
                report = {"platform": platform, "passed": True, "receipts": "",
                          "checks": []}
                (directory / "report.json").write_text(json.dumps(report) + "\n",
                                                       encoding="utf-8")
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            self.assertEqual(bundle["status"], "fail")
            for entry in bundle["platforms"]:
                self.assertEqual(entry["status"], "fail")
                self.assertEqual(entry["checks"], [])
                self.assertTrue(any("no checks" in e for e in entry["errors"]),
                                entry["errors"])

    def test_failed_platform_bundle_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected")
            target = root / "live-ci-macos" / "live-ci-bundle.json"
            target.write_text(json.dumps({
                "version": 1, "passed": False, "status": "fail",
                "platforms": [{"platform": "macos", "status": "fail"}],
                "errors": ["gate exited 1"], "receipts_verified": True}) + "\n")
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            macos = by_platform(bundle)["macos"]
            self.assertIn("platform bundle did not pass (gate/wrapper exit)", macos["errors"])
            self.assertIn("gate exited 1", macos["errors"])
            linux = by_platform(bundle)["linux"]
            self.assertTrue(linux["passed"] if "passed" in linux else linux["status"] == "pass")

    def test_missing_platform_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected",
                                       platforms=("linux", "macos"))
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            self.assertEqual((bundle["status"], bundle["missing"]), ("fail", ["windows"]))
            windows = by_platform(bundle)["windows"]
            self.assertEqual(windows["status"], "fail")
            self.assertIn("missing platform report", windows["errors"][0])
            self.assertTrue(verify(bundle["receipts"])[0])

    def test_failed_check_and_tampered_report_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected")
            report = write_gate_run(root / "live-ci-windows", "windows",
                                    checks=[("preflight", "pass"), ("windows_uia", "fail")])
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            windows = by_platform(bundle)["windows"]
            self.assertEqual((windows["status"], windows["counts"]["fail"]), ("fail", 1))
            self.assertTrue(any("windows_uia" in e for e in windows["errors"]))
            data = json.loads(report.read_text(encoding="utf-8"))
            data["passed"], data["checks"][1]["status"] = True, "pass"
            report.write_text(json.dumps(data), encoding="utf-8")
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            self.assertTrue(any("do not match receipt records" in e
                                for e in by_platform(bundle)["windows"]["errors"]))

    def test_relabelled_platform_and_fake_receipts_check_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected", platforms=("linux", "macos"))
            write_gate_run(root / "live-ci-windows", "linux")
            target = root / "live-ci-windows" / "report.json"
            data = json.loads(target.read_text(encoding="utf-8"))
            data["platform"] = "windows"
            target.write_text(json.dumps(data), encoding="utf-8")
            bundle = live_ci.verify_directory(root)
            self.assertTrue(any("do not match receipt records" in e
                                for e in by_platform(bundle)["windows"]["errors"]))
            write_gate_run(root / "live-ci-windows", "windows",
                           checks=[("preflight", "skip"), ("receipts", "pass")])
            data = json.loads(target.read_text(encoding="utf-8"))
            data["checks"].append(data["checks"][-1])
            target.write_text(json.dumps(data), encoding="utf-8")
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            self.assertTrue(any("receipts check" in e
                                for e in by_platform(bundle)["windows"]["errors"]))

    def test_tampered_receipt_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected",
                                       platforms=("linux", "macos"))
            write_gate_run(root / "live-ci-windows", "windows", tamper=True)
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            windows = by_platform(bundle)["windows"]
            self.assertEqual(windows["status"], "fail")
            self.assertTrue(any("hash mismatch" in e for e in windows["errors"]))

    def test_missing_receipts_malformed_report_and_unknown_status_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "collected"
            write_gate_run(root / "live-ci-linux", "linux", receipts=False, receipts_field="")
            (root / "live-ci-macos").mkdir(parents=True)
            (root / "live-ci-macos" / "report.json").write_text("{not json", encoding="utf-8")
            write_gate_run(root / "live-ci-windows", "windows",
                           checks=[("preflight", "pass"), ("odd", "maybe")])
            entries = by_platform(live_ci.verify_directory(root))
            for platform, needle in (("linux", "receipts"), ("unknown", "unreadable"),
                                     ("windows", "invalid status")):
                self.assertTrue(any(needle in e for e in entries[platform]["errors"]))

    def test_missing_directory_and_unexpected_platform_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bundle.json"
            self.assertFalse(live_ci.verify_directory(Path(tmp) / "nope",
                                                      out_path=target)["passed"])
            self.assertFalse(json.loads(target.read_text(encoding="utf-8"))["passed"])
            root = Path(tmp) / "extra"
            write_all_platforms(root, platforms=("linux",))
            write_gate_run(root / "live-ci-plan9", "plan9")
            bundle = live_ci.verify_directory(root)
            self.assertFalse(bundle["passed"])
            self.assertEqual(by_platform(bundle)["plan9"]["status"], "fail")

    def test_receipt_failure_overwrites_bundle_as_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected")
            blocked = Path(tmp) / "blocked"
            blocked.mkdir()
            target = Path(tmp) / "bundle.json"
            bundle = live_ci.verify_directory(root, receipts_path=blocked, out_path=target)
            self.assertFalse(bundle["passed"])
            self.assertFalse(json.loads(target.read_text(encoding="utf-8"))["passed"])


class CliTests(unittest.TestCase):
    def test_report_json_output_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected")
            code, out = run_cli(["report", "--dir", str(root), "--json",
                                 "--commit", COMMIT, "--run-id", "7"])
            bundle = json.loads(out)
            self.assertEqual((code, bundle["passed"]), (0, True))
            self.assertEqual(bundle["metadata"], {"commit": COMMIT, "run_id": "7"})
            self.assertTrue(verify(bundle["receipts"])[0])
            partial = write_all_platforms(Path(tmp) / "partial", platforms=("linux",))
            code, out = run_cli(["report", "--dir", str(partial), "--json"])
            self.assertEqual((code, json.loads(out)["passed"]), (1, False))
            self.assertEqual(run_cli(["report", "--dir", str(root),
                                      "--run-url", "http://x"])[0], 2)

    def test_aggregate_missing_one_platform_exits_non_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            partial = write_all_platforms(Path(tmp) / "partial",
                                          platforms=("linux", "macos"))
            code, out = run_cli(["report", "--dir", str(partial), "--json"])
            self.assertEqual(code, 1)
            bundle = json.loads(out)
            self.assertFalse(bundle["passed"])
            self.assertEqual(bundle["missing"], ["windows"])
            self.assertEqual(by_platform(bundle)["windows"]["status"], "fail")

    def test_bad_arguments_fail_closed_and_cli_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_all_platforms(Path(tmp) / "collected")
            self.assertEqual(run_cli(["report", "--dir", str(root), "--commit", "zzz"])[0], 2)
            self.assertEqual(run_cli(["report", "--dir", str(root), "--require", ""])[0], 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(["live-ci", "report", "--dir", str(root), "--json"])
            self.assertEqual((code, json.loads(buf.getvalue())["passed"]), (0, True))
            self.assertEqual(run_cli([])[0], 2)


class WrapperTests(unittest.TestCase):
    class FakeRunner:
        def __init__(self, out_dir: Path, code=0):
            self.out_dir, self.code, self.calls = out_dir, code, []

        def __call__(self, argv, *, cwd, env, check):
            self.calls.append(list(argv))
            write_gate_run(self.out_dir, "linux")
            return SimpleNamespace(returncode=self.code)

    def test_gate_command_per_platform(self):
        linux = live_ci_verify.gate_command("linux", Path("out"))
        self.assertEqual((linux[0], linux[1].endswith("linux_live_gate.sh")), ("bash", True))
        for platform in ("macos", "windows"):
            argv = live_ci_verify.gate_command(platform, Path("out"))
            self.assertEqual(argv[1:4], ["-m", "savvy.live_gate", "--live"])
            self.assertEqual(argv[-2:], ["--out", "out"])
        self.assertEqual(live_ci_verify.main(["--platform", "plan9"]), 2)

    def test_wrapper_runs_gate_and_verifies_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "live-ci-out"
            runner = self.FakeRunner(out)
            code = live_ci_verify.main(["--platform", "linux", "--out", str(out)], run=runner)
            self.assertEqual((code, len(runner.calls)), (0, 1))
            self.assertTrue((out / "live-ci-bundle.json").is_file())
            self.assertTrue(verify(out / "live-ci-receipts.jsonl")[0])
            failing = Path(tmp) / "failing"
            code = live_ci_verify.main(["--platform", "linux", "--out", str(failing)],
                                       run=self.FakeRunner(failing, code=1))
            self.assertEqual(code, 1)
            saved = json.loads((failing / "live-ci-bundle.json").read_text("utf-8"))
            self.assertFalse(saved["passed"])
            self.assertIn("gate exited 1", saved["errors"][0])
            lines = (failing / "live-ci-receipts.jsonl").read_text("utf-8").splitlines()
            self.assertEqual(json.loads(lines[-1])["payload"]["status"], "fail")


if __name__ == "__main__":
    unittest.main()
