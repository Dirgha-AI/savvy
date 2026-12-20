# Identity gate and mandatory write read-back

Two fail-closed checks stand between a live write and an `executed` receipt:

1. **Before-click identity gate** (`src/savvy/identity_gate.py`) proves that a
   planned target still refers to the same window and element against fresh
   evidence, before anything is dispatched.
2. **Mandatory write read-back** (`src/savvy/readback.py`) observes the state
   after dispatch and verifies it; a write is never reported `executed` unless
   its read-back succeeded.

Both modules are stdlib-only. The probes are injected Protocols, so tests and
embedding products use fakes or per-driver adapters without touching a screen.

## Identity gate

A plan is recorded from one observation as a `TargetContext`:

```python
@dataclass(frozen=True)
class WindowIdentity:
    app_id: str
    pid: int
    window_id: str
    title_sha256: str = ""
    origin: str = ""

@dataclass(frozen=True)
class ElementKey:
    role: str
    name: str
    stable_id: str = ""
    bounds: tuple[int, int, int, int] | None = None
    source: str = ""

@dataclass(frozen=True)
class TargetContext:
    window: WindowIdentity
    element: ElementKey
    frame_sha256: str
    observation_seq: int
    captured_at_ms: int
```

`IdentityGate.capture_planned(observation, element)` builds that record from an
`Observation` (no probes). `IdentityGate.verify(planned, fresh=None)` then takes
fresh evidence either passed directly or from the injected `ContextProvider`:

```python
class ContextProvider(Protocol):
    def snapshot(self, *, timeout_ms: int = 500) -> FreshEvidence: ...
```

`ObservationContextProvider(observer, window_probe)` adapts an `Observer` and a
per-driver window probe (a callable returning `WindowIdentity` or `None`, or an
object with `snapshot()`). `Observer` records `window`, a monotonic `seq`, the
frame SHA-256 and `captured_at_ms` on every `Observation`; driver rows may carry
`stable_id` and `value`, which `locate.fuse` copies onto `Element`.

### Matching and reason codes

The gate fails closed with a fixed `reason_code`; `ok` is the only accept.

| reason_code | Meaning |
|---|---|
| `identity_unavailable` | No provider, provider returned `None`, provider raised, or fresh evidence carried an `error`. |
| `stale_evidence` | Evidence older than `max_age_ms` (default 750), observation sequence regressed, negative timestamp, or clock moved backwards. |
| `wrong_window` | `pid`, `app_id`, `window_id` or `origin` mismatch, or planned/fresh window identity missing/incomplete. |
| `target_missing` | No fresh element matches the planned key. |
| `target_disabled` | A matching fresh element is disabled. |
| `target_changed` | Stable id, role/name or the element occupying the planned bounds changed. |
| `target_moved` | Bounds IoU below `min_iou` (default 0.85) or centre moved more than `max_move_px` (default 8). |
| `ambiguous_target` | More than one fresh element matches within tolerance. |
| `ok` | Same window, identity and geometry; fresh enough. |

Matching uses `stable_id` first when both sides carry one; otherwise it falls
back to normalized role + name plus IoU/centre geometry. A fresh row with a
different non-empty `stable_id` is `target_changed`, never a silent fallback.

## Mandatory write read-back

`WriteReadBack` polls a `ReadBackProbe` after dispatch, bounded by attempts and
timeout using an injected clock and sleeper:

```python
@dataclass(frozen=True)
class ReadBackSpec:
    kind: str = "state_changed"  # value_equals | state_changed | target_present
    expected_value: str | None = None
    timeout_ms: int = 1500
    max_attempts: int = 8
    poll_interval_ms: int = 100

class ReadBackProbe(Protocol):
    def capture(self, action: Action, element: Element | None) -> ReadBackSnapshot: ...
```

Defaults:

- `type` actions use `value_equals` with `action.text` as the expected value.
- every other write uses `state_changed` (frame hash, window key, target value,
  presence or enabled state changed since the before snapshot).
- an explicit `ReadBackSpec` argument (or constructor `default_spec`) overrides
  the default.

Reason codes: `readback_unavailable` (missing probe, before snapshot missing or
errored), `readback_timeout`, `readback_mismatch`, `readback_error` (probe
raised, returned `None`, snapshot error, invalid spec), and `ok`.

`ReadBackResult` carries `before_sha256`, `after_sha256` and
`evidence_sha256 = sha256(JCS({window_key, target_present, target_enabled,
target_value_sha256, frame_sha256, attempts}))`. Raw typed text is never stored
in a result or receipt: only the SHA-256 of the observed target value is
included.

## Actuator integration

`Actuator` accepts `identity_gate`, `context_provider`, `readback`, `clock`
and `sleeper`; `act(...)` accepts `planned_context` and `readback_spec`. The
live order is:

```
gate/mode -> identity verify (planned_context required) -> geometry verify
  -> read-back preflight + before capture -> dispatch -> read-back verify
```

- Dry-run and guide modes make **no** identity or read-back probe calls.
- Live pointer/write steps without a planned context or identity gate fail as
  `identity_failed` before dispatch.
- Live writes without a read-back probe or before snapshot are blocked with
  `readback_unavailable` before dispatch.
- After dispatch, a failed read-back returns `readback_failed`; `executed` is
  returned only when `readback.ok` is true.
- Receipts add `identity_ok`, `identity_reason`, `readback_ok`,
  `readback_reason`, `readback_attempts` and `readback_evidence_sha256`.

`Savvy` (`src/savvy/api.py`) exposes the same plugs in its constructor and
`component_names()`; `act` forwards `planned_context` and `readback_spec`.

## Wiring example

```python
from savvy.actuator import Actuator
from savvy.gate import ActuationMode
from savvy.identity_gate import IdentityGate, ObservationContextProvider
from savvy.observe import Observer
from savvy.readback import WriteReadBack

observer = Observer(window_probe=my_window_probe)
gate = IdentityGate(ObservationContextProvider(observer, my_window_probe))
readback = WriteReadBack(my_probe, clock=my_clock, sleeper=my_sleeper)
actuator = Actuator(receipts, mode=ActuationMode.DRIVE,
                    executor=my_executor, identity_gate=gate, readback=readback)
planned = gate.capture_planned(observation, target_element)
outcome = actuator.act(action, target_element, point, planned_context=planned)
```
