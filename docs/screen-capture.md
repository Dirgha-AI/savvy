# Screen capture (live, cross-platform)

`savvy.drivers.screen` captures a display as a `width x height`
single-channel gray frame on Linux, macOS and Windows. Windows can capture the
primary display (the default), one named display or the complete virtual
desktop. Linux and macOS retain their existing whole-screen behavior
and reject explicit display selection rather than silently ignoring it.
They do not report a display identity without probing one. Reduced gray frames
feed `perception.changed_regions`. Optionally, the same result carries a
lossless full-screen PNG for a model.

Every real capture is **gated**: `capture_live(..., gate=True)` requires
`SAVVY_LIVE=1`, and the CLI is dry-run until `--live` is passed. The
`SAVVY_CAPTURE_FORM` setting for `Observer`'s default capture accepts exactly
`text` (the default) or `model-form`; other values report a capture error.

## CLI and display selection

```bash
savvy capture                        # dry run: list capture tools and whether they are installed
savvy capture --live --json          # capture a 960x540 frame using the default selection
savvy capture --live --display virtual --json
savvy capture --live --width 1920 --height 1080 --display '\\.\DISPLAY2'
```

`--display` is forwarded as `display_id` and accepts Windows
`Screen.DeviceName` case-insensitively. `primary` preserves the old behavior;
`virtual` uses `SystemInformation.VirtualScreen`, including displays to the
left of or above the primary display. Selection travels in an environment
variable, never in the PowerShell source. An unknown, ambiguous or malformed
display id fails closed. The CLI remains an explicitly gated, reduced-gray text
and metadata surface; it does not return native PNG bytes.

## Text form, unchanged default

`capture_with(width, height)` and `capture_live(width, height)` continue to
return reduced gray pixels, as do `CaptureResult.frame` and `capture_raw` on
Windows. `Observer` in text form retains its original byte input and gray diffs.
No image is saved automatically.

## Model form: lossless full-screen PNG

Enable the default observer's model input explicitly:

```bash
export SAVVY_LIVE=1
export SAVVY_CAPTURE_FORM=model-form
```

`capture_with(..., capture_form="model-form")` returns a `CaptureResult` with:

- `frame`: existing reduced gray bytes, with the same dimensions as before.
- `png`: complete `image/png` bytes, without a base64 conversion at capture.
- `png_width`, `png_height`: actual source image dimensions, which may be
  larger than the reduced gray dimensions. Normalized input coordinates retain
  the configured observation width and height, not these pixel dimensions.
- `to_dict()`: metadata and hashes only, never image bytes or base64 text.

Use `capture_form="env"` to read `SAVVY_CAPTURE_FORM` at call time. Passing
`capture_form="text"` or omitting it remains text even if the environment
requests model form. An invalid form raises `CaptureError` before any capture
runs. `png` is `None` in text form; a caller must not infer availability from a
successful gray frame.

`Observer` keeps `Observation.frame` and its consecutive diff source reduced and
gray. Its separate `Observation.image` contains PNG bytes only when model form
is active. `Observation.image_size` records native dimensions, `capture_form`
records the representation, and `frame_sha256` hashes the delivered image in
model form. `NativeLoop` sends that PNG as an `image_url` in the existing text
observation message. `LoopbackFrameSource` keeps gray diffing unchanged while
carrying the same optional image through to that loop; no image snapshot is
persisted. Existing overlay exclusions are masked from both outputs. Invalid,
missing or inconsistent pixels fail closed with an observation error, not a
fabricated frame. Native pixel coordinates must be mapped back to the
configured observation grid before being used with normalized actions.

## Capture candidates

| Platform | Order | Tool | Text form | Model form |
|---|---|---|---|---|
| Linux | 1 | ImageMagick `import` | `import -window root -depth 8 -resize WxH! gray:-` -> raw gray on stdout, exact size | `import -window root png:-` -> native full-screen PNG |
| Linux | 2 | `grim` (Wayland) | PNG on stdout -> stdlib PNG decoder -> nearest-neighbour gray sample | Same color source, lossless PNG |
| Linux | 3 | `scrot` | PNG to a temp file -> same decoder | Same color source, lossless PNG |
| Linux | 4 | `gnome-screenshot` | PNG to a temp file -> same decoder | Same color source, lossless PNG |
| macOS | 1 | `screencapture` | `screencapture -x -t bmp <tmp>` -> stdlib BMP decoder -> gray sample | Native color encoded as PNG |
| Windows | 1 | PowerShell 5.1 (`screen_win.py`) | `System.Drawing` BGRA capture of primary, selected display or virtual desktop -> gray + source geometry (`capture_raw`) | Native BGRA added by `capture_color` in the same process, with the same display selection and geometry |

