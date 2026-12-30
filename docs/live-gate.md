# Live acceptance gate

`savvy.live_gate` (`savvy live-gate`) proves the **live path** on a real
desktop: Savvy reads the OS accessibility tree and injects real input that
changes application state, read back through the same perception channel.
Every check is written to a hash-chained receipt log (evidence digests only)
and the command exits non-zero unless every check passed.

```bash
savvy live-gate                                    # dry run: list the checks
savvy live-gate --live --out /tmp/savvy-live-gate  # run them, write report.json + receipts.jsonl
savvy live-gate --live --out /tmp/savvy-live-gate --json
```

## Checks

| Check | Verifies |
|---|---|
| `preflight` | OS permission preflight is ready; screen-capture blockers are advisory (perception here is the accessibility tree, not pixels). |
| `perceive_atspi` | Linux: a GTK fixture window's controls are visible in the live AT-SPI tree. |
| `input_click` | Linux: a real `xdotool`/`ydotool` click on the fixture button changes its label to `Button clicked` in the tree. |
| `input_type` | Linux: real typing into the fixture entry renders `Entry: <text>` in the tree. |
| `fixture_cleanup` | Linux: the fixture process is terminated. |
| `windows_uia` / `windows_browser` | Windows: `scripts/windows_uia_acceptance.py` (UIA + SendInput click + UIA readback) and `scripts/windows_browser_acceptance.py` (Chrome CDP + `DomDriver`). |
| `macos_ax_input` | macOS: `scripts/macos_ax_acceptance.sh` (live AX dump of TextEdit, then a System Events keystroke re-read through AX). |
| `receipts` | The hash chain verifies. |

A raising probe, a missing tool or a missing readback is a failed check.

## Linux runner and CI

`bash scripts/linux_live_gate.sh <out-dir>` starts a private Xvfb + D-Bus +
AT-SPI bus and runs the gate (needs `xvfb`, `dbus`, `at-spi2-core`,
`python3-gi`, `gir1.2-gtk-3.0`, `gir1.2-atspi-2.0`, `xdotool`). All three
`acceptance-*.yml` workflows run the gate on `main` and as pull-request
checks for the paths they cover, and upload `report.json`, `receipts.jsonl`
and the raw dumps.
