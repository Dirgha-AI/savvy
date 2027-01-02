"""whisper.cpp STT adapter tests: argv-only runner, WAV checks, fail-closed errors."""
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_whisper_cpp import WhisperCppSTT, default_model_path  # noqa: E402


def make_wav(path, channels=1, width=2, rate=16000):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(struct.pack("<h", 0) * 160)


class WhisperCppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wav = self.root / "speech.wav"
        make_wav(self.wav)
        self.model = self.root / "ggml-base.en.bin"
        self.model.write_bytes(b"model")
        self.binary = self.root / ("whisper-cli.exe" if os.name == "nt" else "whisper-cli")
        self.binary.write_bytes(b"#!/bin/sh\n")
        self.binary.chmod(0o755)

    def runner_that(self, text="open settings", code=0, write=True, calls=None):
        def runner(argv):
            if calls is not None:
                calls.append(argv)
            if write:
                prefix = Path(argv[argv.index("-of") + 1])
                Path(f"{prefix}.txt").write_text(text, encoding="utf-8")
            return code, b""
        return runner

    def test_transcribes_with_argv_only_and_output_txt(self):
        calls = []
        stt = WhisperCppSTT(binary=self.binary, model=self.model,
                            runner=self.runner_that(calls=calls))
        self.assertEqual(stt.transcribe(str(self.wav)), "open settings")
        argv = calls[0]
        self.assertEqual(argv[0], str(self.binary))
        self.assertEqual(argv[argv.index("-m") + 1], str(self.model))
        self.assertEqual(argv[argv.index("-f") + 1], str(self.wav))
        self.assertIn("-otxt", argv)
        self.assertIn("-nt", argv)

    def test_missing_binary_model_or_output_fail_closed(self):
        missing_bin = WhisperCppSTT(binary=self.root / "nope", model=self.model,
                                    runner=self.runner_that())
        with self.assertRaises(VoiceBackendError) as caught:
            missing_bin.transcribe(str(self.wav))
        self.assertIn("whisper.cpp", str(caught.exception))
        missing_model = WhisperCppSTT(binary=self.binary,
                                      model=self.root / "missing.bin",
                                      runner=self.runner_that())
        with self.assertRaises(VoiceBackendError):
            missing_model.transcribe(str(self.wav))
        no_output = WhisperCppSTT(binary=self.binary, model=self.model,
                                  runner=self.runner_that(write=False))
        with self.assertRaises(VoiceBackendError) as caught:
            no_output.transcribe(str(self.wav))
        self.assertIn("transcript", str(caught.exception))
        empty = WhisperCppSTT(binary=self.binary, model=self.model,
                              runner=self.runner_that(text="   "))
        with self.assertRaises(VoiceBackendError):
            empty.transcribe(str(self.wav))

    def test_nonzero_exit_timeout_and_wrong_wav_are_typed(self):
        failed = WhisperCppSTT(binary=self.binary, model=self.model,
                               runner=self.runner_that(code=1))
        with self.assertRaises(VoiceBackendError) as caught:
            failed.transcribe(str(self.wav))
        self.assertIn("code 1", str(caught.exception))

        def timeout(argv):
            raise subprocess.TimeoutExpired(argv, 60)

        timed = WhisperCppSTT(binary=self.binary, model=self.model, runner=timeout)
        with self.assertRaises(VoiceBackendError) as caught:
            timed.transcribe(str(self.wav))
        self.assertIn("timed out", str(caught.exception))

        stereo = self.root / "stereo.wav"
        make_wav(stereo, channels=2)
        bad = WhisperCppSTT(binary=self.binary, model=self.model,
                            runner=self.runner_that())
        with self.assertRaises(VoiceBackendError) as caught:
            bad.transcribe(str(stereo))
        self.assertIn("16 kHz mono 16-bit", str(caught.exception))

    def test_non_executable_binary_and_os_errors_are_typed(self):
        plain = self.root / "plain-cli"
        plain.write_bytes(b"x")
        plain.chmod(0o644)
        stt = WhisperCppSTT(binary=plain, model=self.model, runner=self.runner_that())
        with self.assertRaises(VoiceBackendError) as caught:
            stt.transcribe(str(self.wav))
        self.assertIn("not executable", str(caught.exception))

        def exec_format(argv):
            raise OSError(8, "Exec format error")

        broken = WhisperCppSTT(binary=self.binary, model=self.model,
                               runner=exec_format)
        with self.assertRaises(VoiceBackendError) as caught:
            broken.transcribe(str(self.wav))
        self.assertIn("could not start", str(caught.exception))

    def test_windows_executable_check_uses_the_suffix(self):
        from unittest import mock

        from savvy import voice_whisper_cpp

        with mock.patch("savvy.voice_whisper_cpp._host_is_windows", lambda: True):
            self.assertFalse(voice_whisper_cpp._is_executable(str(self.root / "plain-cli")))
            self.assertTrue(
                voice_whisper_cpp._is_executable(str(self.root / "whisper-cli.exe")))
        self.assertTrue(voice_whisper_cpp._is_executable(str(self.binary)))

    def test_default_model_path_honours_env(self):
        old = os.environ.get("SAVVY_WHISPER_CPP_MODEL")
        try:
            os.environ["SAVVY_WHISPER_CPP_MODEL"] = str(self.model)
            self.assertEqual(default_model_path(), self.model)
        finally:
            if old is None:
                os.environ.pop("SAVVY_WHISPER_CPP_MODEL", None)
            else:
                os.environ["SAVVY_WHISPER_CPP_MODEL"] = old


if __name__ == "__main__":
    unittest.main()
