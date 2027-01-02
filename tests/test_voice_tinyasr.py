"""TinyASR adapter tests: fake C API in CI, plus opt-in real-library smoke tests."""
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.voice import REGISTRY  # noqa: E402
from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_confirm import SpokenApprover  # noqa: E402
from savvy.voice_tinyasr import (  # noqa: E402
    TinyAsrSTT, TinyAsrStream, join_words, pcm16_to_floats,
)

LIVE_ENV = ("SAVVY_TINYASR_LIB", "SAVVY_TINYASR_MODEL", "SAVVY_TINYASR_VAD")


class FakeApi:
    def __init__(self, file_batches=None, push_events=None, finish_events=None):
        self.file_batches = list(file_batches or [])
        self.push_events = list(push_events or [])
        self.finish_events = list(finish_events or [])
        self.pushed_samples = []
        self.freed_files = []
        self.freed_sessions = []
        self.sessions_closed = []
        self.loaded_models = []
        self.freed_models = []

    def load_model(self, model_path, vad_path, threads):
        self.loaded_models.append((model_path, vad_path, threads))
        return 101

    def free_model(self, model):
        self.freed_models.append(model)

    def languages(self, model):
        return ["en", "ru", "uk"]

    def file_new(self, model, language, beam, context):
        return 201

    def file_push(self, handle, floats):
        self.pushed_samples.extend(list(floats))

    def file_next(self, handle):
        return self.file_batches.pop(0) if self.file_batches else None

    def file_finish(self, handle):
        return None

    def file_free(self, handle):
        self.freed_files.append(handle)

    def session_new(self, model, language):
        return 301

    def session_set_context(self, session, context):
        return None

    def session_push(self, session, floats):
        return self.push_events.pop(0) if self.push_events else []

    def session_finish(self, session):
        return self.finish_events.pop(0) if self.finish_events else []

    def session_free(self, session):
        self.freed_sessions.append(session)


def pcm16_constant(value: int, count: int = 1600) -> bytes:
    return int(value).to_bytes(2, "little", signed=True) * count


class TinyAsrUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.model = self.tmp / "pack.tzf"
        self.vad = self.tmp / "vad.onnx"
        self.model.write_bytes(b"model")
        self.vad.write_bytes(b"vad")

    def stt(self, api):
        return TinyAsrSTT(str(self.model), str(self.vad), api=api)

    def wav_file(self, rate=16000, channels=1):
        path = self.tmp / f"sample-{rate}-{channels}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm16_constant(8192, 1600) * channels)
        return str(path)

    def test_registry_and_license(self):
        info = REGISTRY["TelegramMessenger/TinyASR"]
        self.assertEqual((info.license, info.kind, info.on_device), ("Apache-2.0", "stt", True))
        self.assertEqual(TinyAsrSTT.info, info)

    def test_pcm16_conversion_and_word_joining(self):
        floats = pcm16_to_floats(pcm16_constant(8192, 4) + pcm16_constant(-16384, 4))
        self.assertAlmostEqual(floats[0], 0.25, places=3)
        self.assertAlmostEqual(floats[4], -0.5, places=3)
        with self.assertRaises(ValueError):
            pcm16_to_floats(b"\x00")
        self.assertEqual(join_words([{"text": "hello"}, {"text": "-", "join": True},
                                     {"text": "world"}, "again"]), "hello- world again")

    def test_language_and_missing_model_fail_closed(self):
        for bad in ("", "  ", "en,ru"):
            with self.assertRaises(ValueError):
                TinyAsrSTT(str(self.model), str(self.vad), bad, api=FakeApi())
        missing = TinyAsrSTT(str(self.tmp / "nope.tzf"), str(self.vad), api=FakeApi())
        with self.assertRaises(VoiceBackendError) as caught:
            missing.transcribe_pcm16(pcm16_constant(0))
        self.assertIn("SAVVY_TINYASR_MODEL", str(caught.exception))

    def test_library_not_found_message_is_actionable(self):
        with self.assertRaises(VoiceBackendError) as caught:
            TinyAsrSTT(str(self.model), str(self.vad), lib_path="/nonexistent/libtinyasr.so").transcribe_pcm16(b"\x00\x00")
        self.assertIn("SAVVY_TINYASR_LIB", str(caught.exception))

    def test_transcribe_wav_collects_pieces_and_frees_handles(self):
        api = FakeApi(file_batches=[
            [{"text": "And"}, {"text": "so"}], [{"text": "my"}], None,
            [{"text": "country"}], None,
        ])
        stt = self.stt(api)
        self.assertEqual(stt.transcribe(self.wav_file()), "And so my country")
        self.assertEqual(api.freed_files, [201])
        self.assertEqual(len(api.pushed_samples), 1600)
        self.assertAlmostEqual(api.pushed_samples[0], 0.25, places=3)
        with self.assertRaises(VoiceBackendError):
            stt.transcribe(self.wav_file(rate=44100))
        with self.assertRaises(VoiceBackendError):
            stt.transcribe(self.wav_file(channels=2))

    def test_file_pass_frees_handle_when_push_raises(self):
        class BrokenApi(FakeApi):
            def file_push(self, handle, floats):
                raise RuntimeError("native boom")

        api = BrokenApi()
        with self.assertRaises(RuntimeError):
            self.stt(api).transcribe_pcm16(pcm16_constant(100, 100))
        self.assertEqual(api.freed_files, [201])

    def test_stream_emits_partials_then_final_only_on_committed_eou(self):
        w = lambda text: {"text": text}
        api = FakeApi(push_events=[
            [{"type": "eou", "p": 0.88},
             {"type": "partial", "open": [w("And"), w("so")], "tail": []}],
            [{"type": "commit", "words": [w("And"), w("so")]},
             {"type": "partial", "open": [], "tail": []}],
            [{"type": "partial", "open": [w("stop")], "tail": []}],
        ], finish_events=[[{"type": "commit", "words": [w("stop")]}]])
        stream = TinyAsrStream(self.stt(api))
        first = stream.push(pcm16_constant(100))
        self.assertEqual(first[0]["type"], "eou")
        self.assertEqual(first[-1], {"type": "partial", "text": "And so"})
        second = stream.push(pcm16_constant(100))
        self.assertEqual(second, [{"type": "final", "text": "And so"}])
        third = stream.push(pcm16_constant(100))
        self.assertEqual(third, [{"type": "partial", "text": "stop"}])
        # Same partial is not re-emitted, and non-high eou never finalizes.
        api.push_events.insert(0, [
            {"type": "partial", "open": [w("stop")], "tail": []}, {"type": "eou", "p": 0.2}])
        self.assertEqual(stream.push(pcm16_constant(100)), [{"type": "eou", "p": 0.2}])
        finished = stream.finish()
        self.assertEqual(finished, [{"type": "final", "text": "stop"}])
        self.assertEqual(api.freed_sessions, [301])
        self.assertEqual(stream.finish(), [])
        with self.assertRaises(ValueError):
            stream.push(pcm16_constant(100))

    def test_close_frees_model_is_idempotent_and_reloads(self):
        api = FakeApi(file_batches=[[{"text": "first"}], None])
        stt = self.stt(api)
        self.assertEqual(stt.transcribe_pcm16(pcm16_constant(100)), "first")
        self.assertEqual(api.freed_models, [])
        stt.close()
        self.assertEqual(api.freed_models, [101])
        stt.close()
        self.assertEqual(api.freed_models, [101])
        api.file_batches.extend([[{"text": "second"}], None])
        self.assertEqual(stt.transcribe_pcm16(pcm16_constant(100)), "second")
        self.assertEqual(len(api.loaded_models), 2)

    def test_close_refuses_while_a_stream_session_is_open(self):
        api = FakeApi(push_events=[[{"type": "partial", "open": [{"text": "hi"}], "tail": []}]])
        stt = self.stt(api)
        stream = TinyAsrStream(stt)
        stream.push(pcm16_constant(100))
        with self.assertRaises(VoiceBackendError) as caught:
            stt.close()
        self.assertIn("stream session", str(caught.exception))
        self.assertEqual(api.freed_models, [])
        stream.close()
        stt.close()
        self.assertEqual(api.freed_models, [101])

    def test_context_manager_closes_model(self):
        api = FakeApi()
        with self.stt(api) as stt:
            stt.languages
        self.assertEqual(api.freed_models, [101])
        self.assertEqual(api.freed_models, [101])

    def test_stream_feeds_spoken_approver_via_second_pass(self):
        stt = self.stt(FakeApi(file_batches=[[{"text": "yes"}], None, [{"text": "go ahead"}], None]))
        spoken = []
        approver = SpokenApprover(
            speak=lambda text: spoken.append(text),
            listen=lambda: stt.transcribe_pcm16(pcm16_constant(100)),
        )
        from savvy.gate import Action
        result = approver.confirm(Action(kind="click", text="Delete Item Alpha"))
        self.assertEqual((result["status"], result["granted"]), ("granted", True))
        self.assertEqual(len(spoken), 1)


LIVE_WAV = os.environ.get("SAVVY_TINYASR_TEST_WAV", "")


@unittest.skipUnless(all(os.environ.get(k) for k in LIVE_ENV) and LIVE_WAV,
                     "set SAVVY_TINYASR_LIB/MODEL/VAD and SAVVY_TINYASR_TEST_WAV for live test")
class TinyAsrLiveLibraryTests(unittest.TestCase):
    def test_real_shared_library_transcribes_jfk_batch_and_stream(self):
        stt = TinyAsrSTT(threads=2)
        text = stt.transcribe(LIVE_WAV)
        self.assertIn("country", text.casefold())
        self.assertIn("americans", text.casefold())
        self.assertIn("en", stt.languages)

        with wave.open(LIVE_WAV, "rb") as wav:
            raw = wav.readframes(wav.getnframes())
        stream = TinyAsrStream(stt)
        step = int(16000 * 0.32) * 2
        events = []
        for offset in range(0, len(raw), step):
            events.extend(stream.push(raw[offset:offset + step]))
        events.extend(stream.finish())
        finals = [e["text"] for e in events if e["type"] == "final"]
        partials = [e["text"] for e in events if e["type"] == "partial"]
        self.assertTrue(partials, "live streaming produced no partials")
        self.assertIn("country", " ".join(finals).casefold())


if __name__ == "__main__":
    unittest.main()
