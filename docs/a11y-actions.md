# Accessibility invoke and set-value actions

`savvy.a11y` adapters are observe-only. `savvy.a11y_actions` adds the
actuation seam beside them: **invoke** (press a button, activate a link) and
**set-value** (write a field's value) through an injected driver, routed
through the safety gate first and verified by re-observing the tree.

```python
from savvy.a11y import AtspiAdapter, JsonTextTransport
from savvy.a11y_actions import A11yActionSession, A11yActuationDriver

class Driver(A11yActuationDriver):
    def invoke(self, ref): ...              # call the platform a11y action
    def set_value(self, ref, value): ...    # call the platform value setter

session = A11yActionSession(adapter, driver=Driver())
result = session.invoke("Save")
if result.status == "verified":
    print("button fired, tree changed")
result = session.set_value("Name", "ada", approval_id=token_or_empty)
```

## Behaviour

| Step | Rule |
|---|---|
| Resolve | target is a 1-based ref or an exact name (with optional `role`); hidden/disabled nodes are skipped by name |
| Gate | `invoke` is classified as a click, `set_value` as typing with the value text; `BLOCK` refuses, `CONFIRM` returns `needs_approval` until `approval_id` is given |
| Dispatch | no driver injected returns `planned` (dry-run); a raising driver returns `refused` (`driver_error`) |
| Readback | tree is re-read after dispatch. `set_value` verifies when the node's value equals the requested text; `invoke` verifies when the tree digest changed, or a caller `verify(tree, node)` predicate says so |

`set_value` refuses `value_unchanged` before dispatching. A non-string value
raises `A11yActionError`. An unavailable backend returns `unavailable`.

Statuses: `verified`, `executed` (dispatched but readback did not confirm),
`planned`, `needs_approval`, `refused`, `unavailable`.
Reason codes: `ok`, `readback_mismatch`, `readback_no_change`, `dry_run`,
`gate_blocked`, `approval_required`, `node_missing`, `node_disabled`,
`value_unchanged`, `driver_error`, `backend_unavailable`.

## Receipts

Every result appends one `a11y.action` receipt to the hash-chained log:
`action_kind`, `ref`, `status`, `reason_code`, `verified` and (for
`set_value`) `value_sha256` — never the value itself or any raw text.
