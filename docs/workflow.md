# Workflows: bounded blocks with actions, conditionals, loops and HTTP

`savvy.workflow` runs a JSON step list through the gate and the egress guard.

| Kind | Shape | Notes |
|---|---|---|
| `action` | `{"kind": "action", "action": {"kind", "text", "target"}}` | Gate-classified; `BLOCK` stops, `CONFIRM` needs approval |
| `set` | `{"kind": "set", "name": "x", "value": ...}` | `$x` / `${x}` resolves in conditions, URLs, headers, bodies |
| `if` | `{"kind": "if", "cond": {...}, "then": [], "else": []}` | `eq`, `ne`, `gt`, `contains`, `truthy`, `not`, `and`, `or` |
| `loop` | `times: N` or `while: {...}, max: N` plus `steps` | Bounded; a `while` never turning false fails closed |
| `http` | `method`, `url`, `headers`, `body`, `save` | Egress-guarded through an injected fetcher; no socket here |

- **Dry-run by default.** With no injected `acts` / `fetch` callables, or in
  `ActuationMode.DRY_RUN`, every leaf step is planned and nothing dispatches.
- **Bounded.** Steps (`budget`, 200), loop iterations (100), nesting depth (8)
  and variables (64) are capped; exceeding a bound stops the workflow.
- **Fail closed.** A blocked action or URL, a non-2xx status, a malformed
  response or a raising dispatcher stops the workflow with a typed status.
- **Hash-only receipts.** Each step appends a `workflow.step` receipt with the
  step index, kind, status and the SHA-256 of the step JSON only.

```sh
savvy workflow validate FILE [--json]   # structural checks only
savvy workflow plan FILE [--json]       # dry-run plan; nothing is dispatched
```
