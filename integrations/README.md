# Savvy host adapters

Savvy is a standalone installable module (`pip install dirgha-savvy`) that
speaks the Model Context Protocol over stdio through `savvy mcp`. Any host
that can launch a local MCP server can use the gated computer-use tools
without an integration PR in this repository.

| Host | Transport | Adapter | Status |
|---|---|---|---|
| [OpenCode](opencode/README.md) | local stdio MCP | `opencode.json` snippet + host permission rules | tested on OpenCode 1.19.6 (Linux) |
| [Hermes](hermes/README.md) | local stdio MCP (`mcp_servers`) | `config.yaml` snippet | MCP-compatible; skeleton tested with `hermes mcp test` |

The gate lives inside the MCP server (`savvy.mcp_server`), so both adapters
inherit the same policy check, action-hash approval tickets and dry-run
default. A host permission prompt is an extra layer, never a replacement.
