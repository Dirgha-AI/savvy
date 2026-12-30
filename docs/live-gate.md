# Live acceptance gate

`savvy.live_gate` (`savvy live-gate`) proves the **live path** on a real
desktop: it reads the OS accessibility tree, injects real input, and requires
the state change to read back through the same channel. Every check lands in
a hash-chained receipt log (evidence digests only); the command exits non-zero
unless all checks pass.

```bash
savvy live-gate                                    # dry run: list the checks
savvy live-gate --live --out /tmp/savvy-live-gate  # run; writes report.json + receipts.jsonl
```

| Check | Verifies |
|---|---|
| `preflight` | OS permission preflight; screen-capture blockers are advisory. |
| `perceive_atspi` | Linux: GTK fixture controls visible in the live AT-SPI tree. |
| `perceive_screen` | Live full-screen gray capture via the platform driver (see `docs/screen-capture.md`); on Linux runs once the fixture is on screen. |
| `input_click` / `input_type` | Linux: real `xdotool`/`ydotool` click and typing read back as `Button clicked` / `Entry: <text>`. |
| `fixture_cleanup` | Linux: the fixture process is terminated. |
| `windows_uia` / `windows_browser` | Windows: UIA + SendInput + readback, and Chrome CDP + `DomDriver`. |
| `macos_ax_input` | macOS: AX dump of TextEdit, then a System Events keystroke re-read. |
| `receipts` | The hash chain verifies. |

A raising probe, missing tool, missing readback or missing evidence dump fails the check.

`bash scripts/linux_live_gate.sh <out-dir>` runs the Linux gate under a private
Xvfb + D-Bus + AT-SPI bus. All three `acceptance-*.yml` workflows run the gate
and upload `report.json`, `receipts.jsonl` and the raw dumps.
