# Browser use in Savvy

Savvy drives a browser at the **DOM and accessibility level** through one small
interface: `Transport.call(method, params) -> dict`. `browser_dom.DomDriver`
normalizes DOM snapshots into elements and forwards `snapshot`/`click`/`fill`/`press`;
`browser_executor.BrowserExecutor` is the gate-first action plug with the
accessibility-tree fast path, artifact storage and selector-free replay;
`browser_device.BrowserDevice` wraps the DOM driver as a gate-first device. No
browser plugin is required; the extension is an optional second path.

## Choosing a connection

| Path | Needs | Drives | Status |
|---|---|---|---|
| `CdpTransport` (`browser_cdp.py`) | Chrome started with `--remote-debugging-port=9222`, or `launch_chromium()` | That Chrome instance | Stdlib WebSocket client; exercised against headless Chrome and loopback fakes |
| `launch_blood_browser()` (`browser_blood.py`) | Optional blood-browser 0.1.1 binary (Linux x86-64/arm64, macOS 15+ arm64) | That blood-browser CDP server | Optional, never the default; verified live 26 Dec 2026; unit-tested with a fake binary and loopback server |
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

For a local headless launch, `launch_chromium()` finds a Chromium/Chrome binary
(`SAVVY_CHROMIUM` or `PATH`), starts it with a temporary profile and a bounded readiness
wait, and returns a `ChromiumProcess` whose `close()` stops the child and removes the
temporary profile. On timeout or launch failure the child and profile are cleaned up
before `CdpError("launch", ...)` is raised. It is optional: the fake CDP fixture tests
never require a browser binary.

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

### Optional: blood-browser backend

