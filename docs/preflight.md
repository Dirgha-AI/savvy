# Preflight — OS permissions for a live run

`savvy preflight` answers one question before a live run: will this machine
actually deliver screenshots and input events? Missing OS grants otherwise look
like a model failure. Dry-run never needs any of this.

```bash
savvy preflight          # human-readable report; exit 0 only when ready
savvy preflight --json   # machine-readable report
```

## What it checks

| Platform | Checks |
|---|---|
| macOS | Accessibility trust for input (`input_ready`), Screen Recording (`screen_recording_denied`) |
| Linux | display session (`DISPLAY` / `WAYLAND_DISPLAY`), AT-SPI/DBus session bus, `xdotool` (X11) or `ydotool` (Wayland) |
| Windows | interactive session (not `Services`), user profile, PowerShell on PATH for the capture driver, `user32` input |

Checks are `pass`, `warn` or `fail`:

- **ready** is true only when no check failed.
- `warn` covers gaps that do not block input: no live screenshot driver on
  Linux yet, or a missing AT-SPI session bus (accessibility trees may be
  empty; the browser channel still works).
- Every blocker carries a `fix` line naming the exact setting or package.

## Library

```python
from savvy.preflight import run_preflight

report = run_preflight()              # real probes for this host
if not report.ready:
    for blocker in report.blockers:
        print(blocker.code, blocker.fix)
```

All probes are injectable (`platform`, `env`, `capability_probe`,
`screen_probe`, `which`), so tests run on any host with fakes and never touch
the real desktop. The input check reuses `os_input.probe_capability`, so the
preflight and the actuator agree on what is available.
