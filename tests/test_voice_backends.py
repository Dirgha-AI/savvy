"""Voice-backend adapter tests: fakes only, no audio, no network, no models."""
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

from savvy.voice import (  # noqa: E402
    COSYVOICE,
    FASTER_WHISPER,
    OPENWAKEWORD,
    PHONON_31M_EN,
    PHONON_40M_NC,
    PIPER,
)
from savvy.voice_backends import (  # noqa: E402
    FasterWhisperSTT,
    OpenWakeWord,
    PhononTTS,
    PiperTTS,
    VoiceBackendError,
    resolve_tts,
)


def fake_module(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


class FakeWhisperModel:
    last = None

    def __init__(self, model_size, device="cpu", compute_type="int8"):
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.audio_path = None
        FakeWhisperModel.last = self

    def transcribe(self, audio_path):
        self.audio_path = audio_path
        segments = [types.SimpleNamespace(text=" hello"), types.SimpleNamespace(text=" world")]
        return segments, {"language": "en"}


class FakeWakeModel:
    score = 0.9

    def __init__(self):
        self.frames = []

    def predict(self, frame):
        self.frames.append(frame)
        return {"hey_jarvis": FakeWakeModel.score}


class FakePiperVoice:
    loaded = []

    @classmethod
    def load(cls, voice):
        cls.loaded.append(voice)
        return cls()

    def synthesize(self, text, wav):
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 8)


class FakePhononTensor:
    def __init__(self, values):
        self.values = values
        self.reshape_calls = []

    def reshape(self, *shape):
        self.reshape_calls.append(shape)
        return FakePhononTensor(self.values)

    def tolist(self):
        return self.values


class FakePhononProcessor:
    last = None
    loaded = None
    events = []

    def __init__(self):
        self.chat_calls = []
        self.decode_calls = []
        self.feature_extractor = types.SimpleNamespace(sampling_rate=24000)
        FakePhononProcessor.last = self

    @classmethod
    def from_pretrained(cls, model_id):
        cls.loaded = model_id
        return cls()

    def apply_chat_template(self, messages, **kwargs):
        self.chat_calls.append((messages, kwargs))
        FakePhononProcessor.events.append("apply_chat_template")
        return {"input_ids": [[1, 2, 3]], "attention_mask": [[1, 1, 1]]}

    def decode(self, latents, mask=None):
        self.decode_calls.append((latents, mask))
        return FakePhononTensor([0.0, 0.5, -0.5])


class FakePhononModel:
    last = None
    loaded = None

    def __init__(self):
        self.generate_calls = []
        FakePhononModel.last = self

    @classmethod
    def from_pretrained(cls, model_id):
        cls.loaded = model_id
        return cls()

    def generate(self, **kwargs):
        self.generate_calls.append(kwargs)
        FakePhononProcessor.events.append("generate")
        return types.SimpleNamespace(audio_latents="latents", audio_latents_mask="mask")


def fake_transformers(processor=FakePhononProcessor, model=FakePhononModel):
    return fake_module(
        "transformers", AutoProcessor=processor, AutoModelForTextToWaveform=model
    )


