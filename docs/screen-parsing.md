# Vision-only screen parsing (`savvy.screen_parse`, `savvy parse-screen`)

Parses pixels with no DOM and no accessibility tree:

- **OCR** — `parse_ocr_tsv` turns Tesseract TSV into text elements (empty
  words and words below `min_confidence` dropped, confidence normalised to
  0-1); `tesseract_tsv` runs `tesseract <png> stdout --psm 11 tsv` on a temp
  file.
- **Icon detection** — `detect_icons` labels edge pixels (right/down neighbour
  differs by more than `delta`) into 8-connected components and keeps boxes
  that pass size (`min_side`..`max_side`), aspect (0.25..4) and edge-count
  bounds. Boxes carry one pixel of surrounding context.
- **Set-of-marks** — `render_set_of_marks` draws numbered boxes and 3x5
  digits over the gray frame and returns a gray PNG (`encode_png_gray`);
  `legend(elements)` lists the 1-based mark numbers, source, role, name and
  bounds.
- **`ScreenParser`** — composes all three. `elements(frame, w, h, ocr_tsv=...)`
  is the pure parse in reading order; `parse_live(w, h)` captures through
  `savvy.drivers.screen`, runs OCR when Tesseract is installed, and returns
  `{width, height, capture, elements, legend, ocr_used, ocr_error, marks_png}`.

The live path requires `SAVVY_LIVE=1` unless called behind `--live`. A missing
OCR binary degrades to icons only and is reported in `ocr_error`; a failed
capture or bad frame raises `ScreenParseError`.

```bash
savvy parse-screen                                   # dry run: pipeline + OCR availability
savvy parse-screen --live --json --out marks.png     # parse the screen, write the marks PNG
```

Tests: `tests/test_screen_parse.py` (hermetic: synthetic gray frames, injected
capture/OCR/runner).
