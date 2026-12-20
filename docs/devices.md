# Devices: one grammar, every machine

The agent core never talks to a transport directly. Everything goes through a device
protocol — observe, decide, act, verify — so the same planner, decider, gate and receipt
loop runs on a laptop, a phone, a browser, a CLI harness or a robot controller. Savvy's
grammar (`click`, `type`, `press`, and the rest) is device-neutral; each device plug maps it
to its own action space.

See [architecture.md](architecture.md) for the layers and [browser.md](browser.md) for the
browser paths.

## Device matrix

| Machine | Observe (perception) | Act (actuation) | Savvy status |
|---|---|---|---|
| **Windows desktop** | Screenshot + changed regions; UIA element refs (`#N`) | script/CLI → UIA background → verified pixel | UIA and screen-capture drivers in-tree; general executor is a plug. A real DRIVE-mode path is demonstrated in `scripts/drive_demo.py` (Notepad typing with UIA read-back) |
| **macOS desktop** | AX element refs; live JXA smoke script | Accessibility background → pixel drive | AX driver in-tree; live acceptance script and CI job exist; executor is a plug |
| **Linux desktop** | AT-SPI element refs; live GTK fixture smoke script | Accessibility background → pixel drive | AT-SPI driver in-tree; headless acceptance script and CI job exist; executor is a plug |
| **Android phone** | Screenshot + UI dump through ADB (`drivers/android.py`) | ADB `input tap/swipe/text`, package launch, key events | Mapping layer and `AdbExecutor` exist (`devices.py`, `devices.rs`, `executor.rs`); real-device smoke and emulator run pending |
| **iOS phone** | WDA screenshot (logical points) + accessibility snapshot (`drivers/wda.py`) | WDA HTTP taps/swipes (logical → physical scaling) | Client and coordinate mapping in-tree; executor plug pending |
| **Browser (any desktop)** | DOM refs and snapshots (`browser_dom.py`), accessibility-tree fast path (`browser_a11y.py`), CDP (`browser_cdp.py`), extension bridge (`browser_extension.py`) | DOM clicks/fills/presses, gate-first `BrowserDevice` and `BrowserExecutor` (navigate/click/type/select/upload/scroll/screenshot), selector-free replay | In-tree; DOM/accessibility-level only |
| **CLI software** | `--help` / `SKILL.md` discovery, JSON output | Sanitized `cli-hub` command builder and generated harnesses | Command builder in-tree; hub executor plug in-tree (`exec_cli.py`) |
| **Terminal/sandbox** | stdout, exit codes, files | Generated scripts in sandboxes or VMs | argv-only `TerminalExecutor` in-tree (`exec_terminal.py`); sandbox backends are plugs |
| **Embodied** | sensors/camera on the controller node | servo/motor commands | Protocol accepts `DeviceKind.EMBODIED`; machine-profile gate rules and executor are design-only |

## Device layer

`src/savvy/devices.py` mirrors `rust/src/devices.rs`:

- **Macro-first routing.** Round 0 is one text call that routes a task to an app-map
  operation or macro replay, with zero model calls. Vision is the fallback, not the
  default. Savvy: `route_macro()`, `MacroLibrary`, `AppMap`, `PhoneSession`.
- **Device outcomes.** `DeviceOutcome` names the terminal and handover cases:
  `done`, `needs_handover` (for example a captcha or slider needing a human, after which
  the task resumes), `launch_refused` and `unsupported`.
- **Platform-neutral macro steps.** `MacroStep` carries `{action, package|bundle_id, x, y,
  wait_ms}` and validates its action against the supported set — no shell strings.
- **Normalized coordinates.** Planners and macros use 0–1000 relative coordinates; the
  executor scales them to device pixels or points. `PhoneAction.to_adb` handles Android
  scaling with bounds clamping; `WdaClient` handles iOS logical points versus physical
  pixels.
- **Resilience.** Per-round checkpoints (`checkpoint.py`) allow resume; receipts are the
  audit trail; session memory carries notes across tasks; shared vocabulary avoids
  shell-unsafe interpolation.
- **App map operations.** Learned per-app commands (open a page, search, book) persist as
  stable JSON and feed macro replay. `AppMap` executes nothing itself.

## Phone actions

`PhoneAction` renders normalized actions to ADB command strings: `tap`, `swipe`, `type`
(POSIX single-quoted), `launch` (package id only), `back`, `home`, `wait`, `hand_over`,
`shell` and `finish`. Text interpolated into shell strings is quoted and validated:

- `type` text is POSIX single-quoted; embedded quotes use the `'\''` idiom.
- `launch` targets must be bare package ids, or rendering falls back to quoted literal
  text; in Rust `is_safe_package` rejects anything else.
- Key-event arguments are quoted unless alphanumeric or underscore.
- The Rust `AdbExecutor` bounds every command with a timeout (30 s default) and kills the
  child on expiry.
- `shell` is an explicit escape hatch: its command string belongs to the calling capability
  layer, so embedders must gate it themselves.

## What "all machines" means operationally

One intent (`"book the flight, then message Ana the details"`) fans out across devices by
the actuation ladder per step: CLI/API where available → browser DOM → phone app (macro
replay) → desktop accessibility tree → verified pixel. Each step is gated, verified,
receipted, and can be superseded by voice. The device is a plug choice per step, never an
architecture fork.
