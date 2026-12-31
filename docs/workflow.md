# Workflows: bounded blocks with actions, conditionals, loops and HTTP

`savvy.workflow` runs a JSON workflow through the same gate, egress guard and
hash-chained receipts as the rest of Savvy. A workflow is a list of step
objects; every action is classified by `savvy.gate.classify` before dispatch
and every URL is checked by `EgressGuard.check_url`.

```json
[
  {"kind": "set", "name": "page", "value": "jobs/42"},
  {"kind": "http", "method": "GET", "url": "https://api.example.test/${page}", "save": "listing"},
  {"kind": "if", "cond": {"contains": ["$listing", "ready"]},
   "then": [{"kind": "loop", "times": 2, "steps": [
     {"kind": "action", "action": {"kind": "click", "text": "Continue"}}]}]}
]
```

## Step kinds

| Kind | Shape | Notes |
|---|---|---|
| `action` | `{"kind": "action", "action": {"kind", "text", "target"}}` | Gate-classified; `BLOCK` stops, `CONFIRM` needs an approval, dry-run plans only |
| `set` | `{"kind": "set", "name": "x", "value": ...}` | Binds a variable; `$x` / `${x}` resolves in conditions, URLs, headers and bodies |
| `if` | `{"kind": "if", "cond": {...}, "then": [...], "else": [...]}` | Conditions: `eq`, `ne`, `gt`, `contains`, `truthy`, `not`, `and`, `or` or a bare value |
| `loop` | `{"kind": "loop", "times": N, "steps": [...]}` or `{"kind": "loop", "while": {...}, "max": N, "steps": [...]}` | Bounded; a `while` loop that never turns false fails closed |
| `http` | `{"kind": "http", "method": "GET", "url": "...", "headers": {...}, "body": ..., "save": "name"}` | Egress-guarded through an injected fetcher; the runner never opens a socket |

## Guarantees

- **Dry-run by default.** With no injected `acts` / `fetch` callables, or in
  `ActuationMode.DRY_RUN`, every leaf step is planned and nothing dispatches.
- **Bounded.** Total steps (`budget`, default 200, max 200), loop iterations
  (default 100, max 100), nesting depth (8) and variables (64) are all capped;
  exceeding a bound stops the workflow with `budget_exceeded` or `error`.
- **Fail closed.** A blocked action, a blocked URL, a non-2xx HTTP status, a
  malformed response or a raising dispatcher stops the workflow with a typed
  status and reason; no later step runs.
- **Hash-only receipts.** Each step appends a `workflow.step` receipt with the
  step index, kind, status and the SHA-256 of the step JSON — never raw text,
  URLs, headers or response bodies.

## CLI

```sh
savvy workflow validate FILE [--json]   # structural checks only
savvy workflow plan FILE [--json]       # dry-run plan; nothing is dispatched
```
