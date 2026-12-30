# Window targeting

Window listing, resolution and gated window actions on top of
`savvy.display_topology`.

`WindowManager` composes a display topology with a window lister and an
optional dispatcher:

- `list_windows(include_hidden=False)` validates provider rows (unique ids,
  string titles, positive bounds, max 512 windows), assigns each window to a
  display by its centre, and sorts the focused window first.
- `resolve(target)` accepts a window id, an exact title, or a unique title
  substring; ambiguous or missing targets raise `WindowAmbiguous` /
  `WindowNotFound`.
- `focus`, `move`, `resize`, `minimize` classify the action through
  `savvy.gate.classify` as a focused-window write. A block raises
  `WindowActionDenied`; a confirmation without `approval_id` returns
  `needs_approval`; with no dispatcher the result is a `planned` dry run. Only
  when a dispatcher is supplied does the action execute, and a dispatcher error
  or non-`ok` outcome is recorded as `refused`.

Geometry is clamped into the target display by default. `move(..., display_id=)`
interprets `x`/`y` relative to that display's origin and clamps the window fully
inside it; without `display_id`, coordinates are absolute virtual-desktop pixels.
`resize(..., display_id=)` clamps width and height to the target display (the
window's current display when omitted).

Every action attempt appends a `window.action` receipt carrying the action,
window-id digest, title digest, display id, integer before/after rectangles and
status -- never the raw title. Pass a `ReceiptLog` to keep the hash chain
verifiable with `savvy.receipts.verify`.

```python
from savvy.window_manager import WindowManager

manager = WindowManager(topology, list_windows)         # dry-run
manager.move("Inbox - Mail", 100, 100, display_id="left").status  # "planned"

live = WindowManager(topology, list_windows, dispatcher=dispatch, receipts=log)
live.focus("w1").status                                  # "executed" | "refused"
```

A dispatcher receives a `WindowRequest(action, window_id, bounds, display_id)`
and returns `{"ok": True}` (or a bool); it never receives the raw window title.

## Live OS window probe (`SAVVY_LIVE=1`)

`WindowManager(topology)` without a lister uses the real OS window probe only
when `SAVVY_LIVE=1` is set; otherwise construction fails closed with a clear
`WindowError`:

```bash
SAVVY_LIVE=1 python3 -c 'from savvy.display_topology import detect_topology; from savvy.window_manager import WindowManager; print([w.to_dict() for w in WindowManager(detect_topology()).list_windows()])'
```

- Linux: parses `wmctrl -lpGx` rows (hidden/minimized geometry is skipped).
- Windows: one PowerShell script reads process main-window rectangles through `user32` (`GetWindowRect`, `IsWindowVisible`, `GetForegroundWindow`).
- macOS: `osascript` walks visible System Events processes/windows (position and size; needs Accessibility permission).
- A missing tool or failed probe raises `WindowProviderError`; injected lister, dispatcher and `live_runner` remain available for tests.