class VoiceBackendTests(unittest.TestCase):
    def test_import_does_not_pull_backend_runtimes(self):
        banned = ("faster_whisper", "openwakeword", "piper", "transformers", "torch")
        code = (
            "import sys\n"
            "import savvy.voice_backends\n"
            f"print(','.join(n for n in {banned!r} if n in sys.modules))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "eagerly imported backend runtimes found")

    def test_faster_whisper_transcribe_with_fake(self):
        fake = fake_module("faster_whisper", WhisperModel=FakeWhisperModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}):
            stt = FasterWhisperSTT(model_size="tiny")
            self.assertEqual(stt.transcribe("clip.wav"), "hello world")
        self.assertIs(stt.info, FASTER_WHISPER)
        self.assertEqual(FakeWhisperModel.last.model_size, "tiny")
        self.assertEqual(FakeWhisperModel.last.audio_path, "clip.wav")

    def test_open_wake_word_detect_with_fake(self):
        wake_pkg = fake_module("openwakeword", __path__=[])
        model_mod = fake_module("openwakeword.model", Model=FakeWakeModel)
        wake_pkg.model = model_mod
        with mock.patch.dict(sys.modules, {"openwakeword": wake_pkg, "openwakeword.model": model_mod}):
            FakeWakeModel.score = 0.9
            detector = OpenWakeWord(threshold=0.5)
            self.assertTrue(detector.detect(b"\x00\x01"))
            FakeWakeModel.score = 0.1
            self.assertFalse(OpenWakeWord(threshold=0.5).detect(b"\x00\x01"))
        self.assertIs(detector.info, OPENWAKEWORD)

    def test_piper_synthesize_writes_wav_with_fake(self):
        piper_pkg = fake_module("piper", __path__=[])
        voice_mod = fake_module("piper.voice", PiperVoice=FakePiperVoice)
        piper_pkg.voice = voice_mod
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            sys.modules, {"piper": piper_pkg, "piper.voice": voice_mod}
        ):
            out = str(Path(tmp) / "out.wav")
            tts = PiperTTS(voice="en_US-lessac-medium")
            tts.synthesize("hello", out)
            data = Path(out).read_bytes()
        self.assertTrue(data.startswith(b"RIFF"))
        self.assertEqual(FakePiperVoice.loaded, ["en_US-lessac-medium"])
        self.assertIs(tts.info, PIPER)

    def test_phonon_synthesize_uses_chat_template_then_generate(self):
        FakePhononProcessor.events = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            sys.modules, {"transformers": fake_transformers()}
        ), mock.patch("savvy.voice_backends._write_wav") as write:
            out = str(Path(tmp) / "speech.wav")
            tts = PhononTTS()
            tts.synthesize("hello", out)

        processor, model = FakePhononProcessor.last, FakePhononModel.last
        self.assertEqual(FakePhononProcessor.loaded, "gradium/phonon-31m-en")
        self.assertEqual(FakePhononModel.loaded, "gradium/phonon-31m-en")
        self.assertEqual(FakePhononProcessor.events, ["apply_chat_template", "generate"])

        messages, kwargs = processor.chat_calls[0]
        self.assertEqual(messages, [{"role": "user", "content": "hello"}])
        self.assertTrue(kwargs["tokenize"])
        self.assertTrue(kwargs["return_dict"])
        self.assertTrue(kwargs["add_generation_prompt"])
        self.assertEqual(kwargs["return_tensors"], "pt")
        self.assertEqual(
            model.generate_calls, [{"input_ids": [[1, 2, 3]], "attention_mask": [[1, 1, 1]]}]
        )
        self.assertEqual(processor.decode_calls, [("latents", "mask")])

        write.assert_called_once()
        path, samples, rate = write.call_args.args
        self.assertEqual(path, out)
        self.assertEqual(samples, [0.0, 0.5, -0.5])
        self.assertEqual(rate, 24000)
        self.assertIs(tts.info, PHONON_31M_EN)

    def test_phonon_tensor_output_is_flattened_into_wav(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            sys.modules, {"transformers": fake_transformers()}
        ):
            out = str(Path(tmp) / "speech.wav")
            PhononTTS().synthesize("hello", out)
            with wave.open(out, "rb") as wav:
                frames, rate = wav.getnframes(), wav.getframerate()
        self.assertEqual(rate, 24000)
        self.assertEqual(frames, 3)

    def test_phonon_dict_output_with_audio_and_sampling_rate(self):
        class DictModel(FakePhononModel):
            def generate(self, **kwargs):
                return {"audio": [0.0, 0.5, -0.5], "sampling_rate": 16000}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            sys.modules, {"transformers": fake_transformers(model=DictModel)}
        ), mock.patch("savvy.voice_backends._write_wav") as write:
            PhononTTS().synthesize("hello", str(Path(tmp) / "speech.wav"))
        _, samples, rate = write.call_args.args
        self.assertEqual(samples, [0.0, 0.5, -0.5])
        self.assertEqual(rate, 16000)

    def test_phonon_load_failure_fails_closed(self):
        class BrokenProcessor:
            @classmethod
            def from_pretrained(cls, model_id):
                raise OSError("checkpoint not found")

        with mock.patch.dict(
            sys.modules, {"transformers": fake_transformers(processor=BrokenProcessor)}
        ):
            with self.assertRaises(VoiceBackendError) as ctx:
                PhononTTS().synthesize("hi", "unused.wav")
        message = str(ctx.exception)
        self.assertIn("gradium/phonon-31m-en", message)
        self.assertIn("dirgha-savvy[voice-phonon]", message)

    def test_missing_faster_whisper_names_backend_and_extra(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None}):
            with self.assertRaises(VoiceBackendError) as ctx:
                FasterWhisperSTT().transcribe("clip.wav")
        message = str(ctx.exception)
        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertIn("faster-whisper", message)
        self.assertIn("SYSTRAN/faster-whisper", message)
        self.assertIn("dirgha-savvy[voice-local]", message)

    def test_missing_open_wake_word_names_backend_and_extra(self):
        with mock.patch.dict(sys.modules, {"openwakeword": None, "openwakeword.model": None}):
            with self.assertRaises(VoiceBackendError) as ctx:
                OpenWakeWord().detect(b"")
        message = str(ctx.exception)
        self.assertIn("dscripka/openWakeWord", message)
        self.assertIn("dirgha-savvy[voice-local]", message)

    def test_missing_piper_names_backend_and_install_hint(self):
        with mock.patch.dict(sys.modules, {"piper": None, "piper.voice": None}):
            with self.assertRaises(VoiceBackendError) as ctx:
                PiperTTS().synthesize("hi", "unused.wav")
        message = str(ctx.exception)
        self.assertIn("rhasspy/piper", message)
        self.assertIn("piper-tts", message)

    def test_missing_phonon_runtime_names_backend_and_extra(self):
        with mock.patch.dict(sys.modules, {"transformers": None}):
            with self.assertRaises(VoiceBackendError) as ctx:
                PhononTTS().synthesize("hi", "unused.wav")
        message = str(ctx.exception)
        self.assertIn("gradium/phonon-31m-en", message)
        self.assertIn("dirgha-savvy[voice-phonon]", message)

    def test_phonon_40m_refused_without_allow_nc(self):
        with self.assertRaises(VoiceBackendError) as ctx:
            PhononTTS("gradium/phonon-40m-multilingual")
        self.assertIn("CC-BY-NC-4.0", str(ctx.exception))

    def test_phonon_40m_accepted_with_allow_nc(self):
        tts = PhononTTS("gradium/phonon-40m-multilingual", allow_nc=True)
        self.assertIs(tts.info, PHONON_40M_NC)

    def test_resolve_tts_defaults_to_31m_en(self):
        self.assertIs(resolve_tts(None), PHONON_31M_EN)
        self.assertEqual(resolve_tts(None).license, "Apache-2.0")

    def test_resolve_tts_piper_fallback_is_mit(self):
        info = resolve_tts("rhasspy/piper")
        self.assertIs(info, PIPER)
        self.assertEqual(info.license, "MIT")

    def test_resolve_tts_cosyvoice(self):
        self.assertIs(resolve_tts("QwenAudio/CosyVoice"), COSYVOICE)

    def test_resolve_tts_40m_licence_policy(self):
        with self.assertRaises(VoiceBackendError) as ctx:
            resolve_tts("gradium/phonon-40m-multilingual")
        self.assertIn("CC-BY-NC-4.0", str(ctx.exception))
        self.assertIs(resolve_tts("gradium/phonon-40m-multilingual", allow_nc=True), PHONON_40M_NC)

    def test_resolve_tts_unknown_id_raises(self):
        with self.assertRaises(VoiceBackendError):
            resolve_tts("acme/magic-voice")


if __name__ == "__main__":
    unittest.main()
