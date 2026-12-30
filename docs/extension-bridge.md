# Extension bridge live path (`savvy bridge`)

The MV3 extension in `extension/` (Chrome's own `chrome.debugger`, dialling
`ws://127.0.0.1:9223`) and `savvy.browser_extension.ExtensionBridge` speak
`{id, method, params}` / `{id, result}` JSON frames. `savvy bridge` is the
runnable end-to-end path: it listens for the extension, then drives the active
tab through CDP and `DomDriver` over that socket.

Gate first: load `extension/` unpacked in Chrome (see `extension/README.md`)
and keep the popup port at `9223` (or pass `--port`).

```bash
savvy bridge status                  # dry run: endpoint + extension hint
savvy bridge snapshot --live --json  # listen, attach, snapshot the active tab
savvy bridge status --live           # connected, page url/title/readyState
savvy bridge navigate https://example.test --live
savvy bridge fill 1 ada --live       # snapshots first, then fills ref 1
savvy bridge click 2 --live
savvy bridge press Enter --live
```

`--wait SECONDS` (default 30) bounds how long the listener waits for the
extension to dial in; `--timeout` bounds each CDP command. Dry-run is the
default; `--live` is the gate. `fill` and `click` take a `snapshot()` first so
refs are validated against the live DOM in the same run. Only clients whose
WebSocket `Origin` is `chrome-extension://...` are accepted, so a web page
cannot impersonate the extension on loopback. `navigate` validates the URL
scheme, checks `Page.navigate` for `errorText`, then polls the page until it
is `complete` at the requested URL before reporting success.

## Python

```python
from savvy.browser_extension import ExtensionBridge, ExtensionCdpTransport
from savvy.browser_dom import DomDriver

bridge = ExtensionBridge(port=9223).connect(timeout_s=30)
transport = ExtensionCdpTransport(bridge, timeout=10)
try:
    driver = DomDriver(transport)
    elements = driver.snapshot()
    driver.fill(elements[0]["ref"], "ada")
finally:
    transport.close()
```

`ExtensionCdpTransport` subclasses `CdpTransport` and only reroutes
`send_cdp` to the bridge, so the full CDP vocabulary (`snapshot`, `click`,
`fill`, `select`, navigate, press, a11y, screenshot) works unchanged; an
extension `{id, error}` reply or a dropped socket becomes a `CdpError` naming
the CDP method. Any failure raises — nothing is retried behind the caller.

Tests: `tests/test_bridge_live.py` (in-process bridge double + one real
loopback WebSocket roundtrip with a fake extension; no Chrome needed).
