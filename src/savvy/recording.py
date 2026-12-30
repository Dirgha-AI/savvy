"""Session recording: a verifiable timeline plus content-addressed frames.

``SessionRecorder`` collects frames (PNG/JPEG/GIF/WebP bytes) and step
records (action kind, status, detail) as one hash-chained timeline. Frames are
stored content-addressed (``frames/<sha256>.<ext>``) so identical frames are
written once; step payloads are redacted through :mod:`savvy.privacy` before
they enter the timeline.

``export``/``close`` write ``manifest.json`` + ``timeline.jsonl``;
``verify_recording`` recomputes the chain and every frame digest (fail closed);
``render_video`` muxes an exported recording to MP4 through ``ffmpeg`` with an
injectable runner (missing tool fails closed). A hash-only ``recording.closed``
receipt carries the manifest digest, counts and duration.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .privacy import redact, redact_payload
from .receipts import ReceiptLog

SCHEMA = "savvy.recording.v1"
COMMAND_TIMEOUT_S = 120
DEFAULT_FPS = 4
MAX_FPS = 60
MAX_FRAMES = 2000
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_STEP_BYTES = 8 * 1024
MAX_MEMORY_BYTES = 16 * 1024 * 1024
MAX_LABEL_CHARS = 64

__all__ = [
    "RecordingError", "RecordingUnavailable", "FrameRecord", "SessionRecorder",
    "verify_recording", "render_video", "sniff_image", "SCHEMA",
]


class RecordingError(ValueError):
    """A malformed recording request or an invalid recording."""

    code = "recording_invalid"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class RecordingUnavailable(RecordingError):
    """A render dependency (ffmpeg) is missing or failed."""

    code = "recording_unavailable"


def sniff_image(data: bytes) -> str:
    """Return the image extension for supported magic bytes, else fail closed."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    raise RecordingError("frame is not a supported image (png, jpg, gif, webp)",
                         "frame_invalid")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entry_hash(entry: Mapping[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class FrameRecord:
    seq: int
    ts_ms: int
    sha256: str
    ext: str
    width: int
    height: int
    bytes_len: int
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq, "ts_ms": self.ts_ms, "sha256": self.sha256,
            "ext": self.ext, "width": self.width, "height": self.height,
            "bytes_len": self.bytes_len, "label": self.label,
        }


class SessionRecorder:
    """Hash-chained frame + step timeline with optional on-disk frame store."""

    def __init__(
        self,
        out_dir: str | Path | None = None,
        receipts: ReceiptLog | None = None,
        *,
        fps: int = DEFAULT_FPS,
        clock: Callable[[], int] | None = None,
        secrets: object | None = None,
        max_frames: int = MAX_FRAMES,
    ) -> None:
        if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= MAX_FPS:
            raise RecordingError(f"fps must be an integer in 1..{MAX_FPS}", "fps_invalid")
        if not isinstance(max_frames, int) or max_frames < 1:
            raise RecordingError("max_frames must be a positive integer")
        self.out_dir = Path(out_dir) if out_dir is not None else None
        self.fps = fps
        self._receipts = receipts
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._secrets = secrets
        self._max_frames = max_frames
        self._entries: list[dict[str, Any]] = []
        self._frames: list[FrameRecord] = []
        self._blobs: dict[str, bytes] = {}
        self._memory_bytes = 0
        self._prev = "GENESIS"
        self._start_ms = self._clock()
        self._closed: bool | dict[str, Any] = False
        self._manifest: dict[str, Any] | None = None

    def _append(self, kind: str, data: dict[str, Any], ts_ms: int) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "seq": len(self._entries), "kind": kind, "ts_ms": int(ts_ms),
            "prev": self._prev, "data": data,
        }
        entry["hash"] = _entry_hash(entry)
        self._prev = entry["hash"]
        self._entries.append(entry)
        return entry

    def _store_blob(self, digest: str, ext: str, data: bytes) -> None:
        if self.out_dir is not None:
            frames_dir = self.out_dir / "frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            target = frames_dir / f"{digest}.{ext}"
            if not target.exists():
                target.write_bytes(data)
            return
        if digest not in self._blobs:
            if self._memory_bytes + len(data) > MAX_MEMORY_BYTES:
                raise RecordingError("in-memory frame budget exceeded; pass out_dir",
                                     "frame_budget_exceeded")
            self._blobs[digest] = bytes(data)
            self._memory_bytes += len(data)

    def record_frame(
        self, image: bytes, *, width: int, height: int,
        ts_ms: int | None = None, label: str = "",
    ) -> FrameRecord:
        if self._closed:
            raise RecordingError("recorder is closed", "recorder_closed")
        if not isinstance(image, (bytes, bytearray)) or not image:
            raise RecordingError("frame must be non-empty bytes", "frame_invalid")
        if len(image) > MAX_FRAME_BYTES:
            raise RecordingError("frame exceeds the byte limit", "frame_too_large")
        ext = sniff_image(bytes(image))
        if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0
                   for v in (width, height)):
            raise RecordingError("width and height must be positive integers")
        if not isinstance(label, str):
            raise RecordingError("label must be a string")
        label = redact(label, secrets=self._secrets).text
        if len(label) > MAX_LABEL_CHARS:
            raise RecordingError(f"label must be at most {MAX_LABEL_CHARS} chars")
        if len(self._frames) >= self._max_frames:
            raise RecordingError("frame budget exceeded", "frame_budget_exceeded")
        digest = _digest(bytes(image))
        self._store_blob(digest, ext, bytes(image))
        ts = self._clock() if ts_ms is None else ts_ms
        record = FrameRecord(seq=len(self._frames), ts_ms=int(ts), sha256=digest,
                             ext=ext, width=width, height=height,
                             bytes_len=len(image), label=label)
        self._frames.append(record)
        self._append("frame", record.to_dict(), ts)
        return record

    def record_step(self, step: Mapping[str, Any], ts_ms: int | None = None) -> dict[str, Any]:
        if self._closed:
            raise RecordingError("recorder is closed", "recorder_closed")
        if not isinstance(step, Mapping):
            raise RecordingError("step must be a mapping")
        clean = redact_payload(dict(step), secrets=self._secrets)
        raw = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_STEP_BYTES:
            raise RecordingError("step record exceeds the byte limit", "step_too_large")
        ts = self._clock() if ts_ms is None else ts_ms
        return self._append("step", {"step": clean}, ts)

    def _build_manifest(self) -> dict[str, Any]:
        ended = self._clock()
        return {
            "schema": SCHEMA, "fps": self.fps, "started_at_ms": self._start_ms,
            "ended_at_ms": ended, "duration_ms": ended - self._start_ms,
            "frame_count": len(self._frames),
            "step_count": sum(1 for e in self._entries if e["kind"] == "step"),
            "frames": [f.to_dict() for f in self._frames],
            "entries": self._entries, "head": self._prev,
        }

    def export(self, out_dir: str | Path | None = None) -> dict[str, Any]:
        if self._closed:
            raise RecordingError("recorder is closed", "recorder_closed")
        target = Path(out_dir) if out_dir is not None else self.out_dir
        if target is None:
            raise RecordingError("no output directory for export", "export_requires_dir")
        target.mkdir(parents=True, exist_ok=True)
        if target != self.out_dir:
            (target / "frames").mkdir(parents=True, exist_ok=True)
            for frame in self._frames:
                dst = target / "frames" / f"{frame.sha256}.{frame.ext}"
                if not dst.exists():
                    data = self._blobs.get(frame.sha256)
                    if data is not None:
                        dst.write_bytes(data)
                    else:
                        src = self.out_dir / "frames" / f"{frame.sha256}.{frame.ext}"
                        dst.write_bytes(src.read_bytes())
        manifest = self._build_manifest()
        (target / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        lines = "".join(json.dumps(e, sort_keys=True) + "\n" for e in self._entries)
        (target / "timeline.jsonl").write_text(lines, encoding="utf-8")
        self._manifest = manifest
        return manifest

    def close(self) -> dict[str, Any]:
        if self._closed:
            return self._manifest or self._build_manifest()
        ended_ms = self._clock()
        self._append("close", {
            "frame_count": len(self._frames),
            "step_count": sum(1 for e in self._entries if e["kind"] == "step"),
            "duration_ms": ended_ms - self._start_ms,
        }, ended_ms)
        manifest = self.export(self.out_dir) if self.out_dir is not None else self._build_manifest()
        self._closed = True
        self._manifest = manifest
        if self._receipts is not None:
            self._receipts.append("recording.closed", {
                "manifest_sha256": _digest(json.dumps(
                    manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")),
                "frames": manifest["frame_count"], "steps": manifest["step_count"],
                "duration_ms": manifest["duration_ms"], "fps": self.fps,
                "head": manifest["head"],
            })
        return manifest

    def __enter__(self) -> "SessionRecorder":
        return self

    def __exit__(self, *_exc) -> None:
        if not self._closed:
            self.close()


def verify_recording(path: str | Path) -> tuple[bool, str]:
    """Recompute the manifest chain and every frame digest; fail closed."""
    root = Path(path)
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"cannot read manifest: {exc}"
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        return False, "manifest schema mismatch"
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        return False, "manifest entries missing"
    prev = "GENESIS"
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return False, f"entry {index} is not an object"
        if entry.get("seq") != index:
            return False, f"seq gap at {index}"
        if entry.get("prev") != prev:
            return False, f"prev mismatch at seq {index}"
        if entry.get("hash") != _entry_hash(entry):
            return False, f"hash mismatch at seq {index}"
        prev = entry["hash"]
    if manifest.get("head") != prev:
        return False, "head mismatch"
    frames = manifest.get("frames")
    if not isinstance(frames, list):
        return False, "frames missing"
    frame_entries = [e["data"] for e in entries if e.get("kind") == "frame"]
    if frames != frame_entries:
        return False, "frames do not match timeline"
    steps = sum(1 for e in entries if e.get("kind") == "step")
    if manifest.get("frame_count") != len(frames) or manifest.get("step_count") != steps:
        return False, "count mismatch"
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            return False, f"frame {index} is not an object"
        rel = f"frames/{frame.get('sha256')}.{frame.get('ext')}"
        try:
            data = (root / rel).read_bytes()
        except OSError:
            return False, f"frame {index} missing: {rel}"
        if len(data) != frame.get("bytes_len") or _digest(data) != frame.get("sha256"):
            return False, f"frame {index} digest mismatch"
        try:
            kind = sniff_image(data)
        except RecordingError:
            return False, f"frame {index} type mismatch"
        if kind != frame.get("ext"):
            return False, f"frame {index} type mismatch"
    timeline = root / "timeline.jsonl"
    if not timeline.exists():
        return False, "timeline.jsonl missing"
    try:
        lines = [ln for ln in timeline.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError as exc:
        return False, f"cannot read timeline: {exc}"
    if len(lines) != len(entries):
        return False, "timeline length mismatch"
    for index, line in enumerate(lines):
        try:
            parsed = json.loads(line)
        except ValueError:
            return False, f"timeline invalid JSON at {index}"
        if parsed != entries[index]:
            return False, f"timeline mismatch at {index}"
    return True, f"ok ({len(frames)} frames, {len(entries)} entries)"


def _ffmpeg_run(argv: Sequence[str]) -> Any:
    try:
        return subprocess.run(list(argv), capture_output=True, text=True,
                              timeout=COMMAND_TIMEOUT_S, shell=False)
    except FileNotFoundError:
        raise RecordingUnavailable(f"{argv[0]} is not installed") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise RecordingUnavailable(f"ffmpeg failed: {type(exc).__name__}") from None


def render_video(
    path: str | Path, out_path: str | Path, *, fps: int | None = None,
    runner: Callable[[Sequence[str]], Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Mux an exported recording's frames to MP4 with ffmpeg (fail closed)."""
    root = Path(path)
    ok, message = verify_recording(root)
    if not ok:
        raise RecordingError(f"recording does not verify: {message}", "recording_invalid")
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    frames = manifest["frames"]
    if not frames:
        raise RecordingError("recording has no frames", "recording_empty")
    rate = fps if fps is not None else manifest.get("fps", DEFAULT_FPS)
    if not isinstance(rate, int) or isinstance(rate, bool) or not 1 <= rate <= MAX_FPS:
        raise RecordingError(f"fps must be an integer in 1..{MAX_FPS}", "fps_invalid")
    tool = (which or shutil.which)("ffmpeg")
    if not tool:
        raise RecordingUnavailable("ffmpeg is not installed")
    concat = root / "frames.ffconcat"
    lines = ["ffconcat version 1.0"]
    for frame in frames:
        lines.append(f"file 'frames/{frame['sha256']}.{frame['ext']}'")
        lines.append(f"duration {1 / rate:.6f}")
    concat.write_text("\n".join(lines) + "\n", encoding="utf-8")
    argv = [tool, "-y", "-f", "concat", "-safe", "0", "-i", str(concat),
            "-vsync", "vfr", "-pix_fmt", "yuv420p", "-r", str(rate), str(out_path)]
    try:
        proc = (runner or _ffmpeg_run)(argv)
    except RecordingError:
        raise
    except FileNotFoundError:
        raise RecordingUnavailable("ffmpeg is not installed") from None
    except Exception as exc:
        raise RecordingUnavailable(f"ffmpeg failed: {type(exc).__name__}") from None
    if getattr(proc, "returncode", 1) != 0:
        detail = (getattr(proc, "stderr", "") or "").strip()[:200]
        raise RecordingUnavailable(f"ffmpeg exited {getattr(proc, 'returncode', 1)}: {detail}")
    out = Path(out_path)
    if not out.exists():
        raise RecordingUnavailable("ffmpeg reported success but wrote no file")
    return {"ok": True, "out": str(out), "frames": len(frames), "fps": rate,
            "bytes": out.stat().st_size}
