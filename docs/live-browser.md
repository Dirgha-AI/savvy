# Live browser gate

`savvy.live_browser` (`savvy live-browser`) proves the **live browser path**:
it serves a loopback fixture page, launches real Chrome/Chromium with remote
debugging, and works the page through Savvy's stdlib CDP transport and
`DomDriver` — navigate, snapshot, fill, keypress and click — requiring every state
change to read back from the live DOM. Checks are `live_gate` steps, so they
land in the same hash-chained receipt log (evidence digests only) and the
command exits non-zero unless all checks pass.

```bash
savvy live-browser                                      # dry run: list the checks
savvy live-browser --live --out /tmp/savvy-live-browser # run; writes report.json + receipts.jsonl
savvy live-browser --live --profile ~/.savvy/chrome     # reuse a logged-in profile (kept)
savvy live-gate --live --browser                        # live gate + browser checks together
```

| Check | Verifies |
|---|---|
| `browser_launch` | Chrome/Chromium found (`SAVVY_CHROMIUM` or PATH), started on CDP, navigated to the loopback fixture. |
| `browser_perceive` | The live DOM snapshot contains the fixture textbox and button. |
| `browser_fill` | Filling the textbox reads back exactly as `ada` in a fresh snapshot. |
| `browser_press` | A real CDP `Backspace` edits the value to `ad`, verified by a fresh DOM read. |
| `browser_click` | Clicking the button is read back from the DOM as `clicked:ad`. |
| `browser_cleanup` | CDP transport, Chrome and the fixture server are stopped. |
| `receipts` | The hash chain verifies. |

A missing browser, raising transport, missing readback or failed cleanup fails
the check. `--headed` shows the window; the default is headless.

Profiles: by default a throwaway temp profile is created and removed on close.
`--profile DIR` reuses a persistent, logged-in profile — its contents are never
deleted and never written to receipts or evidence.

Set `SAVVY_LIVE=1` with a Chrome/Chromium binary present to run the real smoke
in `tests/test_live_browser.py` and the lower-level transport round trip in
`tests/test_browser_cdp.py::RealChromiumTransportTests`; the other tests are
hermetic fakes. The focused `.github/workflows/acceptance-cdp.yml` workflow runs
the transport test on Linux and uploads this command's report and verified
receipts as `cdp-live-evidence`.
