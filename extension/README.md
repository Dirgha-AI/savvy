# Savvy Browser Bridge (Chrome extension)

An optional, dependency-free Manifest V3 extension that lets Savvy drive the
browser you are already logged into. It speaks one local WebSocket and forwards
each command to Chrome's debugger API (CDP), attaching to the active tab on
demand. There is no build step and nothing to install.

## Load it unpacked

1. Open `chrome://extensions` in Chrome (or any Chromium browser).
2. Turn on **Developer mode** (top right).
3. Click **Load unpacked** and pick this `extension/` folder.
4. Pin **Savvy Browser Bridge**, open the popup and check the port (default
   `9223`). Savvy listens on `ws://127.0.0.1:<port>`; change it in the popup if
   needed.
5. Start Savvy's bridge, e.g.
   `ExtensionBridge(port=9223).connect()` from `savvy.browser_extension`.

Chrome will show a "Savvy Browser Bridge started debugging this browser" bar
while a tab is attached. Click **Cancel** on that bar to detach.

## What it can do

- Drive your existing browser session: cookies, logins, extensions and open
  tabs are the real ones, not a fresh automation profile.
- Forward any CDP command to the active tab (`Page.navigate`,
  `Accessibility.getFullAXTree`, `Runtime.evaluate`, `Input.*`, ...) and stream
  CDP events back to Savvy.
- Attach lazily: the first command attaches to the active tab with protocol
  version `1.3`; later commands reuse the attachment.
- Fail closed: if there is no active tab, the debugger cannot attach, or the
  command errors, Savvy receives `{id, error}` and raises instead of guessing.

Wire format (JSON text frames):

```
Savvy -> extension:  {id, method, params}          one CDP command
extension -> Savvy:  {id, result}                  command reply
extension -> Savvy:  {id, error}                   command failed
extension -> Savvy:  {id: null, event, params, tabId}   CDP event stream
```

## Privacy

The extension never reads page content on its own. It only runs the CDP
commands Savvy forwards to it, and only streams back the events Chrome emits
for those commands. Nothing is sent anywhere except `127.0.0.1` on the
configured port: no telemetry, no remote server, no analytics. Storage is
limited to the port and the last connection status (`chrome.storage.local`).

## Alternative: CDP with no extension

If you do not want an extension, start Chrome with a debugging port and talk to
it directly:

```
chrome.exe --remote-debugging-port=9222 --user-data-dir=%TEMP%\savvy-profile
```

Then read `http://127.0.0.1:9222/json/version` for the
`webSocketDebuggerUrl` and connect to that with Savvy's CDP transport. This is
the standard Playwright/puppeteer-style path. Trade-offs:

| | Extension bridge | Plain CDP |
|---|---|---|
| Existing logged-in profile | yes | needs `--user-data-dir` of that profile (Chrome must be fully closed first) |
| Extra install | load unpacked once | none |
| Browser UI bar / consent | Chrome shows a debug bar per tab | none |
| Port | 9223 (configurable in popup) | 9222 (Chrome's default) |

Use the CDP path for headless or disposable profiles; use the extension when
the point is to operate the browser the user already trusts.
