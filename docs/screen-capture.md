# Screen capture (live, cross-platform)

`savvy.drivers.screen` captures the full screen as a `width x height`
single-channel gray frame on Linux, macOS and Windows. It is the capture
source behind `Observer`'s default capture and the `perceive_screen` check in
`savvy live-gate`.

Every real capture is **gated**: `capture_live(..., gate=True)` requires
`SAVVY_LIVE=1`, and the CLI is dry-run until `--live` is passed.

```bash
savvy capture                        # dry run: list capture tools and whether they are installed
savvy capture --live --json          # capture one 960x540 gray frame, print the summary
```

## Capture candidates

| Platform | Order | Tool | How the frame is read |
|---|---|---|---|
| Linux | 1 | ImageMagick `import` | `import -window root -depth 8 -resize WxH! gray:-` -> raw gray on stdout, exact size |
| Linux | 2 | `grim` (Wayland) | PNG on stdout -> stdlib PNG decoder -> nearest-neighbour gray sample |
| Linux | 3 | `scrot` | PNG to a temp file -> same decoder |
| Linux | 4 | `gnome-screenshot` | PNG to a temp file -> same decoder |
| macOS | 1 | `screencapture` | `screencapture -x -t bmp <tmp>` -> stdlib BMP decoder -> gray sample |
| Windows | 1 | PowerShell 5.1 (`screen_win.py`) | `System.Drawing` BGRA capture -> gray |

A tool that is not installed is skipped; a tool that runs and fails is named in
the error and the next candidate is tried. If every installed tool fails (or
none is installed) `CaptureError` is raised naming the last failures or the
tools to install. Nothing is retried silently and no command is ever passed to
a shell (`shell=False`, argv lists, bounded timeout).

Decoders are pure Python and stdlib only: 8-bit non-interlaced PNG (gray, RGB,
RGBA; filters 0-4) and uncompressed 24/32-bit BMP (bottom-up or top-down).

## Wiring

- `observe._default_capture` uses the platform driver: PowerShell on Windows,
  `capture_live` elsewhere (so an `Observer` pass reports a capture error in
  `Observation.error` when `SAVVY_LIVE` is unset, never a raise).
- `savvy live-gate --live` runs `perceive_screen` right after `preflight` on
  all three platforms; a frame that is the wrong size or a single flat value
  fails the check.

Tests: `tests/test_screen_live.py` (hermetic: injected runner, tool lookup and
platform; no display needed).