[blood-browser](https://github.com/context-dot-dev/blood-browser) is an optional
third-party CDP server that Savvy can attach to instead of Chrome. It is **never
the default**: Chromium/Playwright stays the default backend, and nothing in
Savvy imports or launches blood-browser unless you call `launch_blood_browser()`
or point `CdpTransport` at a port you started yourself.

Verified live on 26 Dec 2026 against blood-browser 0.1.1 (Linux x86-64):
`blood-browser serve --cdp --port 9222` exposes a DevTools endpoint, and Savvy's
existing `CdpTransport(port=...)` + `DomDriver` worked end to end — navigate,
snapshot, fill, click, `a11y_snapshot` and `screenshot` all succeeded (click
changed `document.title` to `clicked:Ada`).

```python
from savvy.browser_blood import launch_blood_browser
from savvy.browser_cdp import CdpTransport
from savvy.browser_dom import DomDriver

with launch_blood_browser() as proc:          # SAVVY_BLOOD_BROWSER, PATH, then common paths
    cdp = CdpTransport(port=proc.port)
    dom = DomDriver(cdp)
    elements = dom.snapshot()
    dom.click(1)
    cdp.close()
```

`launch_blood_browser()` starts `blood-browser serve --cdp --port <port>`, waits
(bounded, default 10 s) for `/json/version`, then creates a page target with
`PUT /json/new?url=about:blank` — required because `/json/list` is empty until a
target exists. The page-target request uses the remaining budget (clamped to
0.5–2 s), so the worst-case launch is about `timeout + 1 s` with the default
probe. On timeout, failure or interruption (for example Ctrl-C) the child is
stopped before `CdpError("launch", ...)` (or the interrupting exception)
propagates. `find_blood_browser()` checks `SAVVY_BLOOD_BROWSER` (an unusable
override is reported, not silently skipped), then `blood-browser` on `PATH`,
then common install paths (`~/.local/bin`, `/usr/local/bin`, `/usr/bin`,
`/opt/homebrew/bin`).

Caveats (blood-browser 0.1.1, 26 Dec 2026):

- **Platforms:** 0.1.1 ships Linux x86-64/arm64 and macOS 15+ on Apple silicon
  only; no Windows build in 0.1.1. Upstream 0.1.2/0.1.3 (26 Dec 2026) add an
  experimental Windows x64 build that Savvy has not verified.
- **CPU and libc:** Linux x86-64 needs AVX2 and glibc >= 2.28; Linux arm64 needs
  Armv8.2 dot-product; macOS needs 15 or later on Apple silicon.
- **Security:** no security audit; do not point it at untrusted pages or expose
  its CDP port.
- **Heavy pages:** may time out or stall; keep Chromium as the fallback.
- **Empty output:** direct CLI use (for example `html` or `eval`) can exit 0
  with empty output on success; treat empty output as failure. The launcher
  does not parse CLI output — it decides readiness from `/json/version` and
  requires a page target from `/json/new`.
- **Pinned build:** the verified Linux x86-64 build is blood-browser 0.1.1;
  sha256 of the decompressed binary is
  `6cd83be6e387386ed6bb9106ce8cf79604e10cb27baed76771a5b1b610de897b` (the release
  asset `blood-browser-linux-x64.gz` is
  `0456b8a9be60a4f03fc6be2628e568885d238a7a9d7c631fa8f5a024e8e0bf03`).

## Browser executor plug: a11y fast path and selector-free replay

`browser_executor.BrowserExecutor` is the action plug over an injectable
`Transport.call(method, params)` (default `CdpTransport` via the
`browser-executor/cdp` built-in). It is registered lazily; importing `savvy.plugs`
does not import a browser module or open a socket.

| Action kind | Transport call | Notes |
|---|---|---|
| `navigate` | `navigate` | `http`, `https`, `about` and `data` URLs only; `javascript:` is refused |
| `click` | `click` | Target by numbered `ref`, `a11y_id` or role/label; gate sees the label |
| `type` | `fill` | Target by `ref`/`a11y_id`/label; credential text is blocked by the gate |
| `select` | `select` | Sets the option by value or visible text and fires input/change |
| `upload` | `upload` | Selector-free file input via the node's backend id; confirmation required |
| `scroll` | `scroll` | `dx`/`dy` page scroll |
| `screenshot` | `screenshot` | PNG/JPEG capture stored as a hashed artifact |
| `snapshot` | `a11y_snapshot` | Numbered accessibility element table stored as a JSON artifact |
| `frame` | `frame` | `{"kind": "frame", "index": N}` enters the Nth same-origin iframe in the current scope; `{"kind": "frame", "top": true}` steps back out one frame level |

Frame switching is selector-free: `frame` pushes the Nth `<iframe>` of the current
scope onto an in-page frame stack and reads its `contentDocument` — cross-origin frames
fail closed with a typed error — and clears the element table so the next snapshot reads
the frame's document. Entering a child frame from inside a frame nests; `{"top": true}`
pops one level, and `navigate` resets the scope to the top document. Inside a frame,
`a11y_snapshot` falls back to the DOM snapshot, clicks add every enclosing iframe's
viewport offset to the element centre, and `scroll` targets the innermost frame window;
`upload` inside a frame is refused. A removed or navigated-away frame is detected and
the scope falls back to the top page.

`a11y_snapshot` calls `Accessibility.getFullAXTree`, drops ignored/non-actionable nodes,
and numbers the rest `1..N`. Each element also gets a deterministic id
(`a11y-<12 hex>` from normalized role and name, suffixed on duplicates). Actions resolve
a target against a fresh snapshot: `a11y_id` first, then exact role/label. Ambiguous
labels and missing/disabled targets fail closed; no CSS or XPath selector is sent to the
page.

Safety follows the same ladder as the rest of Savvy:

- **Dry-run is the default.** In `ActuationMode.DRY_RUN` every step is validated,
  classified and recorded in `planned`, but the transport is never called.
- **Gate first.** `gate.classify` runs before any transport call: credential text and
  hard rules block, destructive/send/spend/upload surfaces require an
  `browser_device.Approval(granted=True)`, and `guide` mode only allows guidance verbs.
- **Receipts are hash-only.** Every outcome appends a `browser` receipt with the step
  kind, mode, status, target/command hashes, artifact hashes/paths and a fixed reason
  code. Raw typed text, URLs, upload paths and exception messages stay out of receipts.
- **Artifacts are content-addressed.** Snapshots land under `a11y/<sha16>.json` and
  screenshots under `screenshots/<sha16>.png` (or `.jpg`), with `sha256`, size and path
  returned on the outcome and recorded in the receipt. Pass `artifacts=` (an
  `ArtifactStore` or directory path) to choose the root; otherwise a temporary directory
  is used.

### Selector-free replay

A recorded plan is plain JSON whose steps cite accessibility ids and labels:

```json
{
  "version": 1,
  "task": "login",
  "steps": [
    {"kind": "navigate", "url": "https://fixture.test/login"},
    {"kind": "type", "a11y_id": "a11y-...", "role": "textbox", "label": "Email",
     "text": "user@example.com"},
    {"kind": "click", "a11y_id": "a11y-...", "role": "button", "label": "Sign in"},
    {"kind": "assert_text", "text": "Welcome back"},
    {"kind": "screenshot", "name": "login-done"}
  ]
}
```

`BrowserReplay(executor, approval=None).replay(plan)` validates the plan shape, rejects
`selector`/`css`/`xpath` keys outright, and replays with zero model calls. Each target
step refreshes the a11y snapshot, resolves by id then role/label, and stops at the first
blocked, unapproved, missing-target or failed assertion. The default executor is
dry-run, so replay plans without dispatching until a live mode (`background`/`drive`) is
chosen. `load_plan(path)` loads and validates a plan file.

The fixture suite in `tests/test_browser_executor.py` records 20 web tasks (login,
password reset, signup and validation, search and pagination, list navigation/delete/
scroll, upload and missing file, forms and contact, settings, checkout, logout, report
filter) against a loopback fake CDP server. All 20 replay selector-free through the real
`CdpTransport` and `BrowserExecutor`, storing a11y snapshots and screenshots and
verifying the receipt chain.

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
non-http(s) schemes (`file:`, `javascript:`, `data:`, ...) except the browser's
own `chrome://settings` page, IP literals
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

- DOM/accessibility level only: no OS-level browser control (windows, tabs, native dialogs).
- The extension transport speaks raw CDP; mapping CDP methods onto `DomDriver`'s
  `snapshot`/`click`/`fill` vocabulary is the caller's job (the CDP transport does this
  mapping itself).
- No live run against an already logged-in user profile has been recorded yet
  ([ROADMAP](../ROADMAP.md)).
