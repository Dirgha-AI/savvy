"""voice_local tests: lazy imports, licence guard, fail-with-hint, fake injection.

No ML package is required: missing runtimes must raise RuntimeError with the
pip extra, and a fake model is injected through ``model_factory``.
"""
import importlib
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.voice_local import (  # noqa: E402
    FasterWhisperSTT,
    OpenWakeWord,
    PhononTTS,
    PiperTTS,
    available,
)

SRC = Path(__file__).resolve().parents[1] / "src"
HEAVY_MODULES = ("faster_whisper", "openwakeword", "transformers", "torch")


def _banned_in_fresh_process(code: str) -> str:
    """Run ``code`` in a fresh interpreter; return the heavy modules it found."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


class FakeSegment:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeWhisperModel:
    """Mimics faster-whisper: transcribe() -> (segments, info)."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, dict]] = []

    def transcribe(self, audio, **options):
        self.calls.append((audio, options))
        return [FakeSegment(" hello"), FakeSegment(" world")], object()


class PlainTextModel:
    def transcribe(self, audio, **options):
        return "hello"


class VoiceLocalTests(unittest.TestCase):
    def test_available_reports_missing_runtimes_false(self):
        report = available()
        self.assertEqual(set(report), {"faster_whisper", "openwakeword", "transformers", "piper"})
        for name, present in report.items():
            self.assertIsInstance(present, bool)
            if importlib.util.find_spec(name) is None:
                self.assertFalse(present, name)

    def test_available_does_not_import_runtimes(self):
        code = (
            "import sys\n"
            "from savvy.voice_local import available\n"
            "available()\n"
            f"print(','.join(n for n in {HEAVY_MODULES!r} if n in sys.modules))\n"
        )
        self.assertEqual(_banned_in_fresh_process(code), "", "available() imported a runtime")

    def test_import_does_not_pull_heavy_modules(self):
        code = (
            "import sys\n"
            "import savvy.voice_local\n"
            f"print(','.join(n for n in {HEAVY_MODULES!r} if n in sys.modules))\n"
        )
        self.assertEqual(_banned_in_fresh_process(code), "", "import pulled a heavy module")

    def test_phonon_refuses_noncommercial_40m(self):
        self.assertIn("gradium/phonon-40m", PhononTTS.REFUSED_NONCOMMERCIAL)
        with self.assertRaises(ValueError) as ctx:
            PhononTTS("gradium/phonon-40m-multilingual")
        self.assertIn("CC-BY-NC", str(ctx.exception))

    def test_phonon_accepts_permissive_default_without_importing(self):
        with mock.patch.dict(sys.modules, {"transformers": None}):
            tts = PhononTTS()
        self.assertEqual(tts.model_id, "gradium/phonon-31m-en")

    def test_faster_whisper_missing_raises_with_extra_hint(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None}):
            stt = FasterWhisperSTT()
            for method in (stt.transcribe, stt.transcribe_partial):
                with self.assertRaises(RuntimeError) as ctx:
                    method(b"\x00\x01" * 160)
                self.assertIn("dirgha-savvy[voice-local]", str(ctx.exception))

    def test_openwakeword_missing_raises_with_extra_hint(self):
        with mock.patch.dict(sys.modules, {"openwakeword": None, "openwakeword.model": None}):
            with self.assertRaises(RuntimeError) as ctx:
                OpenWakeWord().detect(b"\x00\x00" * 160)
        self.assertIn("dirgha-savvy[voice-local]", str(ctx.exception))

    def test_phonon_missing_raises_with_extra_hint(self):
        with mock.patch.dict(sys.modules, {"transformers": None}):
            with self.assertRaises(RuntimeError) as ctx:
                PhononTTS().synthesize("hello")
        self.assertIn("voice-phonon", str(ctx.exception))

    def test_piper_missing_raises(self):
        with mock.patch.dict(sys.modules, {"piper": None, "piper.voice": None}):
            with self.assertRaises(RuntimeError) as ctx:
                PiperTTS("voice.onnx").synthesize("hello")
        self.assertIn("piper", str(ctx.exception).lower())

    def test_faster_whisper_injected_model_transcribes(self):
        model = FakeWhisperModel()
        built: list[int] = []

        def factory():
            built.append(1)
            return model

        stt = FasterWhisperSTT(model_factory=factory)
        self.assertEqual(stt.transcribe(b"pcm"), "hello world")
        self.assertEqual(stt.transcribe_partial(b"pcm"), "hello world")
        self.assertEqual(len(built), 1)  # one model, reused by both paths
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(model.calls[1][1].get("beam_size"), 1)  # partial is greedy

    def test_faster_whisper_injected_plain_text(self):
        stt = FasterWhisperSTT(model_factory=PlainTextModel)
        self.assertEqual(stt.transcribe(b"pcm"), "hello")


if __name__ == "__main__":
    unittest.main()
