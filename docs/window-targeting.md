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
