"""Live cross-platform screen capture tests: hermetic fakes, no display needed."""
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import live_gate, observe, screen_cli  # noqa: E402
from savvy.drivers import screen  # noqa: E402
from savvy.drivers.screen import CaptureError  # noqa: E402


def png_bytes(width, height, rows, color_type=2):
    """Minimal non-interlaced 8-bit PNG (filter 0) for decoder tests."""
    channels = {0: 1, 2: 3, 6: 4}[color_type]
    raw = b""
    for row in rows:
        flat = bytes(v for pixel in row for v in (pixel if isinstance(pixel, tuple) else (pixel,))[:channels])
        raw += b"\x00" + flat
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def bmp_bytes(width, height, rows, top_down=False):
    """Uncompressed 24-bit BMP; rows are top-down RGB tuples."""
    stride = ((width * 24 + 31) // 32) * 4
    data = bytearray()
    order = rows if top_down else list(reversed(rows))
    for row in order:
        line = bytearray()
        for r, g, b in row:
            line += bytes((b, g, r))
        line += b"\x00" * (stride - len(line))
        data += line
    info = struct.pack("<IiiHHIIiiII", 40, width, -height if top_down else height,
                       1, 24, 0, len(data), 2835, 2835, 0, 0)
    offset = 14 + len(info)
    header = struct.pack("<2sIHHI", b"BM", offset + len(data), 0, 0, offset)
    return header + info + bytes(data)


class FakeProc:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class CaptureTests(unittest.TestCase):
    def test_live_gate_is_required(self):
        touched = []
        with self.assertRaises(CaptureError) as ctx:
            screen.capture_live(4, 2, platform="linux", env={},
                                runner=lambda *a: touched.append(a))
        self.assertIn("SAVVY_LIVE", str(ctx.exception))
        self.assertEqual(touched, [])

    def test_linux_import_returns_gray_frame(self):
        frame = bytes(range(1, 19))  # 6x3
        calls = []

        def runner(argv, timeout):
            calls.append(argv)
            return FakeProc(stdout=frame)

        result = screen.capture_with(6, 3, platform="linux", env={"SAVVY_LIVE": "1"},
                                     runner=runner, which=lambda tool: "/usr/bin/" + tool)
        self.assertEqual(result.frame, frame)
        self.assertEqual(result.tool, "import")
        self.assertEqual(len(calls), 1)
        self.assertIn("gray:-", calls[0])
        self.assertEqual(result.to_dict()["distinct_values"], 18)
        self.assertEqual(len(result.sha256), 64)

    def test_linux_falls_back_to_grim_png(self):
        small = png_bytes(2, 1, [[(0, 0, 0), (255, 255, 255)]])
        calls = []

        def runner(argv, timeout):
            calls.append(argv[0])
            if argv[0] == "import":
                return FakeProc(returncode=1, stderr=b"cannot open display")
            if argv[0] == "grim":
                return FakeProc(stdout=small)
            return FakeProc(returncode=127)

        result = screen.capture_with(4, 2, platform="linux", env={"SAVVY_LIVE": "1"},
                                     runner=runner, which=lambda tool: tool)
        self.assertEqual(result.tool, "grim")
        self.assertEqual(calls, ["import", "grim"])
        self.assertEqual(result.frame, bytes([0, 0, 255, 255, 0, 0, 255, 255]))

    def test_linux_file_tool_path(self):
        payload = png_bytes(1, 1, [[(10, 20, 30)]])

        def runner(argv, timeout):
            Path(argv[-1]).write_bytes(payload)
            return FakeProc()

        result = screen.capture_with(2, 1, platform="linux", env={"SAVVY_LIVE": "1"},
                                     runner=runner, which=lambda tool: tool == "scrot")
        self.assertEqual(result.tool, "scrot")
        self.assertEqual(result.frame, bytes([20, 20]))

    def test_missing_tools_fail_closed(self):
        with self.assertRaises(CaptureError) as ctx:
            screen.capture_with(2, 2, platform="linux", env={"SAVVY_LIVE": "1"},
                                runner=lambda *a: FakeProc(), which=lambda tool: None)
        self.assertIn("install one of", str(ctx.exception))

    def test_wrong_raw_size_fails_closed(self):
        with self.assertRaises(CaptureError) as ctx:
            screen.capture_with(4, 4, platform="linux", env={"SAVVY_LIVE": "1"},
                                runner=lambda *a: FakeProc(stdout=b"\x01\x02"),
                                which=lambda tool: tool == "import")
        self.assertIn("expected 16", str(ctx.exception))

    def test_macos_screencapture_writes_bmp(self):
        payload = bmp_bytes(2, 2, [[(255, 0, 0), (0, 0, 0)],
                                   [(0, 255, 0), (0, 0, 255)]])
        argv_seen = []

        def runner(argv, timeout):
            argv_seen.append(argv)
            Path(argv[-1]).write_bytes(payload)
            return FakeProc()

        result = screen.capture_with(2, 2, platform="macos", env={"SAVVY_LIVE": "1"},
                                     runner=runner, which=lambda tool: tool)
        self.assertEqual(result.tool, "screencapture")
        self.assertEqual(result.platform, "macos")
        self.assertTrue(argv_seen[0][-1].endswith(".bmp"))
        self.assertEqual(argv_seen[0][:3], ["screencapture", "-x", "-t"])
        self.assertEqual(result.frame, bytes([85, 0, 85, 85]))

    def test_windows_delegates_to_powershell_driver(self):
        with mock.patch("savvy.drivers.screen_win.capture_raw",
                        lambda w, h: bytes([7]) * (w * h)):
            result = screen.capture_with(2, 2, platform="windows", env={"SAVVY_LIVE": "1"})
        self.assertEqual(result.tool, "powershell")
        self.assertEqual(result.frame, bytes([7]) * 4)
        with mock.patch("savvy.drivers.screen_win.capture_raw", lambda w, h: b"\x07"):
            with self.assertRaises(CaptureError):
                screen.capture_with(2, 2, platform="windows", env={"SAVVY_LIVE": "1"})
        with mock.patch("savvy.drivers.screen_win.capture_raw") as capture:
            with self.assertRaises(CaptureError):
                screen.capture_with(2, 2, platform="windows", env={})
        capture.assert_not_called()


class DecoderTests(unittest.TestCase):
    def test_png_rgb_rgba_and_gray(self):
        rgb = png_bytes(1, 1, [[(10, 20, 30)]])
        self.assertEqual(screen.png_to_rgb(rgb), (1, 1, bytes([10, 20, 30])))
        rgba = png_bytes(1, 1, [[(10, 20, 30, 255)]], color_type=6)
        self.assertEqual(screen.png_to_rgb(rgba), (1, 1, bytes([10, 20, 30])))
        gray = png_bytes(1, 1, [[80]], color_type=0)
        self.assertEqual(screen.png_to_rgb(gray), (1, 1, bytes([80, 80, 80])))
        with self.assertRaises(CaptureError):
            screen.png_to_rgb(b"not a png")

    def test_png_rejects_interlaced_and_corrupt(self):
        good = png_bytes(1, 1, [[(1, 2, 3)]])
        corrupt = good[:20] + good[20:].replace(b"IDAT", b"IDAX")
        with self.assertRaises(CaptureError):
            screen.png_to_rgb(corrupt)
        interlaced = bytearray(good)
        ihdr_at = interlaced.index(b"IHDR") + 4
        interlaced[ihdr_at + 12] = 1
        with self.assertRaises(CaptureError):
            screen.png_to_rgb(bytes(interlaced))

    def test_png_applies_up_and_sub_filters(self):
        # 2x2 RGB: row 0 filter Sub (1), row 1 filter Up (2).
        row0 = bytes([10, 20, 30, 5, 5, 5])           # Sub deltas -> decoded adds (5, 5, 5)
        row1 = bytes([1, 1, 1, 2, 2, 2])                # decoded = row0 + row1 bytes
        raw = bytes([1]) + row0 + bytes([2]) + row1
        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
        ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
        data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
        width, height, rgb = screen.png_to_rgb(data)
        self.assertEqual((width, height), (2, 2))
        self.assertEqual(rgb[:6], bytes([10, 20, 30, 15, 25, 35]))
        self.assertEqual(rgb[6:], bytes([11, 21, 31, 17, 27, 37]))

    def test_bmp_32bit_bitfield_masks(self):
        # BI_BITFIELDS (compression 3) 32-bit BGRA masks, top-down.
        width, height = 2, 1
        pixel_a = bytes([30, 20, 10, 255])   # B,G,R,A -> rgb (10, 20, 30)
        pixel_b = bytes([0, 0, 255, 255])    # B=0,G=0,R=255 -> rgb (255, 0, 0)
        data = pixel_a + pixel_b
        info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 32, 3,
                           len(data), 2835, 2835, 0, 0)
        masks = struct.pack("<III", 0x00FF0000, 0x0000FF00, 0x000000FF)
        header = struct.pack("<2sIHHI", b"BM", 14 + len(info) + len(masks) + len(data),
                             0, 0, 14 + len(info) + len(masks))
        payload = header + info + masks + data
        w, h, rgb = screen.bmp_to_rgb(payload)
        self.assertEqual((w, h), (2, 1))
        self.assertEqual(rgb, bytes([10, 20, 30, 255, 0, 0]))
        with self.assertRaises(CaptureError):
            screen.bmp_to_rgb(payload[:60])

    def test_bmp_bottom_up_and_top_down(self):
        rows = [[(255, 0, 0), (0, 0, 0)], [(0, 255, 0), (0, 0, 255)]]
        for top_down in (False, True):
            width, height, rgb = screen.bmp_to_rgb(bmp_bytes(2, 2, rows, top_down=top_down))
            self.assertEqual((width, height), (2, 2))
            self.assertEqual(rgb, bytes([255, 0, 0, 0, 0, 0, 0, 255, 0, 0, 0, 255]))
        with self.assertRaises(CaptureError):
            screen.bmp_to_rgb(b"BM" + b"\x00" * 20)

    def test_rgb_to_gray_samples_and_validates(self):
        rgb = bytes([255, 0, 0, 0, 0, 0])
        self.assertEqual(screen.rgb_to_gray(rgb, 2, 1, 2, 1), bytes([85, 0]))
        self.assertEqual(screen.rgb_to_gray(rgb, 2, 1, 1, 1), bytes([85]))
        with self.assertRaises(CaptureError):
            screen.rgb_to_gray(b"\x00", 2, 1, 1, 1)


