"""Vision-only screen parsing tests: OCR TSV, icon detection, set-of-marks."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import screen_parse  # noqa: E402
import struct  # noqa: E402
import zlib  # noqa: E402


def decode_gray_png(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, width, height = 8, b"", 0, 0
    while pos < len(png):
        length, kind = struct.unpack(">I4s", png[pos:pos + 8])
        pos += 8
        data = png[pos:pos + length]
        pos += length + 4
        if kind == b"IHDR":
            width, height = struct.unpack(">II", data[:8])
        elif kind == b"IDAT":
            idat += data
        elif kind == b"IEND":
            break
    raw = zlib.decompress(idat)
    pixels = b"".join(raw[y * (width + 1) + 1:(y + 1) * (width + 1)]
                      for y in range(height))
    return width, height, pixels
from savvy.screen_parse import (  # noqa: E402
    Box, ParsedElement, ScreenParseError, ScreenParser, detect_icons,
    encode_png_gray, legend, parse_ocr_tsv, render_set_of_marks, tesseract_tsv,
)

W, H = 64, 48


def blank(value=10):
    return bytes([value]) * (W * H)


def with_box(frame, x, y, w, h, value=230):
    data = bytearray(frame)
    for py in range(y, y + h):
        for px in range(x, x + w):
            data[py * W + px] = value
    return bytes(data)


TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    "5\t1\t1\t1\t1\t1\t10\t10\t40\t18\t95.2\tPress Me\n"
    "5\t1\t1\t1\t1\t2\t60\t10\t20\t18\t12\tnoise\n"
    "5\t1\t1\t1\t1\t3\t10\t40\t30\t12\t61.0\tSave\n"
    "5\t1\t1\t1\t1\t4\t40\t40\t0\t12\t90\tempty-box\n"
    "5\t1\t1\t1\t1\t5\t50\t40\t10\t10\t80\t\n"
)


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def fake_capture(width, height, frame):
    class Result:
        tool = "fake"
        pass

    result = Result()
    result.frame = frame
    return result


class IconDetectionTests(unittest.TestCase):
    def test_finds_icon_like_box_and_skips_noise_and_small_shapes(self):
        frame = with_box(blank(), 8, 8, 20, 20)
        frame = with_box(frame, 44, 10, 5, 5)          # too small
        noisy = bytearray(frame)
        noisy[2 * W + 30] = 255                         # single edge pixel
        boxes = detect_icons(bytes(noisy), W, H)
        self.assertEqual(len(boxes), 1)
        self.assertEqual((boxes[0].x, boxes[0].y, boxes[0].w, boxes[0].h),
                         (7, 7, 21, 21))
        self.assertEqual(boxes[0].center, (17, 17))

    def test_size_and_component_bounds_are_enforced(self):
        frame = with_box(with_box(blank(), 4, 4, 20, 20), 36, 4, 20, 20)
        self.assertEqual(len(detect_icons(frame, W, H, max_components=1)), 1)
        self.assertEqual(detect_icons(frame, W, H, max_components=0), [])
        self.assertEqual(detect_icons(frame, W, H, min_side=30), [])
        self.assertEqual(detect_icons(frame, W, H, max_side=10), [])
        blank_boxes = detect_icons(blank(), W, H)
        self.assertEqual(blank_boxes, [])

    def test_edge_mask_rejects_wrong_frame_size(self):
        with self.assertRaises(ScreenParseError):
            screen_parse.edge_mask(b"\x00", 4, 4)


class OcrTests(unittest.TestCase):
    def test_parse_ocr_tsv_filters_confidence_and_bad_rows(self):
        words = parse_ocr_tsv(TSV, min_confidence=40.0)
        self.assertEqual([w.name for w in words], ["Press Me", "Save"])
        self.assertEqual(words[0].bounds, (10, 10, 40, 18))
        self.assertEqual(words[0].source, "ocr")
        self.assertEqual(words[0].role, "text")
        self.assertAlmostEqual(words[0].confidence, 0.952)
        self.assertEqual(len(parse_ocr_tsv(TSV, min_confidence=0.0)), 3)
        self.assertEqual(parse_ocr_tsv(""), [])
        self.assertEqual(parse_ocr_tsv("bad\trow"), [])
        inf_row = "5\t1\t1\t1\t1\t1\tinf\t10\t40\t18\t95\tNo\n"
        self.assertEqual(parse_ocr_tsv(inf_row), [])
        nan_row = "5\t1\t1\t1\t1\t1\t10\t10\t40\t18\tnan\tNan\n"
        self.assertEqual(parse_ocr_tsv(nan_row), [])

    def test_tesseract_runner_argv_and_failures(self):
        argv_seen = []

        def runner(argv, timeout):
            argv_seen.append(argv)
            png_path = Path(argv[1])
            assert png_path.read_bytes().startswith(b"\x89PNG")
            return FakeProc(stdout=TSV)

        png = encode_png_gray(bytes([1, 2, 3, 4]), 2, 2)
        text = tesseract_tsv(png, runner=runner)
        self.assertEqual(text, TSV)
        self.assertEqual(argv_seen[0][0], "tesseract")
        self.assertEqual(argv_seen[0][2:], ["stdout", "--psm", "11", "tsv"])
        with self.assertRaises(ScreenParseError):
            tesseract_tsv(png, runner=lambda a, t: FakeProc(returncode=1, stderr="boom"))
        with self.assertRaises(ScreenParseError):
            tesseract_tsv(png, runner=lambda a, t: (_ for _ in ()).throw(OSError("gone")))


class MarksTests(unittest.TestCase):
    def test_set_of_marks_png_roundtrip_and_legend(self):
        frame = with_box(blank(), 8, 8, 20, 20)
        elements = [ParsedElement("icon", "icon", "icon@8,8", (8, 8, 20, 20)),
                    ParsedElement("ocr", "text", "Save", (40, 20, 10, 6), 0.9)]
        png = render_set_of_marks(frame, W, H, elements)
        width, height, gray = decode_gray_png(png)
        self.assertEqual((width, height), (W, H))
        self.assertEqual(max(gray), 255)
        self.assertEqual(gray[8 * W + 8], 255)          # mark border drawn
        self.assertEqual(gray[10 * W + 10], 255)        # mark digit drawn
        dense = [ParsedElement("ocr", "text", str(i), (1, 1, 2, 2))
                 for i in range(1001)]
        self.assertTrue(render_set_of_marks(frame, W, H, dense).startswith(b"\x89PNG"))
        self.assertEqual(legend(elements)[1],
                         {"mark": 2, "source": "ocr", "role": "text",
                          "name": "Save", "bounds": [40, 20, 10, 6]})
        offscreen = [ParsedElement("ocr", "text", "gone", (W + 5, 2, 10, 5))]
        png2 = render_set_of_marks(frame, W, H, offscreen)
        self.assertEqual(decode_gray_png(png2)[2], frame)
        with self.assertRaises(ScreenParseError):
            render_set_of_marks(b"\x00", W, H, elements)
        self.assertTrue(encode_png_gray(bytes([1, 2, 3, 4]), 2, 2).startswith(b"\x89PNG"))

    def test_box_and_element_dicts(self):
        self.assertEqual(Box(1, 2, 3, 4).to_list(), [1, 2, 3, 4])
        element = ParsedElement("ocr", "text", "hi", (1, 2, 3, 4), 0.5)
        self.assertEqual(element.to_dict()["confidence"], 0.5)


class ParserTests(unittest.TestCase):
    def test_elements_sorts_ocr_and_icons_in_reading_order(self):
        frame = with_box(blank(), 8, 8, 20, 20)
        parser = ScreenParser()
        elements = parser.elements(frame, W, H, ocr_tsv=TSV)
        self.assertEqual([e.source for e in elements], ["icon", "ocr", "ocr"])
        self.assertEqual([e.name for e in elements], ["icon@7,7", "Press Me", "Save"])

    def test_live_requires_gate(self):
        with self.assertRaises(ScreenParseError) as ctx:
            ScreenParser(env={}, capture=lambda w, h: blank()).parse_live(W, H)
        self.assertIn("SAVVY_LIVE", str(ctx.exception))

    def test_parse_live_with_injected_capture_and_ocr(self):
        frame = with_box(blank(), 8, 8, 20, 20)
        parser = ScreenParser(env={"SAVVY_LIVE": "1"},
                              capture=lambda w, h: fake_capture(w, h, frame),
                              ocr=lambda: TSV)
        result = parser.parse_live(W, H)
        self.assertEqual(result["width"], W)
        self.assertEqual(result["capture"], "fake")
        self.assertTrue(result["ocr_used"])
        self.assertEqual(result["ocr_error"], "")
        self.assertEqual([e.name for e in result["elements"]],
                         ["icon@7,7", "Press Me", "Save"])
        self.assertEqual(len(result["legend"]), 3)
        self.assertEqual(decode_gray_png(result["marks_png"])[:2], (W, H))

    def test_parse_live_ocr_failure_is_reported_not_raised(self):
        frame = with_box(blank(), 8, 8, 20, 20)

        def failing_ocr():
            raise ScreenParseError("tesseract failed: boom")

        parser = ScreenParser(env={"SAVVY_LIVE": "1"},
                              capture=lambda w, h: frame,
                              ocr=failing_ocr)
        result = parser.parse_live(W, H)
        self.assertFalse(result["ocr_used"])
        self.assertIn("boom", result["ocr_error"])
        self.assertEqual([e.source for e in result["elements"]], ["icon"])

    def test_missing_tesseract_is_reported(self):
        frame = with_box(blank(), 8, 8, 20, 20)
        parser = ScreenParser(env={"SAVVY_LIVE": "1"}, capture=lambda w, h: frame)
        parser.tesseract = ""
        result = parser.parse_live(W, H)
        self.assertFalse(result["ocr_used"])
        self.assertIn("tesseract", result["ocr_error"])
        self.assertEqual([e.source for e in result["elements"]], ["icon"])

    def test_runner_returning_none_fails_closed(self):
        png = encode_png_gray(bytes([1, 2, 3, 4]), 2, 2)
        with self.assertRaises(ScreenParseError):
            tesseract_tsv(png, runner=lambda a, t: None)

    def test_parse_live_rejects_bad_capture(self):
        parser = ScreenParser(env={"SAVVY_LIVE": "1"}, capture=lambda w, h: b"\x01")
        with self.assertRaises(ScreenParseError):
            parser.parse_live(W, H)

        def exploding(w, h):
            raise RuntimeError("no display")

        parser = ScreenParser(env={"SAVVY_LIVE": "1"}, capture=exploding)
        with self.assertRaises(ScreenParseError) as ctx:
            parser.parse_live(W, H)
        self.assertIn("no display", str(ctx.exception))
        with self.assertRaises(ScreenParseError):
            ScreenParser(env={"SAVVY_LIVE": "1"}, capture=exploding).parse_live(0, H)


class CliTests(unittest.TestCase):
    def test_dry_run_and_live_json_and_out(self):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
                screen_parse.shutil, "which", lambda name: None):
            code = screen_parse.main([])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())

        frame = with_box(blank(), 8, 8, 20, 20)
        live = ScreenParser(env={"SAVVY_LIVE": "1"},
                            capture=lambda w, h: frame, ocr=lambda: TSV)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "marks.png"
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.object(
                    screen_parse, "ScreenParser", lambda **kw: live):
                code = screen_parse.main(["--live", "--width", str(W), "--height",
                                          str(H), "--json", "--out", str(target)])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["count"], 3)
            self.assertEqual(payload["legend"][0]["name"], "icon@7,7")
            self.assertTrue(target.read_bytes().startswith(b"\x89PNG"))

        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(
                screen_parse, "ScreenParser",
                lambda **kw: (_ for _ in ()).throw(ScreenParseError("no display"))):
            self.assertEqual(screen_parse.main(["--live"]), 1)
        self.assertIn("parse-screen failed", err.getvalue())

    def test_cli_dispatch(self):
        from savvy import cli

        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
                screen_parse.shutil, "which", lambda name: None):
            code = cli.main(["parse-screen"])
        self.assertEqual(code, 0)
        self.assertIn("parse-screen", out.getvalue())


if __name__ == "__main__":
    unittest.main()
