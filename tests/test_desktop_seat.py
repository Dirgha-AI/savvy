"""Desktop seat tests: hermetic, fake docker runner, no container or network."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import desktop_seat  # noqa: E402
from savvy.receipts import verify  # noqa: E402

STAGE_OF = {"build": "build", "create": "create", "start": "run", "rm": "destroy"}


class FakeRunner:
    """Stand-in for docker: records argv and fails or raises per stage."""

    def __init__(self, fail=(), raises=()):
        self.fail, self.raises, self.calls = set(fail), set(raises), []

    def __call__(self, argv, *, timeout):
        stage = STAGE_OF.get(argv[1], argv[1])
        self.calls.append((stage, list(argv), timeout))
        if stage in self.raises:
            raise RuntimeError(f"docker {stage} exploded")
        return (1 if stage in self.fail else 0), f"{stage} output\n"

    @property
    def order(self):
        return [stage for stage, _argv, _timeout in self.calls]


def by_name(report, name):
    return next(stage for stage in report.stages if stage.name == name)


def spec(tmp, seat_id="alpha"):
    return desktop_seat.seat_spec(seat_id, out=str(Path(tmp) / "out"))


class PlanTests(unittest.TestCase):
    def test_plan_is_a_networkless_per_seat_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            stages = desktop_seat.plan(spec(tmp))
            self.assertEqual([stage.name for stage in stages],
                             ["build", "create", "run", "destroy"])
            create = stages[1].argv
            self.assertEqual(create[:4], ("docker", "create", "--name", "savvy-seat-alpha"))
            for flag in ("--network", "none", "--cap-drop", "ALL",
                         "--security-opt", "no-new-privileges"):
                self.assertIn(flag, create)
            self.assertNotIn("--user", create)
            self.assertIn(b"none", b" ".join(arg.encode() for arg in create))
            self.assertIn("scripts/linux_live_gate.sh", create)
            self.assertTrue(all(isinstance(arg, str) for stage in stages
                                for arg in stage.argv))

    def test_invalid_id_or_image_is_rejected(self):
        for bad in ("Bad Id!", "../etc", "-lead", "", "a" * 40):
            with self.subTest(bad):
                if not bad:
                    continue  # empty means: mint a fresh random id
                with self.assertRaises(ValueError):
                    desktop_seat.seat_spec(bad)
        with self.assertRaises(ValueError):
            desktop_seat.seat_spec("ok", image="bad image; rm -rf /")
        self.assertRegex(desktop_seat.seat_spec().seat_id, r"^[a-z0-9-]+$")


class LifecycleTests(unittest.TestCase):
    def test_success_runs_every_stage_and_receipts_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "seat-receipts.jsonl"
            runner = FakeRunner()
            report = desktop_seat.run_lifecycle(
                spec(tmp), runner=runner, receipts_path=receipts)
            self.assertTrue(report.passed)
            self.assertEqual(runner.order, ["build", "create", "run", "destroy"])
            self.assertEqual(report.stages[-1].name, "receipts")
            self.assertEqual(report.stages[-1].exit_code, 0)
            ok, message = verify(receipts)
            self.assertTrue(ok, message)

    def test_failed_run_still_destroys_the_seat(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner(fail=("run",))
            report = desktop_seat.run_lifecycle(spec(tmp), runner=runner)
            self.assertFalse(report.passed)
            self.assertEqual(runner.order, ["build", "create", "run", "destroy"])
            self.assertEqual(by_name(report, "run").exit_code, 1)
            self.assertEqual(by_name(report, "destroy").exit_code, 0)

    def test_failed_build_never_creates_or_runs_a_seat(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner(fail=("build",))
            report = desktop_seat.run_lifecycle(spec(tmp), runner=runner)
            self.assertFalse(report.passed)
            self.assertEqual(runner.order, ["build"])

    def test_raising_runner_is_a_failed_stage_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner(raises=("run",))
            report = desktop_seat.run_lifecycle(spec(tmp), runner=runner)
            self.assertFalse(report.passed)
            self.assertEqual(by_name(report, "run").exit_code, 125)
            self.assertIn("docker run exploded", by_name(report, "run").detail)
            self.assertEqual(runner.order, ["build", "create", "run", "destroy"])


class CliTests(unittest.TestCase):
    def _run(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = desktop_seat.main(argv)
        return code, buf.getvalue()

    def test_dry_run_prints_the_plan_without_running_docker(self):
        with mock.patch.object(desktop_seat, "_docker",
                               side_effect=AssertionError("docker must not run")):
            code, out = self._run(["--id", "alpha"])
            down_code, down_out = self._run(["down", "--id", "alpha"])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out)
        self.assertIn("docker build", out)
        self.assertIn("docker start --attach savvy-seat-alpha", out)
        self.assertEqual(down_code, 0)
        self.assertIn("docker rm --force savvy-seat-alpha", down_out)

    def test_live_path_writes_seat_report_and_returns_verdict(self):
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(desktop_seat, "_docker", runner):
            code, out = self._run(["up", "--live", "--id", "cli", "--out", tmp])
            self.assertEqual(code, 0)
            self.assertIn("PASSED", out)
            saved = json.loads((Path(tmp) / "seat.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["passed"])
            self.assertEqual(saved["seat"], "savvy-seat-cli")
            self.assertTrue((Path(tmp) / "seat-receipts.jsonl").is_file())
            failing = FakeRunner(fail=("run",))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(desktop_seat, "_docker", failing):
            code, _ = self._run(["up", "--live", "--id", "cli", "--out", tmp])
            self.assertEqual(code, 1)

    def test_bad_id_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = self._run(["--id", "Bad Id!"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