class WiringTests(unittest.TestCase):
    def test_observe_default_capture_uses_live_driver_and_gate(self):
        frame = bytes([(i % 251) + 1 for i in range(8)])
        with mock.patch.object(screen, "capture_live", return_value=frame) as patched:
            self.assertEqual(observe._default_capture(4, 2), frame)
        patched.assert_called_once_with(4, 2)
        for platform in ("linux", "windows", "macos"):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SAVVY_LIVE", None)
                with mock.patch.object(screen, "platform_name", lambda: platform):
                    with self.assertRaises(CaptureError):
                        observe._default_capture(4, 2)

    def test_observer_reports_live_capture_result_and_error(self):
        frame = bytes([1, 2, 3, 4, 5, 6])
        with mock.patch.object(screen, "capture_live", return_value=frame):
            obs = observe.Observer(width=3, height=2).observe(use_uia=False)
        self.assertEqual(obs.frame, frame)
        self.assertIsNone(obs.error)
        self.assertEqual(len(obs.frame_sha256), 64)
        with mock.patch.object(screen, "capture_live",
                               side_effect=CaptureError("xdotool-free: no tool")):
            obs = observe.Observer(width=3, height=2).observe(use_uia=False)
        self.assertIsNone(obs.frame)
        self.assertIn("capture:", obs.error)

    def test_cli_dry_run_and_live_json(self):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
                screen, "available_tools", lambda platform: {"import": True, "grim": False}):
            code = screen_cli.main([])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())
        self.assertIn("import: installed", out.getvalue())

        result = screen.CaptureResult(frame=b"\x01\x02", tool="import",
                                      platform="linux", width=2, height=1)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(screen, "capture_with", return_value=result):
            code = screen_cli.main(["--live", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["tool"], "import")
        self.assertEqual(payload["distinct_values"], 2)

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(
                screen, "capture_with", side_effect=CaptureError("no display")):
            self.assertEqual(screen_cli.main(["--live"]), 1)
        self.assertIn("capture failed", err.getvalue())

    def test_cli_dispatch_through_savvy_cli(self):
        from savvy import cli

        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
                screen, "available_tools", lambda platform: {}):
            code = cli.main(["capture"])
        self.assertEqual(code, 0)
        self.assertIn("capture:", out.getvalue())

    def test_live_gate_screen_step(self):
        frame = bytes([i % 200 + 1 for i in range(320 * 180)])
        step = live_gate.screen_step("linux", capture=lambda w, h: screen.CaptureResult(
            frame=frame, tool="import", platform="linux", width=w, height=h))
        check = step()
        self.assertEqual(check.status, live_gate.PASS)
        self.assertEqual(check.code, "screen_capture_ok")
        self.assertIn("import", check.detail)
        self.assertEqual(len(check.evidence), 64)

        blank = live_gate.screen_step("linux", capture=lambda w, h: b"\x00" * (w * h))()
        self.assertEqual(blank.code, "screen_capture_blank")
        short = live_gate.screen_step("linux", capture=lambda w, h: b"\x01")()
        self.assertEqual(short.code, "screen_capture_failed")

        def boom(w, h):
            raise CaptureError("no tool")

        self.assertEqual(live_gate.screen_step("linux", capture=boom)().status, live_gate.FAIL)

    def test_screen_step_dispatches_by_platform(self):
        frame = bytes([i % 200 + 1 for i in range(6)])
        result = screen.CaptureResult(frame=frame, tool="fake", platform="windows",
                                      width=3, height=2)
        with mock.patch.object(screen, "capture_with", return_value=result) as patched:
            check = live_gate.screen_step("windows", width=3, height=2)()
        self.assertEqual(check.status, live_gate.PASS)
        patched.assert_called_once_with(3, 2, platform="windows", gate=False)

    def test_steps_for_includes_screen_step_on_every_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            for platform in ("linux", "windows", "macos"):
                with mock.patch.object(live_gate, "preflight_step",
                                       lambda p, *a: live_gate._named("preflight", lambda: live_gate.Check("preflight", live_gate.PASS, "ok"))):
                    names = [getattr(s, "__name__", "") for s in
                             live_gate.steps_for(platform, Path(tmp))]
                self.assertEqual(names[0], "preflight", platform)
                self.assertEqual(names[1], "perceive_screen", platform)


if __name__ == "__main__":
    unittest.main()
