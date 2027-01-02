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

## Live capture and screen read (`SAVVY_MODE=live`)

By default (`SAVVY_MODE` unset or `dry-run`), `savvy_screenshot`,
`savvy_read_screen`, and `savvy_observe` perform zero OS I/O and return the
deterministic dry-run descriptors above.

Set `SAVVY_MODE=live` on the Python stdio server (`savvy mcp` / `savvy-mcp`)
to opt into real observation:

- **`savvy_screenshot`** (`scope="screen"`): captures a lossless native PNG via
  `savvy.drivers.screen.capture_with(capture_form="model-form", gate=False)`,
  writes the PNG to `<SAVVY_MCP_STATE_DIR>/artifacts/` (default
  `~/.savvy/mcp-live/artifacts/`), appends an Ed25519-signed `ReceiptLogV1`
  record (`mcp.capture`, hashes and metadata only — never raw pixels or
  secrets) to `receipts.v1.jsonl` (public key in `mcp-receipt.pub`), and
  returns both a JSON metadata `text` block and an MCP `image` block
  (`mimeType: "image/png"`, base64 PNG, capped at
  `SAVVY_MCP_MAX_INLINE_IMAGE_BYTES`, default 4 MiB).
- **`savvy_read_screen` / `savvy_observe`** (`scope="screen"`): probes live
  accessibility (`savvy.a11y_live.LiveA11y` — AT-SPI/AX/UIA) and real OS
  screen capture (plus local `tesseract` OCR when installed), emits an
  Ed25519-signed receipt (`mcp.read_screen` / `mcp.observe`), and returns the
  structured observation JSON.
- **`scope="browser"` (live Chromium CDP):** set `SAVVY_CDP_URL` to an
  already-running DevTools endpoint such as `http://127.0.0.1:9222`. Endpoints
  must be loopback by default (`SAVVY_CDP_ALLOW_REMOTE=1` allows a remote
  host; URLs with credentials are rejected). `savvy_screenshot(scope="browser")`
  captures a real PNG via `Page.captureScreenshot`, writes it under
  `<SAVVY_MCP_STATE_DIR>/artifacts/`, appends a signed `mcp.capture` receipt
  (`page_url_sha256`, `page_title`, hashes — no pixels or secrets) and returns
  text metadata plus an MCP `image` block. `savvy_read_screen` and
  `savvy_observe` with `scope="browser"` return live title, URL, and an
  interactive DOM/accessibility summary (links, buttons, inputs with bounding
  boxes) plus a signed `mcp.read_screen` / `mcp.observe` receipt (counts and
  hashes only). An unset, closed, or non-loopback endpoint fails closed with
  `capture_unavailable` and a signed `*_failed` receipt.
- **Fail-closed guarantees:** in `SAVVY_MODE=live`, if no display/capture/CDP
  backend works or an unsupported scope is requested, the server **never**
  returns a dry-run stub — it returns an MCP tool error (`isError: true`) with
  `{"code":"capture_unavailable", ...}` and emits a signed `*_failed` receipt.
  `SAVVY_MODE=disabled` or an unknown value also fails closed.

## Gated live actuation (`SAVVY_MODE=live`)

With `SAVVY_MODE=live`, an approved `savvy_click`, `savvy_type`, or `savvy_act`
(only after `classify(action)` allows it and the single-use ticket bound to the
`action_hash` is consumed) drives a real OS input adapter via
`savvy.os_input.create_os_adapter` (`xdotool`/`ydotool` on Linux, UI
Automation/CGEvent on Windows/macOS). The live kinds are exactly the gate's
eight canonical write verbs: `click`, `tap`, `double`, `right_click`, `type`,
`key`, `press` and `scroll` (via `savvy_act`). Bare `move` is gate-classified
READ (no ticket, no actuation), and unknown kinds such as `double_click` or
`hotkey` fail closed at the gate (`decision=Block`, no ticket), so they never
reach actuation. Pointer targets resolve from numeric
`x`/`y` args, an `x,y` / `(x, y)` target string, or the live a11y tree's
matching element center (`resolved_via: "a11y"`). Unsupported kinds,
unresolvable targets, and unavailable backends fail closed (`isError: true`,
`code` in `executor_unavailable` / `target_not_found` / `action_unsupported` /
`actuation_failed`). Every attempt appends an Ed25519-signed `ReceiptLogV1`
record (`mcp.act` or `mcp.act_failed`) with `action_hash`, `approval_id`,
`action_kind`, backend, `point`, and `post_capture_sha256` when a post-action
capture succeeds; typed text is represented only by `text_len` and
`text_sha256`, never raw. Dry-run remains the byte-identical default when
`SAVVY_MODE` is unset or `dry-run`.
