# Savvy demo mockups (synthetic fixtures)

Three self-contained, offline, own-brand app fixtures used by the hero film and the live
runner. No real accounts, messages, people, companies or logos; all addresses use the
reserved `.example` TLD.

| File | Purpose |
|---|---|
| `northwind-mail.html` | Inbox + invoice thread + "Schedule payment" action (amber ASK gate beat) |
| `harbor-chat.html` | Channels; `#staging` shows deploy-bot's cleanup suggestion (red BLOCK beat) |
| `signet-files.html` | File library + share panel (browser fill/click/verify beat) |
| `hud.js` | Savvy overlay in a **shadow root** (pill, command caption, plan strip, gate card, verify toast, receipt card, point ring, synthetic badge). Not visible to the page snapshot. |
| `mock.css` | Shared app styles; system fonts, no external assets |
| `fixtures/*.js` | Deterministic synthetic data (plain `<script>` files so pages also work from `file://`) |
| `index.html` | Launcher page for manual review |

## Open for a look

```powershell
python -m http.server 8765 --directory examples/mockups
# then open http://127.0.0.1:8765/northwind-mail.html
```

## Drive it for real

`scripts/demo_mock_run.py` starts a static server, launches Chrome, and drives each page through
Savvy's real `CdpTransport` → `DomDriver` → `BrowserDevice` path in `DRIVE` mode. Every action
is classified by `gate.classify`; the HUD only mirrors what the run actually did. Receipts are
hash-chained with `ReceiptLog` and verified with `verify()`. Outputs go to `runs/demo/`.

## HUD API (called by the runner via CDP `Runtime.evaluate`)

Each method returns a Promise: `reset()`, `listen(text)`, `set(state)`, `plan(labels)`,
`step(i, state)`, `point(selector, label)`, `pointOff()`, `gate({decision, title, detail, risk})`,
`resolve('allow'|'deny')`, `hideGate()`, `verify(text)`, `receipt({rows, chain, hash})`, `done()`,
`hidePill()`.

`hud.js` is display-only: the runner never clicks the HUD, and the shadow DOM keeps its
buttons and labels out of the accessibility snapshot Savvy sees.
