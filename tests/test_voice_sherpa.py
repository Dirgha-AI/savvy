"""sherpa-onnx STT tests: fakes only, no model, no audio, no network."""
import os
import subprocess
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

SRC = Path(__file__).resolve().parents[1] / "src"

from savvy.voice import WHISPER_CPP  # noqa: E402
from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_sherpa import (  # noqa: E402
    DECODER,
    ENCODER,
    MODEL_FILES,
    TOKENS,
    SherpaSTT,
    default_model_dir,
)

CANNED_TEXT = " hello from sherpa "


def write_wav(path, seconds=0.1, rate=16000, channels=1, width=2):
    """Write silent PCM to ``path`` with the given format."""
    samples = int(rate * seconds)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * (samples * channels * width // 2))


class FakeStream:
    def __init__(self):
        self.rate = None
        self.samples = []
        self.result = types.SimpleNamespace(text=CANNED_TEXT)

    def accept_waveform(self, rate, samples):
        self.rate = rate
        self.samples = list(samples)


class FakeRecognizer:
    last = None
    kwargs = None

    def __init__(self):
        self.streams = []
        FakeRecognizer.last = self

    @classmethod
    def from_whisper(cls, **kwargs):
        cls.kwargs = kwargs
        return cls()

    def create_stream(self):
        stream = FakeStream()
        self.streams.append(stream)
        return stream

    def decode_stream(self, stream):
        stream.result = types.SimpleNamespace(text=CANNED_TEXT)


def fake_sherpa() -> types.ModuleType:
    module = types.ModuleType("sherpa_onnx")
    module.OfflineRecognizer = FakeRecognizer
    return module


class SherpaSTTTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.model_dir = self.tmp / "model"
        self.model_dir.mkdir()
        for name in MODEL_FILES:
            (self.model_dir / name).write_bytes(b"")
        self.wav = self.tmp / "clip.wav"
        write_wav(self.wav)

    def test_import_is_lazy(self):
        code = (
            "import sys\n"
            "import savvy.voice_sherpa\n"
            "print('sherpa_onnx' if 'sherpa_onnx' in sys.modules else '')\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "sherpa_onnx imported eagerly")

    def test_transcribe_with_fake_sherpa(self):
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa()}):
            stt = SherpaSTT(self.model_dir)
            self.assertEqual(stt.transcribe(str(self.wav)), "hello from sherpa")
        self.assertIs(stt.info, WHISPER_CPP)
        self.assertEqual(FakeRecognizer.kwargs["encoder"], str(self.model_dir / ENCODER))
        self.assertEqual(FakeRecognizer.kwargs["decoder"], str(self.model_dir / DECODER))
        self.assertEqual(FakeRecognizer.kwargs["tokens"], str(self.model_dir / TOKENS))
        stream = FakeRecognizer.last.streams[0]
        self.assertEqual(stream.rate, 16000)
        self.assertEqual(len(stream.samples), 1600)

    def test_wrong_wav_format_raises(self):
        wav_8k = self.tmp / "clip8k.wav"
        write_wav(wav_8k, rate=8000, channels=2)
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa()}):
            stt = SherpaSTT(self.model_dir)
            with self.assertRaises(VoiceBackendError) as ctx:
                stt.transcribe(str(wav_8k))
        message = str(ctx.exception)
        self.assertIn("16 kHz mono 16-bit", message)
        self.assertIn("8000 Hz", message)
        self.assertIn("2 channel(s)", message)

    def test_missing_model_dir_raises(self):
        absent = self.tmp / "absent"
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa()}):
            stt = SherpaSTT(absent)
            with self.assertRaises(VoiceBackendError) as ctx:
                stt.transcribe(str(self.wav))
        message = str(ctx.exception)
        self.assertIn(str(absent), message)
        self.assertIn("pip install sherpa-onnx", message)

    def test_missing_package_raises_with_hint(self):
        with mock.patch.dict(sys.modules, {"sherpa_onnx": None}):
            with self.assertRaises(VoiceBackendError) as ctx:
                SherpaSTT(self.model_dir)
        self.assertIn("pip install sherpa-onnx", str(ctx.exception))

    def test_default_model_dir_honours_env(self):
        with mock.patch.dict(os.environ, {"SAVVY_SHERPA_MODEL": str(self.model_dir)}):
            self.assertEqual(default_model_dir(), self.model_dir)


if __name__ == "__main__":
    unittest.main()
