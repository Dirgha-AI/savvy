# Browser use in Savvy

Savvy drives a browser at the **DOM level** through one small interface:
`Transport.call(method, params) -> dict` with `snapshot`, `click`, `fill` and `press`.
`browser_dom.DomDriver` normalizes snapshots into elements and forwards actions;
`browser_device.BrowserDevice` wraps it as a gate-first device. No browser plugin is
required; the extension is an optional second path.

## Choosing a connection

| Path | Needs | Drives | Status |
|---|---|---|---|
| `CdpTransport` (`browser_cdp.py`) | Chrome started with `--remote-debugging-port=9222` | That Chrome instance | Stdlib WebSocket client; exercised against headless Chrome |
| `ExtensionBridge` (`browser_extension.py`) + `extension/` | Load the unpacked extension at `chrome://extensions` | The already open Chrome (existing logins and tabs) | Unit-tested with a loopback fake server; live logged-in session not yet exercised |
| `PlaywrightTransport` (`browser_dom.py`) | The optional `dirgha-savvy[ui]` extra | A Playwright-launched page | Tested against a fake page; real-browser smoke pending |

### 1. No extension: Chrome DevTools Protocol

```powershell
# Dedicated profile: keep the debug port away from your daily browser.
& "C:\Program Files\Google\Chrome\Application\chrome.exe" `
    --remote-debugging-port=9222 --user-data-dir="$env:TEMP\savvy-cdp-profile"
```

```python
from savvy.browser_cdp import CdpTransport
from savvy.browser_dom import DomDriver

cdp = CdpTransport(port=9222)                 # discover() runs on first call
dom = DomDriver(cdp)
elements = dom.snapshot()                     # numbered refs 1..N from the live DOM
dom.fill(3, "hello@example.com")              # focus + native setter + input/change
dom.click(2)                                  # scrollIntoView + real mouse press/release
dom.press("Enter")
cdp.close()
```

- Discovery reads `GET /json/list`, picks a `type=="page"` target (optionally preferring
  `target_url`), and fails with a message showing the launch flag if nothing answers.
- The WebSocket client is stdlib-only RFC 6455 (masked frames, all three length forms,
  fragmentation, ping/pong). Element refs are revalidated on every use, so a navigation
  fails loudly instead of clicking the wrong place.
- Caveat: this attaches to a Chrome launched with the debug port. Chrome will not open
  the port in an already-running default profile.

### 2. Optional extension: drive the browser you already use

`extension/` is a Manifest V3 service worker with no build step and no dependencies
(`debugger`, `tabs`, `activeTab`). Its popup shows connection status and the port
(default `9223`). Load it unpacked at `chrome://extensions` with Developer mode on.

The extension dials `ws://127.0.0.1:9223`; Savvy listens:

```python
from savvy.browser_extension import ExtensionBridge

bridge = ExtensionBridge(port=9223)
bridge.connect(timeout_s=5.0)
reply = bridge.send("Runtime.evaluate", {"expression": "location.href", "returnByValue": True})
for event in bridge.events(): ...
bridge.close()
```

- `port=0` picks a free port; `role="client"` makes Savvy dial instead, for deployments
  where something else serves the extension's socket.
- Fail closed: `ExtensionNotConnected`, `ExtensionTimeout` and `ExtensionCommandError`
  name the failure; nothing is retried behind the caller's back.
- Not yet exercised end to end in a live browser session. The unit tests use a loopback
  fake server, and the JavaScript passes `node --check` and manifest parsing.

## Safety: the device gate

`BrowserDevice(dom, log=None).act(action, approval=None)` runs `gate.classify` **before**
any DOM call:

- `BLOCK` (for example credential text) never touches the transport.
- `CONFIRM` refuses unless an `Approval(granted=True)` is passed; `Approval(granted=False)`
  still refuses.
- Unknown action kinds, non-ref targets and driver exceptions return an error outcome with
  the message; there is no silent pass.
- `ActuationMode.DRY_RUN` records the intended call in `planned`/`calls` without
  performing it; `BACKGROUND` and `DRIVE` perform it.

### Domain guard

Browser/network targets also pass `gate.DomainGuard`. The default guard blocks
non-http(s) schemes (`file:`, `javascript:`, `data:`, ...), IP literals
(including decimal/hex/octal IPv4 and IPv6), userinfo, non-ASCII or
percent-encoded hosts, backslashes/control characters and internal hostnames
such as `localhost` or cloud metadata names. For a stricter browser policy,
pass allow/deny domain patterns to `classify`:

```python
from savvy.gate import Action, DomainGuard, classify

guard = DomainGuard(allow=["example.com", "*.docs.example.org"],
                    deny=["admin.example.com"])
classify(Action(kind="click", text="open", target="https://www.example.com/"),
         guard=guard)              # allow
classify(Action(kind="click", text="open", target="https://example.com.evil.test/"),
         guard=guard)              # block: host not in allowlist
```

Exact patterns match the domain and subdomains; `*.example.com` matches
subdomains only; deny always wins. An explicit allow list is fail-closed
(`allow=[]` denies everything). The guard is lexical policy, not a sandbox: it
does not resolve DNS, follow redirects or enforce egress, so re-check redirect
targets and keep network isolation in the deployment. See [gate.md](gate.md).

## Known limits

- DOM level only: no OS-level browser control (windows, tabs, native dialogs).
- The extension transport speaks raw CDP; mapping CDP methods onto `DomDriver`'s
  `snapshot`/`click`/`fill` vocabulary is the caller's job (the CDP transport does this
  mapping itself).
- No live run against an already logged-in user profile has been recorded yet
  ([ROADMAP](../ROADMAP.md)).
