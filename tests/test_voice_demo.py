"""Offline tests for scripts/voice_demo.py: fakes only, no mic, no network.

The demo script is loaded by path (scripts/ is not a package) and every
backend is injected: a scripted capture, a stub STT and a stub TTS. The
actuator is a spy, so a blocked command reaching it would fail the test.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.audio_win import (  # noqa: E402
    BYTES_PER_SECOND,
    AudioDeviceError,
    FakeCapture,
)


def _load_demo():
    spec = importlib.util.spec_from_file_location(
        "voice_demo", ROOT / "scripts" / "voice_demo.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("voice_demo", module)
    spec.loader.exec_module(module)
    return module


demo = _load_demo()


class FakeSTT:
    def __init__(self, text: str) -> None:
        self.text = text
        self.audio_paths: list[str] = []

    def transcribe(self, audio_path: str) -> str:
        self.audio_paths.append(audio_path)
        return self.text


class FakeTTS:
    name = "fake-tts"

    def __init__(self) -> None:
        self.spoken: list[str] = []

    def synthesize(self, text: str) -> str:
        self.spoken.append(text)
        return "fake.wav"


class SpyActuator:
    """Records every action; a blocked command must never appear here."""

    def __init__(self) -> None:
        self.actions = []

    def act(self, action, element=None, point=None, **kwargs):
        self.actions.append(action)
        return SimpleNamespace(
            status="dry_run", command=f"{action.kind} {action.text}".strip()
        )


class NoMic:
    def read(self, nbytes: int) -> bytes:
        raise AudioDeviceError(None, "no microphone on this host")

    def close(self) -> None:
        pass


class VoiceDemoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.lines: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- capture ---------------------------------------------------------

    def test_capture_pcm_reads_the_requested_seconds(self) -> None:
        one_second = b"\x00\x01" * (BYTES_PER_SECOND // 2)
        capture = FakeCapture([one_second])
        pcm = demo.capture_pcm(capture, seconds=1)
        self.assertEqual(len(pcm), BYTES_PER_SECOND)
        self.assertEqual(pcm, one_second)

    def test_capture_pcm_stops_on_a_dry_device(self) -> None:
        self.assertEqual(demo.capture_pcm(FakeCapture([]), seconds=4), b"")

    # -- parse + gate ----------------------------------------------------

    def test_commands_parse_and_gate(self) -> None:
        spy = SpyActuator()
        executed, held = demo.handle_transcript(
            "click 10, 20\ntype hello world\nsay done\n", spy, out=self.lines.append
        )
        self.assertEqual((executed, held), (3, 0))
        self.assertEqual([a.kind for a in spy.actions], ["click", "type", "say"])
        self.assertTrue(any("risk=write" in line and "decision=allow" in line for line in self.lines))

    def test_blocked_credential_never_reaches_the_actuator(self) -> None:
        spy = SpyActuator()
        executed, held = demo.handle_transcript(
            "type password hunter2\n", spy, out=self.lines.append
        )
        self.assertEqual((executed, held), (0, 1))
        self.assertEqual(spy.actions, [])
        self.assertTrue(any("blocked (never reaches the actuator)" in line for line in self.lines))

    def test_confirm_surface_never_reaches_the_actuator(self) -> None:
        spy = SpyActuator()
        executed, held = demo.handle_transcript(
            "type send email to the team\n", spy, out=self.lines.append
        )
        self.assertEqual((executed, held), (0, 1))
        self.assertEqual(spy.actions, [])
        self.assertTrue(any("needs_approval" in line for line in self.lines))

    # -- end to end, fakes only -------------------------------------------

    def test_selftest_runs_the_pipeline_without_mic_or_models(self) -> None:
        tts = FakeTTS()
        rc = demo.run_demo(
            selftest=True,
            tts=tts,
            out_dir=self.tmp,
            player=lambda path, out: None,
            out=self.lines.append,
        )
        self.assertEqual(rc, 0)
        self.assertTrue((self.tmp / "demo.wav").exists())
        self.assertTrue(any(line.startswith("transcript:") for line in self.lines))
        self.assertTrue(any(line.startswith("command: click") for line in self.lines))
        self.assertEqual(len(tts.spoken), 1)

    def test_full_pipeline_with_injected_backends(self) -> None:
        capture = FakeCapture([b"\x00\x00" * (BYTES_PER_SECOND // 2)])
        stt = FakeSTT("click 10, 20")
        tts = FakeTTS()
        rc = demo.run_demo(
            capture=capture,
            stt=stt,
            tts=tts,
            out_dir=self.tmp,
            player=lambda path, out: None,
            out=self.lines.append,
        )
        self.assertEqual(rc, 0)
        self.assertTrue((self.tmp / "demo.wav").exists())
        self.assertTrue((self.tmp / "receipts.jsonl").exists())
        self.assertEqual(stt.audio_paths, [str(self.tmp / "demo.wav")])
        self.assertEqual(tts.spoken, ["Done. 1 command(s) ran in dry-run, 0 held by the gate."])
        self.assertTrue(capture.closed)

    def test_no_mic_exits_3(self) -> None:
        rc = demo.run_demo(
            capture=NoMic(),
            stt=FakeSTT("say done"),
            tts=FakeTTS(),
            out_dir=self.tmp,
            out=self.lines.append,
        )
        self.assertEqual(rc, demo.EXIT_NO_MIC)
        self.assertEqual(rc, 3)
        self.assertIn("no mic device", self.lines)

    def test_missing_stt_model_exits_4(self) -> None:
        capture = FakeCapture([b"\x00\x00" * (BYTES_PER_SECOND // 2)])
        rc = demo.run_demo(
            capture=capture,
            stt=None,
            stt_loader=lambda model_size, out: None,
            tts=FakeTTS(),
            out_dir=self.tmp,
            out=self.lines.append,
        )
        self.assertEqual(rc, demo.EXIT_NO_MODEL)
        self.assertEqual(rc, 4)


class LoadSttTests(unittest.TestCase):
    """sherpa-onnx is preferred (light, no torch); faster-whisper is fallback."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    class _GoodSherpa:
        def __init__(self):
            self.model_dir = "fake-sherpa-dir"
            self.loaded = False

        def _get_recognizer(self):
            self.loaded = True
            return object()

    class _BadSherpa:
        def __init__(self):
            raise RuntimeError("sherpa model files missing")

    def _faster(self, fail=False):
        calls = []

        class fake:
            def __init__(self, model_size="tiny"):
                calls.append(model_size)
                self.model_size = model_size
                self.loaded = False

            def _get_model(self):
                if fail:
                    raise RuntimeError("download refused")
                self.loaded = True
                return object()

        return fake, calls

    def test_auto_prefers_sherpa_when_available(self):
        faster, calls = self._faster()
        lines = []
        with mock.patch.object(demo, "SherpaSTT", self._GoodSherpa), \
                mock.patch.object(demo, "FasterWhisperSTT", faster):
            stt = demo.load_stt("tiny", out=lines.append)
        self.assertIsInstance(stt, self._GoodSherpa)
        self.assertTrue(stt.loaded)
        self.assertEqual(calls, [])
        self.assertTrue(any("sherpa-onnx" in line for line in lines))

    def test_auto_falls_back_to_faster_whisper(self):
        faster, calls = self._faster()
        lines = []
        with mock.patch.object(demo, "SherpaSTT", self._BadSherpa), \
                mock.patch.object(demo, "FasterWhisperSTT", faster):
            stt = demo.load_stt("base", out=lines.append)
        self.assertEqual(calls, ["base"])
        self.assertTrue(stt.loaded)
        self.assertTrue(any("falling back to faster-whisper" in line for line in lines))
        self.assertTrue(any("sherpa-onnx unavailable" in line for line in lines))
        self.assertTrue(any("faster-whisper (base)" in line for line in lines))

    def test_auto_returns_none_when_both_fail(self):
        faster, calls = self._faster(fail=True)
        lines = []
        with mock.patch.object(demo, "SherpaSTT", self._BadSherpa), \
                mock.patch.object(demo, "FasterWhisperSTT", faster):
            stt = demo.load_stt("tiny", out=lines.append)
        self.assertIsNone(stt)
        self.assertEqual(calls, ["tiny"])
        self.assertTrue(any("no STT model (tiny)" in line for line in lines))

    def test_forced_sherpa_does_not_fall_back(self):
        faster, calls = self._faster()
        lines = []
        with mock.patch.object(demo, "SherpaSTT", self._BadSherpa), \
                mock.patch.object(demo, "FasterWhisperSTT", faster):
            stt = demo.load_stt("tiny", out=lines.append, prefer="sherpa")
        self.assertIsNone(stt)
        self.assertEqual(calls, [])
        self.assertTrue(any("no sherpa STT model" in line for line in lines))

    def test_forced_faster_whisper_skips_sherpa(self):
        faster, calls = self._faster()
        lines = []
        with mock.patch.object(demo, "SherpaSTT", self._BadSherpa), \
                mock.patch.object(demo, "FasterWhisperSTT", faster):
            stt = demo.load_stt("tiny", out=lines.append, prefer="faster-whisper")
        self.assertEqual(calls, ["tiny"])
        self.assertTrue(stt.loaded)
        self.assertFalse(any("sherpa" in line for line in lines))

    def test_cli_stt_choices_and_default(self):
        captured = {}

        def fake_run_demo(**kwargs):
            captured.update(kwargs)
            return 0

        with mock.patch.object(demo, "run_demo", fake_run_demo):
            self.assertEqual(demo.main(["--selftest"]), 0)
            self.assertEqual(captured["stt_prefer"], "auto")
            self.assertEqual(captured["out_dir"], ".")
            self.assertEqual(demo.main(["--stt", "sherpa"]), 0)
            self.assertEqual(captured["stt_prefer"], "sherpa")
            self.assertEqual(demo.main(["--stt", "whisper-cpp",
                                        "--out-dir", str(self.tmp)]), 0)
            self.assertEqual(captured["stt_prefer"], "whisper-cpp")
            self.assertEqual(captured["out_dir"], str(self.tmp))
        with self.assertRaises(SystemExit):
            demo.main(["--stt", "bogus"])

    def test_forced_whisper_cpp_reports_missing_runtime(self):
        model_path = self.tmp / "missing.bin"

        class Missing:
            def __init__(self):
                self.model = model_path

            def _binary(self):
                raise RuntimeError("whisper.cpp binary 'whisper-cli' not found")

        lines = []
        with mock.patch("savvy.voice_whisper_cpp.WhisperCppSTT", Missing):
            stt = demo.load_stt("tiny", out=lines.append, prefer="whisper-cpp")
        self.assertIsNone(stt)
        self.assertTrue(any("no whisper.cpp STT" in line for line in lines))

    def test_forced_whisper_cpp_returns_loaded_adapter(self):
        model_path = self.tmp / "model.bin"
        model_path.write_bytes(b"model")

        class Loaded:
            def __init__(self):
                self.model = model_path

            def _binary(self):
                return "/usr/bin/whisper-cli"

        lines = []
        with mock.patch("savvy.voice_whisper_cpp.WhisperCppSTT", Loaded):
            stt = demo.load_stt("tiny", out=lines.append, prefer="whisper-cpp")
        self.assertIsInstance(stt, Loaded)
        self.assertTrue(any("stt: whisper.cpp" in line for line in lines))

    def test_play_without_a_player_names_the_missing_output(self):
        if sys.platform == "win32":
            self.skipTest("winsound path is Windows-specific")
        wav = self.tmp / "tone.wav"
        wav.write_bytes(b"RIFF....WAVE")
        lines = []
        with mock.patch.object(demo.shutil, "which", return_value=None):
            demo.play(str(wav), out=lines.append)
        self.assertTrue(any("playback skipped" in line for line in lines))

    def test_run_demo_calls_load_stt_with_prefer(self):
        capture = FakeCapture([b"\x00\x00" * (BYTES_PER_SECOND // 2)])
        lines = []
        seen = {}

        def fake_load(model_size, out=print, prefer="auto"):
            seen["prefer"] = prefer
            return FakeSTT("say done")

        with mock.patch.object(demo, "load_stt", fake_load):
            rc = demo.run_demo(
                capture=capture,
                tts=FakeTTS(),
                out_dir=self.tmp,
                stt_prefer="sherpa",
                out=lines.append,
                actuator=SpyActuator(),
            )
        self.assertEqual(rc, demo.EXIT_OK)
        self.assertEqual(seen["prefer"], "sherpa")


if __name__ == "__main__":
    unittest.main()
