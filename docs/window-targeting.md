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
  `WindowActionDenied`. A confirmation returns `needs_approval` until a host
  `ApprovalAuthority` verifies and consumes a token bound to the exact window,
  action and requested geometry. Opaque `approval_id` strings are refused.
  With no dispatcher the allowed action returns a `planned` dry run. Exceptions,
  missing or false `ok`, invalid results, and unknown destinations for native
  move/resize are recorded as `refused`; a dispatcher returning `None` is never
  an execution acknowledgement.

Geometry is clamped into the target display by default when one is explicit,
or when the destination intersects a known display. `move(..., display_id=)`
interprets `x`/`y` relative to that display's origin and clamps the window fully
inside it; its plan names the destination display. Without `display_id`,
coordinates are absolute virtual-desktop pixels. A far-off absolute destination
is preserved for operator review, but a live move or resize refuses until the destination
lies on a known display; it is never redirected to the primary display.
`resize(..., display_id=)` clamps width and height to the target display.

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
and must return `True` or `{"ok": True}`; it never receives the raw window title.
Such an acknowledgement is host trust, not physical proof of mutation. Prefer
the verified native dispatcher below: it additionally returns an explicit
`readback` marker, which `WindowManager` requires before reporting `executed`.

## Explicit live dispatch and CLI

The live CLI uses complete native snapshots, including active/minimized state,
then re-resolves the canonical window id immediately before mutation. It checks
that the same id, title and application still exist afterwards and verifies the
requested state. An `executed` plan means this readback succeeded, not merely
that an OS command exited without an error. There is no implicit live dispatcher.

```bash
# Observation is opt-in; this does not authorize window mutation.
SAVVY_LIVE=1 savvy window list

# Still a dry-run mutation; the gate decision and optional hash-only receipt apply.
SAVVY_LIVE=1 savvy window focus 'Inbox - Mail'

# A separate explicit process opt-in enables physical dispatch.
SAVVY_LIVE=1 SAVVY_WINDOW_DISPATCH=1 savvy window focus 'Inbox - Mail'
SAVVY_LIVE=1 SAVVY_WINDOW_DISPATCH=1 savvy window move w1 --display right --x 100 --y 100
SAVVY_LIVE=1 SAVVY_WINDOW_DISPATCH=1 savvy window resize w1 --display right --width 1200 --height 800
SAVVY_LIVE=1 SAVVY_WINDOW_DISPATCH=1 savvy window minimize w1
```

Add `--receipts FILE` for chained, hash-only `window.action` receipts.
`WindowPlan.display_id` is the destination for move/resize and unchanged for
focus/minimize. `--approval-id` is refusal-only: an opaque string is not proof
of authorization. Hosts must verify and consume an action-bound `Approval`
through `ApprovalAuthority` before confirmation-required mutations dispatch.
No environment switch or CLI ticket is approval authority. The standalone help
path is `python -m savvy.window_cli --help`; the installed CLI is `savvy window`.

- **Linux / X11:** `wmctrl` plus `xprop` for active-window and state readback.
  Requires an EWMH-compatible X11 window manager. Native Wayland, a compositor
  that ignores these protocols, or a monitor id inconsistent with the canonical
  display topology refuses rather than reporting execution.
- **Windows:** a fixed PowerShell `-EncodedCommand` payload with validated
  integer literals (no positional script binding) and `user32` calls using
  `GetForegroundWindow`, `IsIconic`, `SetForegroundWindow`, `ShowWindow`,
  `SetWindowPos` and monitor APIs. Handles are validated as positive
  pointer-sized decimal integers, never parsed as source code. The helper
  process requests system DPI awareness so observed coordinates are physical.
- **macOS:** a fixed JXA/System Events `osascript` reads ids, bounds, AX focus
  and AX minimized state, then performs `AXRaise`/attribute writes. Native
  mutations require an explicit 1× topology because AX logical coordinates
  cannot safely be inferred as physical pixels on a mixed-DPI desktop. Scaled
  topologies refuse until native screen-coordinate calibration is available.
  Requires Accessibility permission. Hermetic tests do not prove a live OS success.

Native commands use argv-only invocation with `shell=False`, `DEVNULL` stdin,
an eight-second timeout and a 1 MB output limit. Native failures do not echo
command stderr or raw titles into dispatcher outcomes. A missing tool,
malformed observation, unknown display, changed identity or failed readback
does not produce an `executed` plan.

**Live verification boundary:** `tests/test_native_window.py` scripts all three
native command surfaces and readbacks and exercises the Python and CLI paths with
injected runners. It does not move a real desktop window.

## Live OS window read probe (`SAVVY_LIVE=1`)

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
