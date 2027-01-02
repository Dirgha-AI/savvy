# Live accessibility-tree perception (UIA / AX / AT-SPI)

`savvy.a11y_live` is one live row source over the real OS accessibility tree:

Backends: Linux AT-SPI via `atspi_smoke.py`, macOS AX via `ax_smoke.py`, and
Windows UIA via `dump_tree`. Gated by `SAVVY_LIVE=1`; failures preserve causes.

Run `savvy a11y` for a dry-run, or `savvy a11y --live --json` for a
read-only digest summary.

Wire `Observer(uia=LiveA11y().rows)` into the observer. `elements()` returns
`Element` rows; `rows()` preserves UIA's offscreen flag. Tests inject transports.

## Real application acceptance

The platform workflows verify fixture controls through `LiveA11y -> Observer`
using a read-only 2x2 synthetic frame. For example:

`SAVVY_LIVE=1 python3 tests/fixtures/a11y_observer_acceptance.py --platform linux --expect "Press Me"`

macOS uses TextEdit; `throws_on_error` is an incomplete AppleScript phase, not
a fallback. Jobs upload evidence; missing controls, tools or permission fail.
