# Live operator view and takeover

A bounded frame stream for a human operator plus a single-holder takeover
lease that pauses the agent and routes manual input through the gate.

## Frame stream

```python
from savvy.operator_view import OperatorView

view = OperatorView(capture=screen_capture)   # capture(width, height) -> bytes
frame = view.grab(960, 540)                   # hash + bounded ring, pixels stay in memory
view.sse(after=frame.seq - 1)                 # text/event-stream chunks
view.events(after=-1, limit=50, include_bytes=False)
```

- `grab` fails closed (`frame_capture_failed`) when there is no capture
  callable, the callable raises, returns non-bytes/empty data, or the frame is
  over 4 MiB. The ring keeps the newest `max_frames` (default 32) within
  `max_bytes` (default 8 MiB); evicted frames cannot be replayed.
- `events(after, limit)` pages frames after a cursor; a cursor older than the
  ring's oldest frame raises `cursor_expired` so the client resyncs instead of
  skipping silently. `image_b64` is only included when `include_bytes=True`.
- `sse` renders `id:`/`event: operator.frame`/`data:` chunks matching the task
  API SSE format (`Last-Event-ID` maps to `after`).
- Each frame appends an `operator.frame` receipt with seq, digest, dimensions
  and byte count -- never the pixels.

## Takeover lease

```python
lease = view.acquire("alice", ttl_s=60)       # single active holder
view.inject(lease.lease_id, {"kind": "click", "target": "element"})
view.heartbeat(lease.lease_id, extend_s=60)
view.release(lease.lease_id)                  # or view.force_release("task stopped")
```

- One active lease at a time; a second `acquire` raises `takeover_conflict`.
  The TTL is checked lazily on every call; expiry releases the lease, fires
  `on_release(lease, "expired")` and receipts `operator.takeover.expired`.
- `on_acquire(lease)` / `on_release(lease, reason)` hooks are where an
  embedding pauses and resumes its agent. An `on_acquire` failure rolls back
  the lease.
- `inject(lease_id, action, approval_id=None)` requires the active lease id
  (`takeover_required` otherwise). The action is classified by
  `savvy.gate.classify`: a block raises `takeover_denied`, a confirmation
  without `approval_id` returns `needs_approval`, no dispatcher returns a
  `planned` dry run, and a supplied dispatcher executes with `refused` on
  error. Each attempt increments the lease action count only when executed.
- Receipts carry operator and lease digests, action kind, action-text digest
  and length, target digest, decision and status -- never the text or the
  lease id.

`view.status()` reports `active`, the hashed operator/lease, expiry, remaining
milliseconds, action count and `latest_seq`; the lease id itself is only
returned from `acquire` to the operator.
