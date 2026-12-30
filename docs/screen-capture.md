# Screen capture (live, cross-platform)

`savvy.drivers.screen` captures a display as a `width x height`
single-channel gray frame on Linux, macOS and Windows. Windows can capture the
primary display (the default), one named display or the complete virtual
desktop. Linux and macOS retain their existing whole-screen behavior
and reject explicit display selection rather than silently ignoring it.
They do not report a display identity without probing one. The capture
source is behind `Observer`'s default capture and the `perceive_screen`
check in `savvy live-gate`.

Every real capture is **gated**: `capture_live(..., gate=True)` requires
`SAVVY_LIVE=1`, and the CLI is dry-run until `--live` is passed.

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
display id fails closed.

## Capture candidates

| Platform | Order | Tool | How the frame is read |
|---|---|---|---|
| Linux | 1 | ImageMagick `import` | `import -window root -depth 8 -resize WxH! gray:-` -> raw gray on stdout, exact size |
| Linux | 2 | `grim` (Wayland) | PNG on stdout -> stdlib PNG decoder -> nearest-neighbour gray sample |
| Linux | 3 | `scrot` | PNG to a temp file -> same decoder |
| Linux | 4 | `gnome-screenshot` | PNG to a temp file -> same decoder |
| macOS | 1 | `screencapture` | `screencapture -x -t bmp <tmp>` -> stdlib BMP decoder -> gray sample |
| Windows | 1 | PowerShell 5.1 (`screen_win.py`) | `System.Drawing` BGRA capture of primary, selected display or virtual desktop -> gray + source geometry |

A tool that is not installed is skipped; a tool that runs and fails is named in
the error and the next candidate is tried. If every installed tool fails (or
none is installed) `CaptureError` is raised naming the last failures or the
tools to install. Nothing is retried silently and no command is ever passed to
a shell (`shell=False`, argv lists, bounded timeout).

Decoders are pure Python and stdlib only: 8-bit non-interlaced PNG (gray, RGB,
RGBA; filters 0-4) and uncompressed 24/32-bit BMP (bottom-up or top-down).

## Display mapping

On Windows, `capture_with` returns the actual `display_id` and physical
`source` rectangle on `CaptureResult`; JSON summaries expose these as
`display_id` and `source_bounds` (`x`, `y`, `width`, `height`). The bounds
are not inferred from the requested output size: PowerShell returns them from
the actual display selection in a small validated JSON header. This makes a
960x540 frame unambiguous when it represents several differently positioned
displays.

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

## Wiring

- `observe._default_capture` uses the platform driver: PowerShell on Windows,
  `capture_live` elsewhere (so an `Observer` pass reports a capture error in
  `Observation.error` when `SAVVY_LIVE` is unset, never a raise).
- `savvy live-gate --live` runs `perceive_screen` right after `preflight` on
  all three platforms; a frame that is the wrong size or a single flat value
  fails the check.

Tests: `tests/test_screen_live.py` and `tests/test_screen_win.py` (hermetic:
injected runner, tool lookup and platform; no display needed). Named-display,
virtual-desktop, negative-origin and stale-topology cases do not claim live
Windows validation on another OS.
