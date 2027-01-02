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
from savvy.display_topology import Display, DisplayTopology  # noqa: E402
from savvy.drivers import screen  # noqa: E402
from savvy.drivers.screen import CaptureError  # noqa: E402
from savvy.drivers.screen_win import CapturedFrame  # noqa: E402
from savvy.perception import Rect  # noqa: E402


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
        self.assertIsNone(result.display_id)
        self.assertIsNone(result.source)
        self.assertNotIn("display_id", result.to_dict())
        self.assertNotIn("source_bounds", result.to_dict())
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

    def test_windows_delegates_to_detailed_powershell_driver(self):
        def captured(width, height, *, display_id):
            frame = bytes([7]) * (width * height)
            return CapturedFrame(frame, width, height, "display-primary",
                                 Rect(0, 0, width, height))

        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed", captured):
            result = screen.capture_with(2, 2, platform="windows", env={"SAVVY_LIVE": "1"})
        self.assertEqual(result.tool, "powershell")
        self.assertEqual(result.frame, bytes([7]) * 4)
        self.assertEqual(result.display_id, "display-primary")
        short = lambda w, h, *, display_id: CapturedFrame(
            b"\x07", w, h, "display-primary", Rect(0, 0, w, h))
        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed", short):
            with self.assertRaises(CaptureError):
                screen.capture_with(2, 2, platform="windows", env={"SAVVY_LIVE": "1"})
        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed") as capture:
            with self.assertRaises(CaptureError):
                screen.capture_with(2, 2, platform="windows", env={})
        capture.assert_not_called()

    def test_windows_virtual_capture_maps_negative_desktop_coordinates(self):
        topology = DisplayTopology((
            Display("left", -1920, 0, 1920, 1080, primary=True),
            Display("right", 0, 0, 1920, 1080),
        ))
        captured = CapturedFrame(bytes((1, 2)), 2, 1, "virtual",
                                 Rect(-1920, 0, 3840, 1080))
        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed",
                        return_value=captured) as capture:
            result = screen.capture_with(
                2, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                display_id="VIRTUAL", topology=topology)
        capture.assert_called_once_with(2, 1, display_id="VIRTUAL")
        self.assertEqual(result.to_desktop(0, 0), (-1920, 0))
        self.assertEqual(result.to_desktop(1, 0), (0, 0))
        self.assertEqual(result.from_desktop(0, 0), (1, 0))
        self.assertEqual(result.normalized_to_desktop(1, 0), (0, 0))
        self.assertEqual(result.to_dict()["source_bounds"], {
            "x": -1920, "y": 0, "width": 3840, "height": 1080,
        })
        with self.assertRaises(CaptureError):
            result.to_desktop(2, 0)
        with self.assertRaises(CaptureError):
            result.from_desktop(3840, 0)
        with self.assertRaises(CaptureError):
            result.normalized_to_desktop(float("nan"), 0)

    def test_windows_named_display_and_stale_topology_fail_closed(self):
        topology = DisplayTopology((
            Display("primary-id", 0, 0, 100, 100, primary=True),
            Display("secondary-id", -100, 20, 100, 100),
        ))
        captured = CapturedFrame(b"\x00", 1, 1, "secondary-id",
                                 Rect(-100, 20, 100, 100))
        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed",
                        return_value=captured):
            result = screen.capture_with(
                1, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                display_id="SECONDARY-ID", topology=topology)
            self.assertEqual(result.display_id, "secondary-id")
            result = screen.capture_with(
                1, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                display_id="secondary-id", topology=topology)
            self.assertEqual(result.to_desktop(0, 0), (-100, 20))
            with self.assertRaises(CaptureError):
                screen.capture_with(
                    1, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                    display_id="missing", topology=topology)
        stale = CapturedFrame(b"\x00", 1, 1, "secondary-id",
                              Rect(-100, 0, 100, 100))
        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed",
                        return_value=stale):
            with self.assertRaises(CaptureError):
                screen.capture_with(
                    1, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                    display_id="secondary-id", topology=topology)

    def test_windows_named_primary_uses_the_supplied_topology(self):
        topology = DisplayTopology((
            Display("right-id", 0, 0, 100, 100, primary=True),
            Display("left-id", -100, 0, 100, 100),
        ))
        captured = CapturedFrame(b"\x00", 1, 1, "right-id",
                                 Rect(0, 0, 100, 100))
        with mock.patch("savvy.drivers.screen_win.capture_raw_detailed",
                        return_value=captured):
            result = screen.capture_with(
                1, 1, platform="windows", env={"SAVVY_LIVE": "1"},
                display_id="PRIMARY", topology=topology)
        self.assertEqual(result.display_id, "right-id")
        self.assertEqual(result.to_desktop(0, 0), (0, 0))

    def test_capture_mapping_and_non_windows_selection_require_real_geometry(self):
        geometry_free = screen.CaptureResult(
            frame=b"\x00", tool="fake", platform="linux", width=1, height=1)
        with self.assertRaises(CaptureError):
            geometry_free.to_desktop(0, 0)
        with self.assertRaises(CaptureError):
            screen.capture_with(
                1, 1, platform="linux", env={"SAVVY_LIVE": "1"}, display_id="HDMI-1")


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
        """Env is read at each call, while text stays the default form."""
        frame = bytes([(i % 251) + 1 for i in range(8)])
        with mock.patch.object(screen, "capture_live", return_value=frame) as patched:
            self.assertEqual(observe._default_capture(4, 2), frame)
        patched.assert_called_once_with(4, 2, capture_form="env")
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
        with redirect_stdout(out), mock.patch.object(screen, "capture_with", return_value=result) as capture:
            code = screen_cli.main(["--live", "--json"])
        capture.assert_called_once_with(
            960, 540, gate=False, display_id="primary", capture_form="env")
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["tool"], "import")
        self.assertEqual(payload["distinct_values"], 2)
        self.assertNotIn("display_id", payload)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(screen, "capture_with", return_value=result):
            self.assertEqual(screen_cli.main(["--live"]), 0)
        self.assertIn("via import (2 gray bytes", out.getvalue())
        self.assertNotIn("primary", out.getvalue())

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(
                screen, "capture_with", side_effect=CaptureError("no display")):
            self.assertEqual(screen_cli.main(["--live"]), 1)
        self.assertIn("capture failed", err.getvalue())

    def test_cli_forwards_windows_display_and_reports_source(self):
        result = screen.CaptureResult(
            frame=b"\x01", tool="powershell", platform="windows", width=1, height=1,
            display_id="virtual", source=Rect(-100, 0, 200, 100))
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
                screen, "capture_with", return_value=result) as capture:
            code = screen_cli.main(["--live", "--display", "virtual", "--json"])
        self.assertEqual(code, 0)
        capture.assert_called_once_with(
            screen.DEFAULT_WIDTH, screen.DEFAULT_HEIGHT, gate=False,
            display_id="virtual", capture_form="env")
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["display_id"], "virtual")
        self.assertEqual(payload["source_bounds"]["x"], -100)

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


if __name__ == "__main__":
    unittest.main()
