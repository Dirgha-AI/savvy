# Session recording (timeline + frames)

`savvy.recording` records a session as one hash-chained timeline of **frames**
(PNG/JPEG/GIF/WebP bytes) and **steps** (action kind, status, detail), with
content-addressed frame files and an offline-verifiable manifest.

```python
from savvy.recording import SessionRecorder, verify_recording, render_video

with SessionRecorder("out/rec", fps=4) as rec:
    rec.record_frame(png_bytes, width=1440, height=900, label="start")
    rec.record_step({"action": "click", "status": "allowed", "target": "Save"})
    rec.record_frame(png_bytes, width=1440, height=900)

ok, message = verify_recording("out/rec")
render_video("out/rec", "out/session.mp4", fps=4)   # needs ffmpeg
```

## Behaviour

- **Frames** are sniffed by magic bytes (`png`, `jpg`, `gif`, `webp`; anything
  else fails closed), capped at 8 MiB each and 2 000 frames per session, and
  stored once per digest at `frames/<sha256>.<ext>`.
- **Steps** are redacted through `savvy.privacy` before entering the timeline
  and capped at 8 KiB serialized.
- **Timeline** entries are `{seq, kind, ts_ms, prev, data, hash}` where `hash`
  is SHA-256 over the canonical JSON without `hash`; `head` pins the last hash.
- **Export** writes `manifest.json` (`savvy.recording.v1`), `timeline.jsonl`
  and the frames. Without `out_dir`, frames stay in memory (16 MiB budget) and
  `export(dir)` materialises them.
- **`verify_recording(dir)`** recomputes every entry hash/link, the head, every
  frame digest and type, and the timeline mirror; any mismatch fails closed.
- **`render_video(dir, out, fps=None, runner=None, which=None)`** verifies the
  recording, writes a `frames.ffconcat` list and runs `ffmpeg` (`shell=False`)
  to produce an MP4. A missing `ffmpeg`, non-zero exit or missing output raises
  `RecordingUnavailable`.
- **Receipt:** `close()` appends one hash-only `recording.closed` receipt
  (`manifest_sha256`, frame/step counts, duration, fps, head).

## CLI

```bash
savvy record verify DIR [--json]
savvy record video DIR --out FILE [--fps N] [--json]
```

`verify` exits `0` on a valid recording and `1` otherwise; `video` exits `0`
after writing the MP4 and `1` on any failure (including a missing `ffmpeg`).
