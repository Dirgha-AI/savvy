"""Continuous perception stream: event-driven frames and audio tokens.

One background watcher owns capture and feeds the native loop. It polls the
focused window at a target rate, diffs each capture against the last emitted
frame with the perception block rule, and emits only when the change exceeds
``screen_diff_threshold``. Bursts coalesce: at most one pending frame waits for
the consumer and the newest frame wins. A bounded ring keeps the most recent
frames and step records so the model sees motion, not a slideshow.

Audio arrives as bounded transcript text (`AudioTokens`) with monotonic
timestamps and is merged into the prompt context as text; raw audio is never
stored. A stale stream fails closed in the loop (``stream.stale``).
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Callable, Iterator, Protocol

from .perception import changed_regions

DEFAULT_FPS = 4.0
MIN_FPS = 1.0
DEFAULT_RING_SIZE = 8
DEFAULT_HISTORY_SIZE = 8
DEFAULT_BLOCK = 64


@dataclass(frozen=True)
class FrameEvent:
    """One emitted perception frame; the digest is safe to receipt, pixels are not."""

    seq: int
    timestamp: float
    frame: bytes = field(repr=False)
    changed_regions: tuple[tuple[int, int], ...] = ()
    digest: str = ""
    width: int = 0
    height: int = 0
    elements: tuple = ()
    error: str | None = None

    def to_receipt_dict(self) -> dict:
        return {
            "seq": self.seq,
            "timestamp": self.timestamp,
            "frame_sha256": self.digest,
            "changed_blocks": len(self.changed_regions),
            "width": self.width,
            "height": self.height,
        }


Frame = FrameEvent


class FrameSource(Protocol):
    """A perception source the native loop can start, stop and consume."""

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def latest(self) -> FrameEvent | None: ...

    def events(self) -> Iterator[FrameEvent]: ...


def _observe_once(observer) -> object:
    if callable(observer) and not hasattr(observer, "observe"):
        return observer()
    return observer.observe()


class LoopbackFrameSource:
    """Poll the focused window, diff frames, emit change-gated events.

    ``observer`` is the existing observation layer (anything with
    ``observe()`` returning an ``Observation``, or a capture callable). The
    poll rate is clamped to a floor of 1 fps. A frame is emitted on the first
    capture and whenever the block diff against the last emitted frame exceeds
    ``screen_diff_threshold`` blocks (default 0: any change).
    """

    def __init__(self, observer=None, *, fps: float = DEFAULT_FPS,
                 screen_diff_threshold: int = 0,
                 ring_size: int = DEFAULT_RING_SIZE,
                 history_size: int = DEFAULT_HISTORY_SIZE,
                 block: int = DEFAULT_BLOCK,
                 exclude: tuple = (),
                 clock: Callable[[], float] | None = None):
        if int(screen_diff_threshold) < 0:
            raise ValueError("screen_diff_threshold must be >= 0")
        if int(ring_size) < 1:
            raise ValueError("ring_size must be >= 1")
        if int(history_size) < 1:
            raise ValueError("history_size must be >= 1")
        if int(block) < 1:
            raise ValueError("block must be >= 1")
        if observer is None:
            from .observe import Observer

            observer = Observer()
        self._observer = observer
        self.fps = max(MIN_FPS, float(fps))
        self.interval = 1.0 / self.fps
        self.screen_diff_threshold = int(screen_diff_threshold)
        self.ring_size = int(ring_size)
        self.history_size = int(history_size)
        self.block = int(block)
        self.exclude = tuple(exclude)
        self._clock = clock if clock is not None else time.monotonic
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._seq = 0
        self._latest: FrameEvent | None = None
        self._baseline: bytes | None = None
        self._pending: FrameEvent | None = None
        self._frames: deque[FrameEvent] = deque(maxlen=self.ring_size)
        self._steps: deque[dict] = deque(maxlen=self.history_size)
        self.last_error = ""

    def poll_once(self) -> FrameEvent | None:
        """Capture once; return the emitted event or None when unchanged."""
        try:
            obs = _observe_once(self._observer)
        except Exception as exc:
            self.last_error = type(exc).__name__
            return None
        frame = getattr(obs, "frame", None)
        width = int(getattr(obs, "width", 0) or 0)
        height = int(getattr(obs, "height", 0) or 0)
        if not isinstance(frame, (bytes, bytearray)) or width <= 0 or height <= 0:
            return None
        frame = bytes(frame)
        digest = (getattr(obs, "frame_sha256", "")
                  or hashlib.sha256(frame).hexdigest())
        with self._cond:
            baseline = self._baseline
            changed: tuple[tuple[int, int], ...] = ()
            if baseline is not None:
                if len(baseline) == len(frame):
                    try:
                        changed = tuple(changed_regions(
                            baseline, frame, width, height, self.block, self.exclude))
                    except ValueError:
                        changed = ()
                if len(changed) <= self.screen_diff_threshold:
                    if self._latest is not None:
                        self._latest = replace(
                            self._latest, timestamp=float(self._clock()))
                    return None
            self._seq += 1
            event = FrameEvent(
                seq=self._seq,
                timestamp=float(self._clock()),
                frame=frame,
                changed_regions=changed,
                digest=digest,
                width=width,
                height=height,
                elements=tuple(getattr(obs, "elements", ()) or ()),
                error=getattr(obs, "error", None),
            )
            self._baseline = frame
            self._latest = event
            self._frames.append(event)
            self._pending = event
            self._cond.notify_all()
            return event

    def _run(self) -> None:
        while not self._stop.is_set():
            started = self._clock()
            try:
                self.poll_once()
            except Exception as exc:
                self.last_error = type(exc).__name__
            elapsed = self._clock() - started
            wait = self.interval - elapsed
            if wait > 0:
                self._stop.wait(wait)

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="savvy-perception-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the watcher and join it; returns within the 500 ms budget."""
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.45)
        self._thread = thread if (thread is not None and thread.is_alive()) else None

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def latest(self) -> FrameEvent | None:
        with self._lock:
            return self._latest

    def wait_next(self, timeout: float | None = None) -> FrameEvent | None:
        """Return the newest pending event, blocking up to ``timeout`` seconds."""
        deadline = (None if timeout is None
                    else time.monotonic() + max(0.0, float(timeout)))
        with self._cond:
            while self._pending is None:
                if self._stop.is_set():
                    return None
                if deadline is None:
                    self._cond.wait(0.1)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            event, self._pending = self._pending, None
            return event

    def events(self) -> Iterator[FrameEvent]:
        while True:
            event = self.wait_next(timeout=None)
            if event is None:
                return
            yield event

    def recent_frames(self, limit: int | None = None) -> list[FrameEvent]:
        with self._lock:
            frames = list(self._frames)
        return frames[-int(limit):] if limit is not None and int(limit) > 0 else frames

    def record_step(self, record: dict) -> None:
        with self._lock:
            self._steps.append(dict(record))

    def recent_steps(self, limit: int | None = None) -> list[dict]:
        with self._lock:
            steps = list(self._steps)
        return steps[-int(limit):] if limit is not None and int(limit) > 0 else steps


