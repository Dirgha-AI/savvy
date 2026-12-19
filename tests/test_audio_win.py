"""audio_win tests: lazy import, PCM contract, ring buffer, WAV header, fakes.

No microphone and no PortAudio: a fake ``sounddevice`` module is injected
into ``sys.modules`` and every capture source is scripted.
"""
import io
import os
import struct
import subprocess
import sys
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.audio_win import (  # noqa: E402
    CHANNELS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    AudioDeviceError,
    FakeCapture,
    RingBuffer,
    WinMmCapture,
    frame_bytes,
    wav_header,
)


class FakeRawInputStream:
    """sounddevice raw stream stand-in: scripted bytes, records the kwargs."""

    def __init__(self, kwargs, data):
        self.kwargs = kwargs
        self.data = bytearray(data)
        self.started = False
        self.stopped = False
        self.closed = False
        self.read_frames = []

    def start(self):
        self.started = True

    def read(self, frames):
        self.read_frames.append(frames)
        size = frames * CHANNELS * SAMPLE_WIDTH
        chunk, self.data = self.data[:size], self.data[size:]
        return bytes(chunk), False

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


class AudioContractTests(unittest.TestCase):
    def test_import_is_lazy(self):
        code = (
            "import sys\n"
            "import savvy.audio_win\n"
            "print('sounddevice' in sys.modules)\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "False", "import pulled sounddevice")

    def test_frame_bytes(self):
        self.assertEqual(frame_bytes(0), 0)
        self.assertEqual(frame_bytes(10), 320)
        self.assertEqual(frame_bytes(20), 640)
        self.assertEqual(frame_bytes(1000), SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS)

    def test_ring_buffer_drops_oldest_and_counts(self):
        ring = RingBuffer(capacity=8)
        ring.push(b"abcdef")
        ring.push(b"ghij")
        self.assertEqual(ring.available(), 8)
        self.assertEqual(ring.dropped, 2)
        self.assertEqual(ring.read(3), b"cde")
        self.assertEqual(ring.read(100), b"fghij")  # short read drains
        self.assertEqual(ring.available(), 0)

    def test_ring_buffer_short_read_and_drop(self):
        ring = RingBuffer(capacity=4)
        self.assertEqual(ring.read(10), b"")
        ring.push(b"wxyz")
        self.assertEqual(ring.drop(2), 2)
        self.assertEqual(ring.drop(99), 2)
        self.assertEqual(ring.drop(1), 0)
        self.assertEqual(ring.available(), 0)

    def test_ring_buffer_rejects_empty_capacity(self):
        with self.assertRaises(ValueError):
            RingBuffer(capacity=0)

    def test_fake_capture_scripts_short_reads_then_closes(self):
        capture = FakeCapture([b"ab", b"cdef"])
        self.assertEqual(capture.read(3), b"abc")
        self.assertEqual(capture.read(64), b"def")
        self.assertEqual(capture.read(2), b"")
        self.assertEqual(capture.requested, [3, 64, 2])
        self.assertFalse(capture.closed)
        capture.close()
        self.assertTrue(capture.closed)

    def test_wav_header_is_a_playable_44_byte_riff(self):
        pcm = b"\x00\x01" * 800  # 1600 bytes = 50 ms at 16 kHz mono
        header = wav_header(len(pcm))
        self.assertEqual(len(header), 44)
        self.assertEqual(header[:4], b"RIFF")
        self.assertEqual(header[8:12], b"WAVE")
        self.assertEqual(struct.unpack("<I", header[4:8])[0], 36 + len(pcm))
        self.assertEqual(struct.unpack("<H", header[22:24])[0], CHANNELS)
        self.assertEqual(struct.unpack("<I", header[24:28])[0], SAMPLE_RATE)
        with wave.open(io.BytesIO(header + pcm), "rb") as wav:
            self.assertEqual(wav.getnchannels(), CHANNELS)
            self.assertEqual(wav.getsampwidth(), SAMPLE_WIDTH)
            self.assertEqual(wav.getframerate(), SAMPLE_RATE)
            self.assertEqual(wav.getnframes(), len(pcm) // (CHANNELS * SAMPLE_WIDTH))
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)


class WinMmCaptureTests(unittest.TestCase):
    def _install_fake(self, data=b"\x00\x01" * 1000, error=None):
        module = types.ModuleType("sounddevice")
        created = []

        class RawInputStream(FakeRawInputStream):
            def __init__(self, **kwargs):
                if error is not None:
                    raise error
                super().__init__(kwargs, data)
                created.append(self)

        module.RawInputStream = RawInputStream
        sys.modules["sounddevice"] = module
        self.addCleanup(sys.modules.pop, "sounddevice", None)
        return created

    def test_reads_pcm_through_injected_sounddevice(self):
        created = self._install_fake()
        capture = WinMmCapture()
        self.assertEqual(len(created), 1)
        stream = created[0]
        self.assertTrue(stream.started)
        self.assertEqual(stream.kwargs, {
            "samplerate": SAMPLE_RATE,
            "channels": CHANNELS,
            "dtype": "int16",
            "blocksize": 320,
            "device": None,
        })
        self.assertEqual(capture.read(640), b"\x00\x01" * 320)
        self.assertEqual(stream.read_frames, [320])
        capture.close()
        self.assertTrue(stream.stopped)
        self.assertTrue(stream.closed)
        capture.close()  # idempotent
        with self.assertRaises(AudioDeviceError):
            capture.read(640)

    def test_device_index_is_passed_through(self):
        created = self._install_fake()
        capture = WinMmCapture(device=3)
        self.assertEqual(created[0].kwargs["device"], 3)
        capture.close()

    def test_open_failure_names_the_device(self):
        self._install_fake(error=RuntimeError("no such device"))
        with self.assertRaises(AudioDeviceError) as raised:
            WinMmCapture(device=3)
        self.assertEqual(raised.exception.device, 3)
        self.assertIn("input device 3", str(raised.exception))

    def test_missing_sounddevice_raises_with_install_hint(self):
        with mock.patch.dict(sys.modules, {"sounddevice": None}):  # simulate absence
            with self.assertRaises(AudioDeviceError) as raised:
                WinMmCapture()
        self.assertIn("sounddevice", raised.exception.hint)
        self.assertIn("pip install", str(raised.exception))
        self.assertIsNone(raised.exception.device)


if __name__ == "__main__":
    unittest.main()
