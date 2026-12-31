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
| **Android phone** | Screenshot + UI dump through ADB (`drivers/android.py`) | ADB `input tap/swipe/text`, package launch, key events | Mapping layer, `AdbExecutor` in Rust, and gate-first `AndroidPhoneExecutor` plug (`phone/android-adb`) in-tree; fixture tasks pass, real-device smoke and emulator run pending |
| **iOS phone** | WDA screenshot (logical points) + accessibility snapshot (`drivers/wda.py`) | WDA HTTP taps/swipes, keys, app launch, home and best-effort back (logical → physical scaling) | Client, coordinate mapping and gate-first `WdaPhoneExecutor` plug (`phone/ios-wda`) in-tree; fixture tasks pass, live WDA session pending |
| **Browser (any desktop)** | DOM refs and snapshots (`browser_dom.py`), accessibility-tree fast path (`browser_a11y.py`), CDP (`browser_cdp.py`), extension bridge (`browser_extension.py`) | DOM clicks/fills/presses, gate-first `BrowserDevice` and `BrowserExecutor` (navigate/click/type/select/upload/scroll/screenshot), selector-free replay | In-tree; DOM/accessibility-level only |
| **CLI software** | `--help` / `SKILL.md` discovery, JSON output | Sanitized `cli-hub` command builder and generated harnesses | Command builder in-tree; hub executor plug in-tree (`exec_cli.py`) |
| **Terminal/sandbox** | stdout, exit codes, files | Generated scripts in sandboxes or VMs | argv-only `TerminalExecutor` in-tree (`exec_terminal.py`); sandbox backends are plugs |
| **Embodied** | sensors/camera on the controller node | servo/motor commands | Protocol accepts `DeviceKind.EMBODIED`; the gate classifies `embodied.move/grasp/place/release/hold/stop` as write and fails closed on unknown `embodied.*` verbs; machine-profile envelope rules and executor are design-only |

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

`PhoneAction` renders normalized actions to ADB command strings: `tap`, `long_press`, `swipe`, `type`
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

## Phone executor plugs

`phone_executor.py` wraps the two phone transports with the same contract as
`BrowserDevice`:

- **Gate first.** `gate.classify` runs before any transport call: `BLOCK` never
  dispatches, `CONFIRM` needs an `Approval`, and the mode allowlist applies.
- **Dry-run by default.** `ActuationMode.DRY_RUN` records the plan in `planned`
  and dispatches nothing - no adb process, no HTTP request, no WDA session.
- **Hash-only receipts.** Every outcome appends a `phone_action` record with
  `status`, `kind`, `mode`, fixed `reason` code, `command_sha256` and artifact
  digests (`{kind, sha256, bytes}`). Raw text, targets, exception messages and
  media never enter the receipt.
- **Hashed artifacts.** Screenshots, UI dumps and page sources are written to a
  content-addressed `ArtifactStore` (`<sha256>.<ext>`); `cleanup()` removes
  created files and `close()` removes owned temporary stores.
- **Typed outcomes.** `timeout`, `device_absent` and `error` are distinct
  statuses; a missing adb binary, unreachable WDA or expired command becomes a
  receipted outcome instead of a crash.

Actions are `Action` values: `tap`, `long_press`, `swipe`, `type`, `keyevent` (Android),
`screenshot`, `observe`/`ui_dump` (Android) or `observe`/`source` (iOS), and
`launch`. iOS also accepts direct `home` and `back`; Android navigation uses
`keyevent` with `home` or `back`. Targets are selector-free where possible:

| Target | Meaning |
|---|---|
| `"Save"` / `"General"` | Element name matched case-insensitively against a fresh UI dump (Android) or page source (iOS) |
| `"#3"` / `"ref:3"` | Ref from the last `observe`, reusing the cached element table |
| `"500,500"` | Normalized 0-1000 coordinates (Android pixels, iOS logical points) |
| `"500,800,500,200,400"` | Swipe `x1,y1,x2,y2[,duration_ms]` in normalized coordinates |

`long_press` takes the same targets as `tap` (name, ref or `x,y`) and holds for a
fixed 600 ms: Android issues a zero-distance `input swipe x y x y 600`, iOS posts a
W3C touch pointer hold (`pointerDown`, `pause`, `pointerUp`) to `/session/<id>/actions`.

`launch` validates bare package ids (Android) and bundle ids (iOS); anything
else is blocked as an invalid target. iOS `home` dispatches the WDA home-button
command. iOS `back` dispatches a best-effort left-edge swipe: the fixture covers
request construction, not real app navigation or guaranteed back behavior.
Register them by name via
`phone/android-adb` and `phone/ios-wda`, or inject the transport directly.
Fixture tasks and fakes live in `tests/fixtures/phone/` and
`tests/test_phone_executors.py`.

## What "all machines" means operationally

One intent (`"book the flight, then message Ana the details"`) fans out across devices by
the actuation ladder per step: CLI/API where available → browser DOM → phone app (macro
replay) → desktop accessibility tree → verified pixel. Each step is gated, verified,
receipted, and can be superseded by voice. The device is a plug choice per step, never an
architecture fork.