@dataclass(frozen=True)
class AudioSegment:
    """A bounded transcript segment; text and a monotonic timestamp only."""

    timestamp: float
    text: str

    def to_dict(self) -> dict:
        return {"timestamp": self.timestamp, "text": self.text}


class AudioTokens:
    """Bounded transcript segments from the voice lane, merged as prompt text.

    Segments are text-only: raw audio buffers passed alongside an event are
    ignored, and nothing larger than ``max_chars`` total text is kept. The
    timestamp is monotonic (an earlier timestamp is clamped forward).
    """

    def __init__(self, *, max_segments: int = 8, max_chars: int = 2000,
                 clock: Callable[[], float] | None = None):
        if int(max_segments) < 1:
            raise ValueError("max_segments must be >= 1")
        if int(max_chars) < 1:
            raise ValueError("max_chars must be >= 1")
        self.max_segments = int(max_segments)
        self.max_chars = int(max_chars)
        self._clock = clock if clock is not None else time.monotonic
        self._segments: deque[AudioSegment] = deque(maxlen=self.max_segments)
        self._last_timestamp = 0.0
        self._lock = threading.Lock()

    def add(self, segment, timestamp: float | None = None) -> AudioSegment | None:
        """Accept a string, ``{"text": ...}`` event or segment object.

        Only the transcript text is kept; an ``audio`` / ``audio_bytes`` /
        ``pcm`` field on an event is discarded, and raw bytes are refused.
        """
        if segment is None or isinstance(segment, (bytes, bytearray, memoryview)):
            return None
        if isinstance(segment, dict):
            text = segment.get("text") or segment.get("transcript") or ""
            if timestamp is None:
                raw_ts = segment.get("timestamp")
                if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
                    timestamp = float(raw_ts)
        elif isinstance(segment, str):
            text = segment
        else:
            text = getattr(segment, "text", "")
        if not isinstance(text, str):
            return None
        text = text.strip()
        if not text:
            return None
        text = text[: self.max_chars]
        ts = float(self._clock() if timestamp is None else timestamp)
        with self._lock:
            if ts < self._last_timestamp:
                ts = self._last_timestamp
            self._last_timestamp = ts
            self._segments.append(AudioSegment(timestamp=ts, text=text))
            while (len(self._segments) > 1
                   and sum(len(s.text) for s in self._segments) > self.max_chars):
                self._segments.popleft()
            return self._segments[-1]

    def segments(self) -> tuple[AudioSegment, ...]:
        with self._lock:
            return tuple(self._segments)

    def recent(self, limit: int | None = None) -> list[AudioSegment]:
        with self._lock:
            segments = list(self._segments)
        return segments[-int(limit):] if limit is not None and int(limit) > 0 else segments

    def context_text(self) -> str:
        segments = self.recent()
        if not segments:
            return ""
        lines = [f"- [{segment.timestamp:.2f}] {segment.text}" for segment in segments]
        return "\n".join(lines)

    def __len__(self) -> int:
        with self._lock:
            return len(self._segments)
