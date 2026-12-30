# Savvy adapter for Hermes

Hermes Agent (NousResearch/hermes-agent) is MCP-compatible: its `mcp_servers`
config block launches local stdio servers, and `hermes mcp` can add, list and
probe them. The adapter is a config entry — no code fork is needed.

## Install

```bash
pip install dirgha-savvy     # provides the `savvy` CLI
hermes mcp add savvy -- savvy mcp
hermes mcp list
hermes mcp test savvy        # → ✓ Connected, ✓ Tools discovered: 12
```

Or merge [`config.yaml`](config.yaml) into `~/.hermes/config.yaml`.

## What Hermes sees

The twelve Savvy tools under their own names:
`savvy_observe`, `savvy_plan`, `savvy_act`, `savvy_decide`, `savvy_stop`,
`savvy_replay`, `savvy_approval`, `savvy_screenshot`, `savvy_read_screen`,
`savvy_click`, `savvy_type`, `savvy_policy_check`.

## Gate on top

The Savvy gate stays in the MCP server: dry-run default, policy classification
on every call, an approval ticket bound to the action hash for mutating
`savvy_click` / `savvy_type` / `savvy_act` calls, and no ticket for blocked
actions. Hermes' own tool approval (`hermes approvals`) is an additional host
layer; it does not replace the Savvy ticket.

## Verified

Hermes Agent v1.1.0 (2026-09-24) on Linux: `hermes mcp test savvy` printed
`✓ Connected (2837ms)` and `✓ Tools discovered: 12` with the five new tools
listed by name. The adapter is a config entry only; no Hermes plugin or fork.