Windows native and gray GDI reads occur in one PowerShell process. No shell,
PowerShell-window acknowledgement suppression, or new platform backend is
introduced. Existing omission of full-screen captures of secure desktop
surfaces remains an OS restriction, not a successful capture.

A tool that is not installed is skipped; a tool that runs and fails is named in
the error and the next candidate is tried. If every installed tool fails (or
none is installed) `CaptureError` is raised naming the last failures or the
tools to install. Nothing is retried silently and no command is ever passed to
a shell (`shell=False`, argv lists, bounded timeout). Temporary files use a
private temporary directory and are removed automatically.

Decoders and encoders are pure Python and stdlib only: 8-bit non-interlaced
PNG (gray, RGB, RGBA; filters 0-4) and uncompressed 24/32-bit BMP (bottom-up or
top-down). PNG encoding uses RGB, filter zero and zlib. No third-party imaging
package is required.

## Display mapping

On Windows, `capture_with` returns the actual `display_id` and physical
`source` rectangle on `CaptureResult`; JSON summaries expose these as
`display_id` and `source_bounds` (`x`, `y`, `width`, `height`). The bounds
are not inferred from the requested output size: PowerShell returns them from
the actual display selection in a small validated JSON header. This makes a
960x540 frame unambiguous when it represents several differently positioned
displays. Model-form captures carry the same geometry and honor `display_id`
and `topology`.

```python
from savvy.display_topology import detect_topology
from savvy.drivers.screen import capture_with

# Uses the same SAVVY_LIVE=1 / SAVVY_DISPLAYS policy as the topology probe.
topology = detect_topology()
result = capture_with(display_id="virtual", topology=topology)
physical_x, physical_y = result.to_desktop(480, 270)
normalized_x, normalized_y = 0.5, 0.5
physical_point = result.normalized_to_desktop(normalized_x, normalized_y)
capture_pixel = result.from_desktop(*physical_point)
```

`to_desktop` maps an integer output pixel to absolute physical desktop
coordinates; `from_desktop` performs the inverse mapping and rejects points
outside the captured source. `normalized_to_desktop` accepts finite values in
`0..1`. The integer mappings preserve negative origins and are exact for pixel
bin boundaries; they are not logical/DIP coordinates. Use `Display.to_logical`
for DPI conversion. A display layout that changes between probing and capture
raises `CaptureError` instead of using stale geometry. Virtual-desktop bounds
can contain gaps between displays; call `topology.display_for_point` when an
action must land on an actual monitor.

## Wiring and tests

- `observe._default_capture` uses the gated platform driver and reads the
  capture form for each call (`capture_live(..., capture_form="env")`:
  PowerShell on Windows, platform tool elsewhere), so an `Observer` pass
  reports a capture error in `Observation.error` when `SAVVY_LIVE` is unset,
  never a raise.
- `savvy live-gate --live` runs `perceive_screen` right after `preflight` on
  all three platforms; a frame that is the wrong size or a single flat value
  fails the check. It verifies the existing reduced gray path and is not
  claimed as a native live screenshot test.

Tests: `tests/test_screen_live.py`, `tests/test_screen_model_form.py` and
`tests/test_screen_win.py` (hermetic: injected runner, tool lookup and
platform; no display needed). Named-display, virtual-desktop, negative-origin
and stale-topology cases do not claim live Windows validation on another OS.
No real screenshot runs on this host, and the separate platform acceptance
gates remain the live OS evidence.

## Task screenshot capture (`savvy task screenshots --capture`)

`savvy task screenshots --capture` remains dry-run by default and fails closed
with `screenshot_unsupported`. Pass `--live` (or set `SAVVY_MODE=live` /
`SAVVY_LIVE=1`) to capture a real native PNG into `<state-dir>/artifacts/`,
record its SHA-256 and size in the task's hash-chained receipt log, and return
`artifact_path`, `artifact_sha256`, `artifact_size`, and `receipt_hash`.
Embedding hosts (such as Dirgha Desktop's `app_server/savvy.py`) can read real
PNG bytes from `artifact_path` or pass `--include-base64` to receive inline
`data_base64` in the JSON reply while keeping the receipt log hash-only.
