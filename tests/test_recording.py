"""Session recording tests: hash chain, frame store, verify, video render, CLI."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.recording import (  # noqa: E402
    RecordingError, RecordingUnavailable, SessionRecorder, render_video,
    sniff_image, verify_recording,
)
from savvy.recording_cli import main as record_main  # noqa: E402
from savvy.receipts import ReceiptLog, verify as verify_receipts  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"frame-one"
PNG2 = b"\x89PNG\r\n\x1a\n" + b"frame-two"
JPG = b"\xff\xd8\xff" + b"jpeg-body"


class RecorderTests(unittest.TestCase):
    def _clock(self):
        state = {"t": 1000}

        def tick():
            state["t"] += 10
            return state["t"]

        return tick

    def test_record_export_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "receipts.jsonl"
            rec = SessionRecorder(Path(tmp) / "rec", receipts=ReceiptLog(log_path),
                                  clock=self._clock())
            f0 = rec.record_frame(PNG, width=640, height=480,
                                  label="start ada@example.com")
            f1 = rec.record_frame(PNG, width=640, height=480)
            f2 = rec.record_frame(JPG, width=100, height=50)
            self.assertEqual((f0.ext, f1.ext, f2.ext), ("png", "png", "jpg"))
            self.assertEqual(f0.sha256, f1.sha256)
            rec.record_step({"action": "click", "status": "allowed",
                             "detail": "email ada@example.com"})
            manifest = rec.close()
            self.assertEqual(manifest["frame_count"], 3)
            self.assertEqual(manifest["step_count"], 1)
            ok, message = verify_recording(Path(tmp) / "rec")
            self.assertTrue(ok, message)
            self.assertEqual(len(list((Path(tmp) / "rec" / "frames").iterdir())), 2)
            self.assertTrue((Path(tmp) / "rec" / "timeline.jsonl").exists())
            step = [e for e in manifest["entries"] if e["kind"] == "step"][0]
            self.assertEqual(step["data"]["step"]["detail"], "email [EMAIL]")
            self.assertEqual(manifest["entries"][-1]["kind"], "close")
            self.assertEqual(manifest["frames"][0]["label"], "start [EMAIL]")
            self.assertTrue(verify_receipts(log_path)[0])
            receipts_text = log_path.read_text(encoding="utf-8")
            self.assertNotIn("ada@example.com", receipts_text)
            record = json.loads(receipts_text.splitlines()[0])
            self.assertEqual(record["kind"], "recording.closed")
            self.assertEqual(record["payload"]["frames"], 3)

    def test_memory_mode_export_to_dir(self):
        rec = SessionRecorder(clock=self._clock())
        rec.record_frame(PNG, width=10, height=10)
        rec.record_step({"action": "type", "status": "allowed"})
        with tempfile.TemporaryDirectory() as tmp:
            manifest = rec.export(tmp)
            self.assertEqual(manifest["frame_count"], 1)
            self.assertEqual(manifest["entries"][-1]["kind"], "step")
            self.assertTrue(verify_recording(tmp)[0])
        rec.close()

    def test_errors_fail_closed(self):
        rec = SessionRecorder(clock=self._clock(), max_frames=1)
        with self.assertRaises(RecordingError):
            rec.record_frame(b"not an image", width=1, height=1)
        with self.assertRaises(RecordingError):
            rec.record_frame(PNG, width=0, height=1)
        with self.assertRaises(RecordingError):
            rec.record_frame(PNG, width=1, height=1, ts_ms=1, label="x" * 65)
        rec.record_frame(PNG, width=1, height=1)
        with self.assertRaises(RecordingError):
            rec.record_frame(PNG2, width=1, height=1)
        with self.assertRaises(RecordingError):
            SessionRecorder(fps=0)
        with self.assertRaises(RecordingError):
            SessionRecorder().export()
        with self.assertRaises(RecordingError):
            SessionRecorder().record_step(["not", "a", "mapping"])  # type: ignore[arg-type]
        with self.assertRaises(RecordingError):
            SessionRecorder().record_step({"huge": "x" * 9000})
        rec.close()
        with self.assertRaises(RecordingError):
            rec.record_step({"action": "click"})
        with self.assertRaises(RecordingError):
            rec.export()

    def test_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "rec"
            rec = SessionRecorder(root, clock=self._clock())
            rec.record_frame(PNG, width=10, height=10)
            rec.record_frame(PNG2, width=10, height=10)
            rec.close()
            self.assertTrue(verify_recording(root)[0])
            manifest_path = root / "manifest.json"
            original = manifest_path.read_text(encoding="utf-8")
            # broken chain: edit a step into the entries
            tampered = json.loads(original)
            tampered["entries"][0]["data"]["width"] = 11
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            ok, message = verify_recording(root)
            self.assertFalse(ok)
            self.assertIn("hash mismatch", message)
            # wrong head
            tampered = json.loads(original)
            tampered["head"] = "0" * 64
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            self.assertFalse(verify_recording(root)[0])
            manifest_path.write_text(original, encoding="utf-8")
            self.assertTrue(verify_recording(root)[0])
            # frames array not bound to the hash chain
            tampered = json.loads(original)
            tampered["frames"] = list(reversed(tampered["frames"]))
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            ok, message = verify_recording(root)
            self.assertFalse(ok)
            self.assertIn("frames do not match timeline", message)
            # count mismatch
            tampered = json.loads(original)
            tampered["frame_count"] = 9
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            self.assertIn("count mismatch", verify_recording(root)[1])
            manifest_path.write_text(original, encoding="utf-8")
            # missing / malformed timeline mirror
            timeline = root / "timeline.jsonl"
            timeline_text = timeline.read_text(encoding="utf-8")
            lines = timeline_text.splitlines()
            timeline.write_text("\n".join(["{not json", *lines[1:]]) + "\n", encoding="utf-8")
            self.assertIn("timeline invalid JSON", verify_recording(root)[1])
            timeline.unlink()
            ok, message = verify_recording(root)
            self.assertFalse(ok)
            self.assertIn("timeline.jsonl missing", message)
            timeline.write_text(timeline_text, encoding="utf-8")
            # damaged frame bytes
            frame = next((root / "frames").iterdir())
            frame.write_bytes(b"\x89PNG\r\n\x1a\n" + b"changed")
            ok, message = verify_recording(root)
            self.assertFalse(ok)
            self.assertIn("digest mismatch", message)

    def test_sniff_image(self):
        self.assertEqual(sniff_image(b"GIF89a..."), "gif")
        self.assertEqual(sniff_image(b"RIFF\x00\x00\x00\x00WEBPxx"), "webp")
        with self.assertRaises(RecordingError):
            sniff_image(b"plain text")


class VideoTests(unittest.TestCase):
    def _exported(self, tmp: str) -> Path:
        root = Path(tmp) / "rec"
        rec = SessionRecorder(root, clock=lambda: 5)
        rec.record_frame(PNG, width=10, height=10)
        rec.record_frame(JPG, width=10, height=10)
        rec.close()
        return root

    def test_render_video_argv_and_output(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            root = self._exported(tmp)
            out = Path(tmp) / "out.mp4"

            def runner(argv):
                seen.append(list(argv))
                out.write_bytes(b"mp4-bytes")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            result = render_video(root, out, fps=2, runner=runner,
                                  which=lambda name: "/usr/bin/ffmpeg")
            self.assertEqual(result["frames"], 2)
            self.assertEqual(result["fps"], 2)
            self.assertEqual(result["bytes"], len(b"mp4-bytes"))
            argv = seen[0]
            self.assertEqual(argv[0], "/usr/bin/ffmpeg")
            self.assertIn("-f", argv)
            self.assertIn("concat", argv)
            self.assertEqual(argv[-1], str(out))
            concat = (root / "frames.ffconcat").read_text(encoding="utf-8")
            self.assertIn("duration 0.500000", concat)
            self.assertEqual(concat.count("file 'frames/"), 2)

    def test_render_video_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._exported(tmp)
            with self.assertRaises(RecordingUnavailable):
                render_video(root, Path(tmp) / "x.mp4", which=lambda name: None)

            def failing(argv):
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

            with self.assertRaises(RecordingUnavailable):
                render_video(root, Path(tmp) / "x.mp4", runner=failing,
                             which=lambda name: "/usr/bin/ffmpeg")

            def silent(argv):
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            with self.assertRaises(RecordingUnavailable):
                render_video(root, Path(tmp) / "x.mp4", runner=silent,
                             which=lambda name: "/usr/bin/ffmpeg")
            with self.assertRaises(RecordingError):
                render_video(root, Path(tmp) / "x.mp4", fps=0, runner=silent,
                             which=lambda name: "/usr/bin/ffmpeg")
            empty = Path(tmp) / "empty"
            SessionRecorder(empty, clock=lambda: 5).close()
            with self.assertRaises(RecordingError):
                render_video(empty, Path(tmp) / "x.mp4", which=lambda name: "/usr/bin/ffmpeg")


class CliTests(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = record_main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_verify_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = SessionRecorder(tmp, clock=lambda: 5)
            rec.record_frame(PNG, width=1, height=1)
            rec.close()
            code, out, _ = self._run(["verify", tmp, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["ok"])
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text("{}", encoding="utf-8")
            code, out, _ = self._run(["verify", tmp])
            self.assertEqual(code, 1)
            self.assertIn("schema mismatch", out)
            code, out, _ = self._run(["video", tmp, "--out", str(Path(tmp) / "v.mp4"), "--json"])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])


if __name__ == "__main__":
    unittest.main()
