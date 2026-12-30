# Savvy overlay and HUD

`src/savvy/overlay.py` is a stdlib-only local HUD for session status, the
current step, an action-highlight rectangle and a human approval prompt. It
serves a self-contained HTML/canvas page over loopback and records every
approval decision in the hash-chained receipt log.

The older `shell/overlay.html` remains the render-only cue canvas. The Python
module is the stateful HUD slice; a native always-on-top window and OS-level
capture exclusion are still pending (see [quickstart](quickstart.md)).

## State and approval flow

```python
from savvy.overlay import OverlayHud
from savvy.receipts import ReceiptLog, verify

receipts = ReceiptLog("receipts.jsonl")
hud = OverlayHud(
    receipts=receipts,
    window_bounds=(16, 16, 360, 140),  # HUD panel bounds to exclude from capture
)

hud.set_status("listening")
hud.set_step(1, "open the save dialog")
hud.set_highlight((120, 80, 96, 32), "Save button")

pending = hud.request_approval(
    1, "Save changes?", approval_id="ap-1", risk="write"
)

# Called by the HUD buttons or by an embedding product:
decision = hud.approve("ap-1")       # or hud.deny("ap-1")
assert decision.granted is True

ok, message = verify("receipts.jsonl")
assert ok, message
```

`OverlayHud` keeps a small pending-approval store. The default is the
thread-safe `InMemoryApprovalStore`; pass any object satisfying
`ApprovalStore` (`put`, `get`, `pending`, `resolve`, `decisions`) as
`store=...`. Only `source="human"` can grant. Injected, default or timeout
input resolves to a deny and is still recorded. An approval id is single-use;
unknown or already-resolved ids return `None` and append no receipt.

Each resolved approval appends one `overlay.approval` receipt with:

- `approval_id`, `step`, `decision` (`approve` or `deny`), `granted`
- `source`, `timestamp` (injectable clock; epoch seconds by default), `reason`
- `action_hash` when supplied

The receipt contains no media, raw action text or secrets, and the chain
verifies offline with `savvy.receipts.verify` / `validate_chain`.

## Policy verdict and timed confirm

`hud.set_verdict(verdict, action)` renders the policy verdict for the exact
action on the HUD (`#policy-verdict`): `ALLOW`, `REQUIRE_APPROVAL` or `DENY`.
`request_approval(..., verdict=, timeout_s=)` opens a bounded approval window
(maximum 600 s); the HUD shows the expiry and polls the live verdict.

```python
hud.set_step(2, "delete the draft")
hud.set_verdict("REQUIRE_APPROVAL", "type text=delete the draft")
pending = hud.request_approval(
    2, "type text=delete the draft", action_hash=digest, risk="destructive",
    verdict="REQUIRE_APPROVAL", timeout_s=30,
)
decision = hud.wait_for_decision(pending.approval_id, timeout_s=30)
assert decision.granted is False or decision.source == "human"
```

An answer after `expires_at` — or no answer before the window closes — resolves
as a timeout deny (`source="timeout"`, `granted=false`, reason `approval window
expired`) and appends the same `overlay.approval` receipt a human answer would.
It is never a grant. `hud.expire_pending()` sweeps every elapsed prompt, and
`ApprovalDecision.receipt_hash` links the decision to its receipt.

`NativeLoop(overlay=hud, confirm_timeout_s=120)` wires this in: the gate
verdict renders on the HUD, a `CONFIRM` action opens a timed prompt and only
dispatches when a human approves inside the window, and a deny or timeout stops
the run with `needs_approval`. A grant covers that step only.

## Loopback HTTP HUD

```python
server = hud.serve(host="127.0.0.1", port=0)  # port 0 picks an ephemeral port
print(server.url)  # http://127.0.0.1:<port>/
# ...
server.stop()
```

`OverlayServer` validates the bind host before opening a socket: only
`127.0.0.0/8`, `::1` and `localhost` (normalised to `127.0.0.1`) are accepted.
`0.0.0.0`, LAN addresses and hostnames raise `ValueError`. It is also a context
manager (`with hud.serve() as server:`).

Endpoints:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Self-contained HTML/canvas HUD for the current state |
| `GET` | `/state` | JSON state snapshot (`session_status`, `step`, `step_label`, `highlight`, `verdict`, `approval`, `last_decision`, `reduced_motion`, `overlay_window`) |
| `POST` | `/decision` | JSON `{approval_id, decision, source?}`; resolves the approval (a late answer is a timeout deny), appends the receipt and returns the updated state |

`POST /decision` rejects malformed JSON, missing fields, unknown decisions and
oversized bodies with HTTP 400; unknown or already-resolved ids return 404.
`render_overlay_html(state)` is the pure renderer used by tests and by `GET /`.

## Keyboard and accessibility

The approval prompt is a real DOM dialog rather than canvas pixels:

- `role="dialog"`, `aria-modal="true"`, `aria-labelledby`,
  `aria-describedby`, and `tabindex="-1"` on the prompt container.
- Status and step live in a `role="status" aria-live="polite"` region; the
  visual highlight canvas is `aria-hidden="true"` and a visually hidden text
  description mirrors the target bounds.
- Approve and Deny are native `<button type="button">` elements with
  `tabindex="0"`, `accesskey="a"` / `"d"`, `aria-label` and
  `aria-keyshortcuts`.
- Shortcuts: `A` approves, `D` or `Escape` denies. `Tab` / `Shift+Tab` cycles
  between the two buttons while a prompt is open. New prompts focus **Deny**
  by default (safe default); focus is released when the prompt resolves.
- `prefers-reduced-motion: reduce` disables CSS animation/transition and the
  canvas highlight pulse; `hud.set_reduced_motion(True)` forces the static
  path as well.

## Screenshot exclusion

An `OverlayWindow` marks the HUD bounds as excluded from agent capture:

```python
from savvy.observe import Observer

observer = Observer(
    capture=capture_fn,
    uia=uia_fn,
    width=1280,
    height=720,
    exclude_windows=hud.excluded_windows(),  # or [hud.window]
)
observation = observer.observe()
meta = observation.screenshot_metadata()
assert "savvy-overlay" in meta["excluded_windows"]
```

When `exclude_windows` is passed, `Observer`:

1. masks every excluded rectangle out of the captured frame (previous-frame
   fill where available, zero on the first pass) so overlay pixels never enter
   `Observation.frame`;
2. skips excluded blocks in the changed-region diff; and
3. drops fused elements whose bounds lie fully inside an excluded rectangle, so
   HUD buttons/labels never enter the element table.

The observation records `excluded` rectangles and `excluded_windows` ids, and
`screenshot_metadata()` returns them alongside counts. Hidden windows or
windows with `excluded_from_capture=False` are ignored. The HUD panel bounds
are configurable via `window_bounds=(x, y, w, h)` or `window=OverlayWindow(...)`.
A full-screen transparent overlay should pass its actual interactive panel
bounds; OS-level window capture exclusion is still a host responsibility.

## Tests

```bash
python3 -m pytest tests/test_overlay.py tests/test_observe.py tests/test_approval.py tests/test_native_loop.py -q
```

The suite covers overlay masking/exclusion metadata, DOM roles/tabindex/ARIA
labels and keyboard/focus/reduced-motion hooks, approve/deny state transitions
with receipt verification, injected-input denial, loopback-only binding and the
loopback HTTP flow.
