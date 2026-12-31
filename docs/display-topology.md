# Display topology

Multi-monitor geometry and DPI mapping for targeted capture and input.

A display is an axis-aligned rectangle in physical pixels at its position on
the virtual desktop, plus a DPI scale factor (`logical = physical / scale`).
`DisplayTopology` validates the whole set: one or more displays, unique ids,
positive sizes, finite scales in `(0, 8]`, no overlapping rectangles (mirrored
output is refused rather than silently resolved) and exactly one primary.

```python
from savvy.display_topology import DisplayTopology, detect_topology
from savvy.perception import Rect

topology = detect_topology()          # SAVVY_DISPLAYS JSON, or pass probe=
topology.primary.display_id
topology.virtual_bounds               # bounding box across all displays
topology.display_for_point(2500, 40)  # display containing a physical point
topology.display_for_rect(Rect(1800, 100, 400, 200))  # largest overlap; tie -> primary
topology.clamp_to(Rect(9000, 10, 500, 400), "right")
topology.translate(Rect(960, 540, 400, 300), "left", "right")  # relative + DPI scaled
```

`Display` carries `bounds`, `logical_width`/`logical_height`, `contains`,
`intersects`, `clip`, `to_logical`, `to_physical` and `relative`. Invalid or
missing input raises `TopologyError` (`invalid_topology`); `detect_topology`
fails closed when neither `SAVVY_DISPLAYS` nor a probe is supplied.

`SAVVY_DISPLAYS` is a JSON list (or `{"displays": [...]}`) of objects with
`id`, `x`, `y`, `width`, `height`, optional `scale`, `primary`, `name`
(aliases: `display_id`, `left`/`top`, `w`/`h`, `dpi_scale`).

`to_dict()` round-trips through `DisplayTopology.from_dicts()` and reports
`primary`, `virtual_bounds` and each display's physical and logical size.

## Live OS display probe (`SAVVY_LIVE=1`)

`detect_topology()` falls back to a real OS display probe only when
`SAVVY_LIVE=1` is set:

```bash
SAVVY_LIVE=1 python3 -c 'from savvy.display_topology import detect_topology; print(detect_topology().to_dict())'
```

- Linux: parses `xrandr --query` connected outputs (id, geometry, `primary`).
- Windows: one PowerShell 5.1 script reads `System.Windows.Forms.Screen.AllScreens`.
- macOS: CoreGraphics (`CGGetActiveDisplayList`, `CGDisplayBounds`, pixel size, main flag) with a scale derived from pixels/points.
- Commands are argv lists with `shell=False`; a missing tool, non-zero exit, malformed output or zero displays raises `TopologyError` (`invalid_topology`). `SAVVY_DISPLAYS` still takes precedence, and `savvy.live_probe.probe_displays(runner=...)` accepts an injected runner for tests.

## Virtual-desktop capture mapping

`screen.capture_with(..., platform="windows")` accepts `display_id="primary"` (the default),
`"virtual"` or a `Screen.DeviceName`. Passing this topology as `topology=...`
checks the selected id and physical bounds and fails closed if they changed
between the topology probe and capture. `CaptureResult.source` uses the same
`Rect` coordinate space as `virtual_bounds`; `to_desktop`, `from_desktop` and
`normalized_to_desktop` map resized capture pixels without losing negative
virtual-desktop origins. See [`screen-capture.md`](screen-capture.md#display-mapping)
and the `savvy capture --live --display ...` CLI for the end-to-end path.
