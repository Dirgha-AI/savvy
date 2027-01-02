"""``savvy voice`` CLI tests: doctor, offline selftest and batch transcription."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy import cli, voice_cli  # noqa: E402
from savvy.onboarding import PASS, WARN, run_doctor  # noqa: E402
from savvy.receipts import verify  # noqa: E402


class VoiceDoctorTests(unittest.TestCase):
    def test_empty_env_reports_warnings_and_no_ready_backend(self):
        with mock.patch.object(voice_cli, "_module_available", return_value=False):
            result = voice_cli.run_voice_doctor(env={})
        checks = {c["name"]: c for c in result["checks"]}
        for name in ("tinyasr", "whisper-cpp", "faster-whisper", "sherpa-onnx", "tts"):
            self.assertIn(name, checks)
            self.assertEqual(checks[name]["status"], WARN, name)
        self.assertEqual(checks["realtime"]["status"], PASS)
        self.assertEqual(result["stt"], [])
        self.assertFalse(result["ready"])
        self.assertEqual(result["summary"]["fail"], 0)

    def test_tinyasr_is_ready_when_all_three_files_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "libtinyasr.so"
            model = Path(tmp) / "en-ru-uk.tzf"
            vad = Path(tmp) / "silero_vad.onnx"
            for path in (lib, model, vad):
                path.write_bytes(b"x")
            env = {"SAVVY_TINYASR_LIB": str(lib), "SAVVY_TINYASR_MODEL": str(model),
                   "SAVVY_TINYASR_VAD": str(vad)}
            result = voice_cli.run_voice_doctor(env=env)
        checks = {c["name"]: c for c in result["checks"]}
        self.assertEqual(checks["tinyasr"]["status"], PASS)
        self.assertIn("en-ru-uk.tzf", checks["tinyasr"]["detail"])
        self.assertEqual(result["stt"], ["tinyasr"])
        self.assertTrue(result["ready"])

    def test_partially_configured_tinyasr_warns_with_hint(self):
        result = voice_cli.run_voice_doctor(env={"SAVVY_TINYASR_LIB": "/nope/libtinyasr.so"})
        check = {c["name"]: c for c in result["checks"]}["tinyasr"]
        self.assertEqual(check["status"], WARN)
        self.assertIn("SAVVY_TINYASR_MODEL", check["detail"])
        self.assertIn("SAVVY_TINYASR_LIB", check["hint"])

    def test_realtime_lists_local_providers_ready(self):
        check = {c["name"]: c for c in voice_cli.run_voice_doctor(env={})["checks"]}["realtime"]
        self.assertEqual(check["status"], PASS)
        self.assertIn("hf-s2s", check["detail"])

    def test_format_voice_doctor_has_readable_lines(self):
        text = voice_cli.format_voice_doctor(voice_cli.run_voice_doctor(env={}))
        self.assertIn("Savvy voice doctor", text)
        self.assertIn("[WARN]", text)
        self.assertIn("Summary:", text)

    def test_doctor_cli_json_and_strict_exit_code(self):
        with mock.patch.object(voice_cli, "_module_available", return_value=False):
            empty = voice_cli.run_voice_doctor(env={})
        out = io.StringIO()
        with mock.patch.object(voice_cli, "run_voice_doctor", return_value=empty):
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["voice", "doctor", "--json"]), 0)
            payload = json.loads(out.getvalue())
            self.assertIn("checks", payload)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["voice", "doctor", "--strict"]), 1)

    def test_doctor_check_is_in_savvy_doctor(self):
        result = run_doctor(env={"SAVVY_HOME": "/tmp/none-savvy-home"}, platform_name="Linux")
        checks = {c["name"]: c for c in result["checks"]}
        self.assertIn("voice-tinyasr", checks)
        self.assertEqual(checks["voice-tinyasr"]["status"], WARN)


class VoiceSelftestTests(unittest.TestCase):
    def test_selftest_passes_offline(self):
        result = voice_cli.run_voice_selftest()
        self.assertTrue(result["ok"], result)
        names = [c["name"] for c in result["checks"]]
        self.assertEqual(names, ["spoken_no_denies", "spoken_yes_executes_once",
                                 "hesitation_fails_closed", "blocked_never_prompts",
                                 "barge_in_stops_playback", "receipts_verify"])
        self.assertTrue(all(c["ok"] for c in result["checks"]))

    def test_selftest_cli_json_and_receipts_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "receipts.jsonl"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["voice", "selftest", "--json", "--receipts", str(receipts)])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["ok"])
            ok, message = verify(receipts)
            self.assertTrue(ok, message)

    def test_selftest_cli_text_output(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["voice", "selftest"])
        self.assertEqual(code, 0)
        self.assertIn("PASS: voice gate", out.getvalue())


class VoiceTranscribeTests(unittest.TestCase):
    def test_missing_wav_is_a_typed_error(self):
        with self.assertRaises(voice_cli.VoiceCliError) as ctx:
            voice_cli.run_voice_transcribe("/nope/missing.wav")
        self.assertEqual(ctx.exception.code, "not_found")

    def test_auto_without_any_backend_fails_with_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            wav.write_bytes(b"RIFF")
            with mock.patch.object(voice_cli, "_module_available", return_value=False):
                with self.assertRaises(voice_cli.VoiceCliError) as ctx:
                    voice_cli.run_voice_transcribe(wav, env={})
        self.assertEqual(ctx.exception.code, "stt_unavailable")
        self.assertIn("SAVVY_TINYASR_LIB", str(ctx.exception))

    def test_transcribe_routes_to_the_chosen_adapter_and_closes_it(self):
        calls = []

        class FakeSTT:
            def transcribe(self, wav_path):
                calls.append(("transcribe", Path(wav_path).name))
                return "hello world"

            def close(self):
                calls.append(("close", None))

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            wav.write_bytes(b"RIFF")
            fake = FakeSTT()
            with mock.patch.object(voice_cli, "_build_stt",
                                   return_value=(fake, "tinyasr", fake.close)) as build:
                result = voice_cli.run_voice_transcribe(wav, stt="tinyasr", env={})
        self.assertEqual(result, {"ok": True, "backend": "tinyasr", "text": "hello world",
                                  "chars": 11})
        self.assertEqual(calls, [("transcribe", "a.wav"), ("close", None)])
        self.assertEqual(build.call_args.args[0], "tinyasr")

    def test_tinyasr_auto_selection_when_env_files_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "libtinyasr.so"
            model = Path(tmp) / "en-ru-uk.tzf"
            vad = Path(tmp) / "silero_vad.onnx"
            for path in (lib, model, vad):
                path.write_bytes(b"x")
            wav = Path(tmp) / "a.wav"
            wav.write_bytes(b"RIFF")
            env = {"SAVVY_TINYASR_LIB": str(lib), "SAVVY_TINYASR_MODEL": str(model),
                   "SAVVY_TINYASR_VAD": str(vad)}
            self.assertEqual(voice_cli._auto_stt(env), "tinyasr")

    def test_transcribe_cli_error_is_json_on_stderr(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["voice", "transcribe", "/nope/missing.wav", "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["code"], "not_found")

    def test_unknown_verb_is_argparse_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["voice", "bogus"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
