# Perception and action wire schema

`src/savvy/protocol.py` defines the two JSON documents that cross the model
boundary and binds every proposed action to the policy gate. Perception is
accessibility-first with a screenshot fallback; an action either names an
element from a specific observation or carries a normalized point. Malformed
or stale payloads fail closed to `BLOCK`.

## 1. Perception — `savvy.perception.v1`

`perception_payload(observation, secrets=...)` builds:

```json
{
  "schema_version": "savvy.perception.v1",
  "observation_id": "obs_5c1f0a9e3b7d2a41",
  "seq": 12,
  "frame": {"width": 1280, "height": 800, "sha256": "<frame hash>",
            "changed_count": 3, "channels": ["screenshot", "uia"]},
  "elements": [{"ref": 1, "role": "button", "name": "Save",
                "bounds": [100, 100, 80, 24], "source": "uia",
                "enabled": true, "interactable": true}],
  "flags": {"prompt_injection": false, "bot_block": false, "flagged": false},
  "error": ""
}
```

- The frame is metadata only (dimensions, SHA-256, changed blocks); raw pixels
  never enter the payload, and strings are scrubbed against known secrets.
- `observation_id` is deterministic from schema version, sequence, dimensions
  and frame hash; it is the staleness token every grounded action echoes.
- Elements keep the integer `ref` the planner was shown, with `bounds`,
  `source` and `interactable` (`enabled` with bounds); `channels` lists which
  perception channels contributed. `perception_text(payload)` renders the same
  document as a compact accessibility-first table.

## 2. Action — `savvy.action.v1`

```json
{"schema_version": "savvy.action.v1", "action_id": "a7",
 "observation_id": "obs_5c1f0a9e3b7d2a41", "kind": "click",
 "target": {"type": "element", "ref": 1}}
```

- `{"type": "element", "ref": <int>}` — an element in the named observation;
  unknown refs, disabled elements and elements without bounds are rejected.
- `{"type": "point", "x": <0..1>, "y": <0..1>}` — normalized coordinates
  only; values outside `[0, 1]` are rejected rather than guessed.
- `drag` takes a point `target` as the start and a point `to` as the end.
- `wait`, `done`, `call_user` take no target and need no observation.

| kind | gate kind | fields |
|---|---|---|
| `click`, `double_click`, `right_click`, `move` | same names (`double_click` to `double`) | target required |
| `drag` | `drag` | point target + point `to` |
| `scroll` | `scroll` | optional element or point target, `direction` (`up`/`down`/`left`/`right`), `amount` 1..50 |
| `type` | `type` | non-empty `text` (10,000 chars max) |
| `key`, `hold`, `release` | same | `keys` list with exactly one key |
| `hotkey` | `press` | `keys` list with one or more keys |
| `wait`, `done`, `call_user` | same | no target, no fields |

The parser is strict: unknown fields, unknown kinds, wrong schema version,
missing or mismatched `observation_id`, misplaced parameters and invalid
coordinate types raise `ActionError` with a stable code.

## 3. Gate binding

`bind_action(payload, observation, mode=ActuationMode.DRY_RUN, guard=None)`
returns a `BoundAction` after three steps:

1. Parse and validate against the observation (`stale_observation`,
   `unknown_ref`, `bad_target`, ... fail closed).
2. Map to the gate's `Action`: element targets resolve to the element centre
   in pixels and the gate sees the element label, so a click on a control
   named "Delete" or "Send" requires confirmation; `type` text and key chords
   reach the same shell, path, secret and domain rules as every other action.
3. Apply the actuation-mode allowlist: `dry-run` plans everything,
   `background` allows element-targeted acts only, `guide` allows only
   non-mutating verbs.

`BoundAction.allowed` is true only when the gate verdict is `ALLOW` and the
mode allows the action. A parse failure yields `BLOCK` with a `fail-closed:`
reason and no gate action.

`bind_batch(payloads, observation, ...)` validates the whole batch before any
step could run: one schema-invalid step blocks every step with the failing
index in the reason. Gate-blocked steps keep their own verdict, so callers
check `all(b.allowed)`. Batches are capped at 16 steps.
