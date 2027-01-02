# Savvy adapter for OpenCode

OpenCode runs local MCP servers over stdio. Point one at `savvy mcp` and the
agent gets the gated computer-use tools.

## Install

```bash
pip install dirgha-savvy     # provides the `savvy` CLI
opencode mcp add savvy -- savvy mcp
opencode mcp list            # → ✓ savvy connected
```

Or merge [`opencode.json`](opencode.json) into the project's `opencode.json`
(or the global `~/.config/opencode/opencode.json`).

OpenCode V2 documents servers under `mcp.servers` and permission rules under
`permissions`; the same server entry works there:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "savvy": { "type": "local", "command": ["savvy", "mcp"] }
    }
  },
  "permissions": [
    { "action": "savvy_savvy_click", "resource": "*", "effect": "ask" },
    { "action": "savvy_savvy_type", "resource": "*", "effect": "ask" },
    { "action": "savvy_savvy_act", "resource": "*", "effect": "ask" }
  ]
}
```

## What the agent sees

OpenCode exposes MCP tools as `<server>_<tool>`, so the server name `savvy`
produces `savvy_savvy_screenshot`, `savvy_savvy_click`, `savvy_savvy_type`,
`savvy_savvy_read_screen`, `savvy_savvy_policy_check` (alongside the older
`savvy_savvy_observe`/`_act`/`_approval`). Use a different server name if you
want a shorter prefix — the tools keep their `savvy_` names.

## Gate on top

Two layers, both default-on:

1. **Savvy gate (in the server).** Every call is dry-run by default.
   `savvy_savvy_click` and `savvy_savvy_type` are classified by the policy
   gate; a mutating call returns an approval ticket bound to the action hash
   and is not reported as executed until `savvy_savvy_approval` decides that
   exact hash. Blocked actions (destructive shell text, credentials, secret
   paths) get no ticket.
2. **OpenCode permission prompt.** The `permission`/`permissions` rules above
   set `ask` on the mutating tools, so the client asks a person before the call
   is sent. A prompt does not bypass the Savvy ticket.

## Verified

- OpenCode 1.19.6 on Linux: `opencode mcp list` reports `✓ savvy connected`
  with the config in this folder.
- Gate behaviour is exercised by `tests/test_mcp_server.py` and
  `rust/tests/mcp_tools.rs` (ticket issued, single-use, hash-bound,
  blocked actions refused).
