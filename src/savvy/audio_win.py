"""Windows microphone capture for the STT contract (16 kHz, mono, PCM16).

Real device on Windows: ``sounddevice`` over PortAudio, which needs a
microphone and the OS microphone permission. ``sounddevice`` is imported
lazily inside :class:`WinMmCapture.__init__`, never at module import, so
Savvy core stays stdlib-only and headless CI can import this module.

Tests are fake-only: they inject a fake ``sounddevice`` into ``sys.modules``
or script :class:`FakeCapture`; nothing here opens a real device.
"""
from __future__ import annotations

import struct
from typing import Protocol

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes per sample (int16)
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH
INSTALL_HINT = "install sounddevice (pip install sounddevice) to capture audio"


def frame_bytes(ms: int) -> int:
    """Bytes of mono 16-bit PCM captured in ``ms`` milliseconds."""
    return int(ms) * BYTES_PER_SECOND // 1000


class AudioDeviceError(RuntimeError):
    """Audio capture is unavailable: names the device and the fix hint."""

    def __init__(self, device: int | None = None, hint: str = INSTALL_HINT):
        self.device = device
        self.hint = hint
        label = "default input device" if device is None else f"input device {device}"
        super().__init__(f"{label} unavailable: {hint}")


class CaptureSource(Protocol):
    """Anything that yields raw PCM chunks and can release its device."""

    def read(self, nbytes: int) -> bytes: ...

    def close(self) -> None: ...


class WinMmCapture:
    """Microphone capture through sounddevice/PortAudio (Windows WASAPI/MME).

    ``sounddevice`` is imported inside ``__init__`` so importing this module
    never touches PortAudio. ``device`` is a sounddevice index or ``None`` for
    the host default; there is no name matching here.
    """

    def __init__(self, device: int | None = None, sample_rate: int = SAMPLE_RATE,
                 block_ms: int = 20):
        self.device = device
        self.sample_rate = sample_rate
        self.block_ms = block_ms
        self._stream = None
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise AudioDeviceError(device) from exc
        self._sd = sd
        frames = max(1, frame_bytes(block_ms) // (CHANNELS * SAMPLE_WIDTH))
        try:
            stream = sd.RawInputStream(
                samplerate=sample_rate,
                channels=CHANNELS,
                dtype="int16",
                blocksize=frames,
                device=device,
            )
            stream.start()
        except Exception as exc:  # PortAudio errors, bad index, no microphone
            raise AudioDeviceError(device, f"could not open the input stream: {exc}") from exc
        self._stream = stream

    def read(self, nbytes: int) -> bytes:
        """Read about ``nbytes`` of PCM; the device dictates the exact chunk."""
        if nbytes <= 0:
            return b""
        if self._stream is None:
            raise AudioDeviceError(self.device, "capture stream is closed")
        frames = max(1, nbytes // (CHANNELS * SAMPLE_WIDTH))
        try:
            data, _overflowed = self._stream.read(frames)
        except Exception as exc:
            raise AudioDeviceError(self.device, f"read failed: {exc}") from exc
        return bytes(data)[:nbytes]

    def close(self) -> None:
        """Stop and release the stream; safe to call more than once."""
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception:  # a vanished device must not break teardown
            pass


class RingBuffer:
    """Byte ring that keeps the newest audio, dropping the oldest on overflow.

    Barge-in needs fresh audio, not backlog, so an overflowing push discards
    its oldest bytes and counts them in :attr:`dropped`.
    """

    def __init__(self, capacity: int = BYTES_PER_SECOND):
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self.dropped = 0
        self._data = bytearray()

    def push(self, data: bytes) -> None:
        self._data += data
        overflow = len(self._data) - self.capacity
        if overflow > 0:
            del self._data[:overflow]
            self.dropped += overflow

    def read(self, nbytes: int) -> bytes:
        """Up to ``nbytes``; a short read means the buffer had less."""
        if nbytes <= 0:
            return b""
        take = min(nbytes, len(self._data))
        chunk = bytes(self._data[:take])
        del self._data[:take]
        return chunk

    def available(self) -> int:
        return len(self._data)

    def drop(self, n: int) -> int:
        """Discard up to ``n`` oldest bytes; returns how many were dropped."""
        take = min(max(0, n), len(self._data))
        del self._data[:take]
        return take


class FakeCapture:
    """Scripted :class:`CaptureSource` for tests: chunks in, short reads out."""

    def __init__(self, chunks=()):
        self._buffer = bytearray()
        for chunk in chunks:
            self._buffer += bytes(chunk)
        self.requested: list[int] = []
        self.closed = False

    def read(self, nbytes: int) -> bytes:
        self.requested.append(nbytes)
        take = min(max(0, nbytes), len(self._buffer))
        chunk = bytes(self._buffer[:take])
        del self._buffer[:take]
        return chunk

    def close(self) -> None:
        self.closed = True


def wav_header(data_len: int, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Canonical 44-byte WAV header for mono 16-bit PCM of ``data_len`` bytes."""
    block_align = CHANNELS * SAMPLE_WIDTH
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_len,
        b"WAVE",
        b"fmt ",
        16,  # fmt chunk size
        1,  # PCM
        CHANNELS,
        sample_rate,
        sample_rate * block_align,  # byte rate
        block_align,
        SAMPLE_WIDTH * 8,
        b"data",
        data_len,
    )
