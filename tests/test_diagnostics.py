"""diagnostics tests: injected fakes only, no real binary, no capture, no network."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import diagnostics  # noqa: E402
from savvy.diagnostics import Check  # noqa: E402


class CheckTests(unittest.TestCase):
    def test_hint_defaults_to_empty(self):
        check = Check("x", "ok", "fine")
        self.assertEqual(check.hint, "")


class PythonCheckTests(unittest.TestCase):
    def test_current_python_is_ok(self):
        self.assertEqual(diagnostics.check_python().status, "ok")

    def test_old_python_is_missing(self):
        with mock.patch.object(diagnostics.sys, "version_info", (3, 10, 4)):
            check = diagnostics.check_python()
        self.assertEqual(check.status, "missing")
        self.assertIn("3.11", check.hint)


class RustBinaryTests(unittest.TestCase):
    def _fake_binary(self) -> str:
        handle, path = tempfile.mkstemp(suffix=".exe")
        os.close(handle)
        self.addCleanup(os.unlink, path)
        return path

    def test_default_path_is_under_repo_rust_release(self):
        path = diagnostics._default_rust_binary()
        self.assertEqual(path.parent, diagnostics.REPO_ROOT / "rust" / "target" / "release")

    def test_nonexistent_path_is_missing_without_running(self):
        with mock.patch.object(diagnostics.subprocess, "run") as run:
            check = diagnostics.check_rust_binary(str(Path(tempfile.gettempdir()) / "no-such-savvy-xyz.exe"))
        self.assertEqual(check.status, "missing")
        run.assert_not_called()

    def test_exit_zero_is_ok_and_invocation_is_safe(self):
        binary = self._fake_binary()
        completed = subprocess.CompletedProcess([binary, "doctor"], 0, "ok", "")
        with mock.patch.object(diagnostics.subprocess, "run", return_value=completed) as run:
            check = diagnostics.check_rust_binary(binary)
        self.assertEqual(check.status, "ok")
        args, kwargs = run.call_args
        self.assertEqual(args[0], [binary, "doctor"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["timeout"], 10)

    def test_nonzero_exit_is_warn(self):
        binary = self._fake_binary()
        completed = subprocess.CompletedProcess([binary, "doctor"], 3, "", "boom")
        with mock.patch.object(diagnostics.subprocess, "run", return_value=completed):
            check = diagnostics.check_rust_binary(binary)
        self.assertEqual(check.status, "warn")
        self.assertIn("3", check.detail)

    def test_timeout_is_warn(self):
        binary = self._fake_binary()
        with mock.patch.object(
            diagnostics.subprocess, "run", side_effect=subprocess.TimeoutExpired(binary, 10)
        ):
            check = diagnostics.check_rust_binary(binary)
        self.assertEqual(check.status, "warn")
        self.assertIn("timed out", check.detail)

    def test_os_error_is_warn(self):
        binary = self._fake_binary()
        with mock.patch.object(diagnostics.subprocess, "run", side_effect=OSError("not executable")):
            check = diagnostics.check_rust_binary(binary)
        self.assertEqual(check.status, "warn")


class VoiceCheckTests(unittest.TestCase):
    def test_mixed_availability(self):
        report = {"faster_whisper": True, "openwakeword": False, "transformers": True, "piper": False}
        checks = diagnostics.check_voice(available_fn=lambda: report)
        by_name = {check.name: check for check in checks}
        self.assertEqual(len(checks), 4)
        self.assertEqual(by_name["voice:faster-whisper"].status, "ok")
        self.assertEqual(by_name["voice:openwakeword"].status, "missing")
        self.assertEqual(by_name["voice:phonon"].status, "ok")
        self.assertEqual(by_name["voice:piper"].status, "missing")
        self.assertIn("voice-local", by_name["voice:openwakeword"].hint)
        self.assertIn("piper-tts", by_name["voice:piper"].hint)

    def test_all_present_has_no_missing(self):
        modules = ("faster_whisper", "openwakeword", "transformers", "piper")
        checks = diagnostics.check_voice(available_fn=lambda: {name: True for name in modules})
        self.assertTrue(all(check.status == "ok" for check in checks))

    def test_probe_exception_is_warn_not_crash(self):
        def boom():
            raise RuntimeError("broken install")

        checks = diagnostics.check_voice(available_fn=boom)
        self.assertEqual(len(checks), 4)
        self.assertTrue(all(check.status == "warn" for check in checks))


class DriverCheckTests(unittest.TestCase):
    def test_fake_probes_are_used(self):
        probes = {
            "uia": lambda: Check("driver:uia", "ok", "fake uia"),
            "screen": lambda: Check("driver:screen", "skip", "fake screen"),
        }
        checks = diagnostics.check_drivers(probes)
        self.assertEqual([check.name for check in checks], ["driver:uia", "driver:screen"])
        self.assertEqual([check.status for check in checks], ["ok", "skip"])

    def test_probe_exception_is_warn(self):
        def boom():
            raise OSError("no device")

        checks = diagnostics.check_drivers({"uia": boom})
        self.assertEqual(checks[0].status, "warn")

    def test_default_probes_are_capability_only(self):
        with mock.patch.object(diagnostics.importlib.util, "find_spec", return_value=None), \
                mock.patch.dict(os.environ, {"SAVVY_WDA_URL": "", "WDA_SERVER_URL": ""}):
            checks = diagnostics.check_drivers()
        by_name = {check.name: check for check in checks}
        self.assertEqual(set(by_name), {"driver:uia", "driver:browser", "driver:wda", "driver:screen"})
        self.assertEqual(by_name["driver:browser"].status, "missing")
        self.assertIn("playwright", by_name["driver:browser"].hint)
        self.assertEqual(by_name["driver:wda"].status, "skip")
        for check in checks:
            self.assertIn(check.status, diagnostics.STATUSES)


class ModelCheckTests(unittest.TestCase):
    def test_missing_cache_is_skip_not_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            checks = diagnostics.check_models(str(Path(tmp) / "does-not-exist"))
        self.assertEqual(len(checks), 3)
        self.assertTrue(all(check.status == "skip" for check in checks))
        self.assertTrue(all("download on demand" in check.hint for check in checks))

    def test_present_model_dirs_are_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "models--gradium--phonon-31m-en").mkdir()
            (cache / "models--Systran--faster-whisper-base").mkdir()
            checks = diagnostics.check_models(str(cache))
        by_name = {check.name: check for check in checks}
        self.assertEqual(by_name["model:phonon-31m-en"].status, "ok")
        self.assertEqual(by_name["model:faster-whisper"].status, "ok")
        self.assertEqual(by_name["model:openwakeword"].status, "skip")

    def test_hf_home_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "hub" / "models--dscripka--openWakeWord").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HF_HOME": tmp}):
                checks = diagnostics.check_models()
        by_name = {check.name: check for check in checks}
        self.assertEqual(by_name["model:openwakeword"].status, "ok")


class RunAllTests(unittest.TestCase):
    def _run_all(self, hf_home: str) -> dict:
        completed = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(diagnostics.subprocess, "run", return_value=completed), \
                mock.patch.dict(os.environ, {"HF_HOME": hf_home}):
            return diagnostics.run_all()

    def test_shape_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run_all(tmp)
        self.assertEqual(set(result), {"checks", "summary", "platform", "python"})
        self.assertEqual(result["platform"], sys.platform)
        self.assertEqual(set(result["summary"]), set(diagnostics.STATUSES))
        self.assertEqual(sum(result["summary"].values()), len(result["checks"]))
        tally = {status: 0 for status in diagnostics.STATUSES}
        for check in result["checks"]:
            tally[check["status"]] += 1
        self.assertEqual(result["summary"], tally)

    def test_json_out_returns_the_same_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(diagnostics.subprocess, "run", return_value=completed), \
                    mock.patch.dict(os.environ, {"HF_HOME": tmp}):
                self.assertEqual(diagnostics.run_all(json_out=True), diagnostics.run_all())

    def test_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._run_all(tmp), self._run_all(tmp))

    def test_no_heavy_module_is_imported(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._run_all(tmp)
        self.assertNotIn("torch", sys.modules)


class ExitCodeTests(unittest.TestCase):
    def _result(self, rust_status="ok", voice_status="missing"):
        checks = [
            Check("python", "ok", "3.12"),
            Check("rust-binary", rust_status, "binary"),
            Check("voice:piper", voice_status, "not importable"),
        ]
        summary = {status: 0 for status in diagnostics.STATUSES}
        for check in checks:
            summary[check.status] += 1
        return {
            "checks": [asdict(check) for check in checks],
            "summary": summary,
            "platform": "win32",
            "python": "3.12.0",
        }

    def test_zero_when_only_optional_is_missing(self):
        self.assertEqual(diagnostics._exit_code(self._result()), 0)

    def test_one_when_required_is_missing(self):
        self.assertEqual(diagnostics._exit_code(self._result(rust_status="missing")), 1)

    def test_zero_when_required_only_warns(self):
        self.assertEqual(diagnostics._exit_code(self._result(rust_status="warn")), 0)

    def test_empty_result_is_zero(self):
        self.assertEqual(diagnostics._exit_code({}), 0)


class CliTests(unittest.TestCase):
    def _result(self, rust_status="ok"):
        checks = [Check("python", "ok", "3.12"), Check("rust-binary", rust_status, "binary")]
        summary = {status: 0 for status in diagnostics.STATUSES}
        for check in checks:
            summary[check.status] += 1
        return {
            "checks": [asdict(check) for check in checks],
            "summary": summary,
            "platform": "win32",
            "python": "3.12.0",
        }

    def test_json_output_and_exit_code(self):
        result = self._result(rust_status="missing")
        buffer = io.StringIO()
        with mock.patch.object(diagnostics, "run_all", return_value=result), redirect_stdout(buffer):
            code = diagnostics.main(["--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(buffer.getvalue()), result)

    def test_table_output_mentions_every_check(self):
        result = self._result()
        buffer = io.StringIO()
        with mock.patch.object(diagnostics, "run_all", return_value=result), redirect_stdout(buffer):
            code = diagnostics.main([])
        output = buffer.getvalue()
        self.assertEqual(code, 0)
        for check in result["checks"]:
            self.assertIn(check["name"], output)
        self.assertIn("summary:", output)


if __name__ == "__main__":
    unittest.main()
