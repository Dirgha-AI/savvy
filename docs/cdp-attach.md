# Live CDP attach path (`savvy cdp`)

`savvy.live_browser` launches its own throwaway Chrome behind the live gate.
`savvy.cdp_live` is the other half of the live CDP path: it attaches to a
Chrome/Chromium **you** started with remote debugging — for example your real,
logged-in profile — over Savvy's stdlib CDP transport and `DomDriver`.

Gate first: start Chrome with a debugging port.

```bash
chrome --remote-debugging-port=9222 --user-data-dir=$TMPDIR/savvy-profile
```

Then, dry-run by default and live only with `--live` (or `SAVVY_LIVE=1` in
Python):

```bash
savvy cdp status                       # dry run: endpoint + how to start Chrome
savvy cdp status --live                # /json/version: browser, protocol, page URL
savvy cdp snapshot --live --json       # live DOM snapshot through DomDriver
savvy cdp fill 1 ada --live            # fill ref 1
savvy cdp click 2 --live               # click ref 2
savvy cdp press Enter --live
savvy cdp navigate https://example.test --live
```

## Python

```python
from savvy.cdp_live import CdpSession

with CdpSession(port=9222, target_url="example.test") as session:
    print(session.info)            # browser, protocol, page_url, targets
    elements = session.snapshot()  # DomDriver-normalized elements
    session.fill(elements[0]["ref"], "ada")
    session.click(elements[1]["ref"])
```

- `read_version` and `list_pages` read `/json/version` and `/json/list` with
  stdlib `urllib` and proxies disabled; `pick_page` chooses the page target
  (URL substring first, else the first page).
- `CdpSession` requires `SAVVY_LIVE=1` unless the caller is behind `--live`
  (`require_live=False`).
- Fail closed: an unreachable endpoint, missing page target, CDP error or bad
  JSON raises `CdpLiveError` naming the step (`gate`, `version`, `targets`,
  `connect`, `snapshot`, `fill`, `click`, `press`, `navigate`); `navigate`
  requires an acknowledged `Page.navigate` and reads the page URL back before
  updating `info['page_url']`.

Tests: `tests/test_cdp_live.py` (hermetic: injected opener and transport
factory; no browser needed).
