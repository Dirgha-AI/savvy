# MCP tools and host adapters

Savvy serves one newline-delimited JSON-RPC 2.0 server over stdio (`savvy mcp`).
Both cores — Python `savvy.mcp_server` and the Rust crate — expose the same
tool list and replies. Every call is **dry-run by default**: no tool captures a
screen or injects input in this core. The gate runs below the model and decides
what an action may do.

## Tools

| Tool | Class | What it returns | Gate |
|---|---|---|---|
| `savvy_observe` | read | latest screen state summary | — |
| `savvy_read_screen` | read | screen state summary for a scope | — |
| `savvy_screenshot` | read | screenshot descriptor (no capture in core) | — |
| `savvy_policy_check` | read | `{action_hash, decision, mutating, reason, risk}` | classifies only, never executes |
| `savvy_click` | execute | dry-run line + ticket when the action mutates | requires an action-hash-bound approval |
| `savvy_type` | execute | dry-run line + ticket when the action mutates | requires an action-hash-bound approval |
| `savvy_act` | execute | generic action (same gate as `savvy_click`/`savvy_type`) | requires an action-hash-bound approval |
| `savvy_plan` | read | plan lines for an intent | — |
| `savvy_decide` | read | bounded rules decision | — |
| `savvy_stop` | write-free | stop the current task | always allowed |
| `savvy_replay` | read | deterministic replay report | — |
| `savvy_approval` | control | `request` / `decide` / `status` / `events` for tickets | — |

`risk` is `Read`, `Write`, `Spend` or `Destructive`; `decision` is `Allow`,
`Confirm` or `Block`. Blocked actions never get a ticket. A caller-supplied
`approved: true` grants nothing; a mutating call replies with

```text
; approval required: id=ap-… action_hash=… expires_in_s=120 summary="…"
; not executed pending a decision bound to this hash
```

Decide the ticket through `savvy_approval` (`verb: "decide"`, same
`approval_id` and `action_hash`), then repeat the call with `approval_id` and
`action_hash`. The ticket is single-use: a replay reports
`approval replay … not executed again`, and a changed target is refused.

## Wiring a host

Both hosts speak the same stdio MCP transport, so the adapter is a config
entry pointing at `savvy mcp`; the Savvy gate stays in the server and the host
permission prompt sits on top of it.

- **OpenCode** — see [`integrations/opencode/`](../integrations/opencode/README.md).
- **Hermes** — see [`integrations/hermes/`](../integrations/hermes/README.md).

No environment variable or host flag weakens the gate: a host can only add a
prompt, not skip the ticket.

Verified hosts: OpenCode 1.19.6 (`opencode mcp list`) and Hermes Agent v1.1.0
(`hermes mcp test`) both connect to `savvy mcp` and list all twelve tools.
