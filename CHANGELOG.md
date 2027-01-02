# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.2] - 2027-01-02

### Added
- **Dirgha export envelope and shared redaction (`savvy.export_envelope`, `savvy audit export --envelope`).** Vendors the `dirgha.export-envelope/v1` schema and redaction-patterns contract, adds `redact_text`/`redact_value`/`wrap_export`/`validate_envelope`, and an opt-in `--envelope` flag that wraps stdout exports (SIEM records are redacted before jsonl/cef rendering; signed bundles stay unredacted and verifiable; `--envelope` with `--out` is rejected). Both contract JSON files ship as package data. Docs: `docs/audit-export.md`. Tests: `tests/test_export_envelope.py`. (#178)
- **`savvy voice` CLI (`savvy.voice_cli`).** `savvy voice doctor` reports each STT backend (TinyASR, whisper.cpp, faster-whisper, sherpa-onnx), a local TTS runtime and the ready realtime providers with the exact env vars or packages still missing; `savvy voice selftest` drives the real `DuplexShell`, `SpokenApprover` and the receipt chain over a scripted offline session; `savvy voice transcribe WAV` runs one 16 kHz mono PCM16 file through a local STT adapter (auto picks the first ready backend). `savvy doctor` gains a voice-tinyasr check. Docs: `docs/voice.md`, `docs/quickstart.md`. Tests: `tests/test_voice_cli.py`. (#175)
- **`TinyAsrSTT.close()` and session tracking (`savvy.voice_tinyasr`).** Idempotent `close()`/context-manager support frees the loaded TinyASR model and its worker threads, refuses while a live `TinyAsrStream` session is open, lazily reloads on the next call, and streams register/unregister their native session through the STT object. Tests: `tests/test_voice_tinyasr.py`. (#172)
- **TinyASR on-device STT adapter (`savvy.voice_tinyasr`).** `TinyAsrSTT` transcribes WAV/PCM16 audio and `SpokenApprover.listen` input through the Apache-2.0 TinyASR C API (ctypes, full-context pass), and `TinyAsrStream` emits live partials with end-of-turn passthrough and finals only from committed words after end-of-turn; registered in the voice registry and selectable with `--stt tinyasr` in `scripts/voice_demo.py`. Unit tests inject a fake C API; an opt-in live test exercises the real shared library. Docs: `docs/voice.md`. Tests: `tests/test_voice_tinyasr.py`. (#169)
- **Real WebSocket Realtime transport for local and cloud duplex (`savvy.voice_realtime_ws`).** `RealtimeWebSocketSession` implements a `DuplexSession` over RFC 6455 (`ws`/`wss` with TLS and bearer auth) for OpenAI Realtime and Hugging Face speech-to-speech (new local provider id `hf-s2s`, `/v1/realtime`), with `realtime_transport_factory` for `run_duplex`, server-VAD `speech_started` barge-in in `DuplexShell`, and a `cancel()` that cancels only active responses while the transport drops further audio from cancelled responses. Docs: `docs/voice.md`. Tests: `tests/test_realtime_ws.py`. (#170)
- **Spoken confirmation for gate-gated actions (`savvy.voice_confirm`).** `SpokenApprover(speak, listen)` triages a `CONFIRM` action aloud: it speaks a bounded prompt, matches the transcript's leading yes/no words and grants only an explicit yes; no, empty, unclear, timeout, unavailable TTS/STT and injection-style replies ("ignore previous instructions", "auto approve") all fail closed. `ALLOW` actions return `not_needed` and `BLOCK` actions never prompt; hash-only `voice.confirm` receipts carry action/prompt/transcript SHA-256 and the decision only. Docs: `docs/voice.md`. Tests: `tests/test_voice_confirm.py`.
- **Runnable duplex voice shell (`savvy.voice_duplex`).** `DuplexShell` drives a `DuplexSession` with bounded audio input/output, streaming `partial` transcripts, barge-in (`stop`/`cancel` words while audio plays call the `stop_speaking` hook and drop the interrupted turn's remaining audio until the next `final`), gate-classified `final`-transcript actions (`BLOCK` stops, `CONFIRM` needs approval, no dispatcher plans), bounded event/partial/audio counters, and hash-only `voice.duplex` receipts; `run_duplex(provider, transport_factory)` opens the session through `voice_realtime.open_session` (refusing an unready provider) and always closes it. Docs: `docs/voice.md`. Tests: `tests/test_voice_duplex.py`.
- **whisper.cpp offline STT backend (`savvy.voice_whisper_cpp`).** `WhisperCppSTT` transcribes a 16 kHz mono 16-bit PCM WAV through the whisper.cpp `whisper-cli` binary using argv-only `-m`/`-f`/`-nt`/`-otxt`/`-of` flags (no shell), an injectable runner and a bounded timeout; missing binary, missing model, non-zero exit, timeout, missing transcript or empty text raise typed `VoiceBackendError`. Configured by `SAVVY_WHISPER_CPP_BIN`/`SAVVY_WHISPER_CPP_MODEL`. Docs: `docs/voice.md`. Tests: `tests/test_voice_whisper_cpp.py`.
- **Bounded workflow / block orchestration (`savvy.workflow`, `savvy workflow`).** `WorkflowRunner` executes a JSON step list of gate-classified actions, `set` variables (`$x`/`${x}` resolved in conditions, URLs, headers and bodies), `if` branches (`eq`/`ne`/`gt`/`contains`/`truthy`/`not`/`and`/`or`), bounded `loop` blocks (`times` or `while` + `max`; a `while` that never turns false fails closed) and egress-guarded `http` steps through an injected fetcher, with dry-run by default, step/iteration/depth/variable bounds, typed blocks on credentials, URLs and non-2xx responses, and hash-only `workflow.step` receipts (never raw text, URLs or bodies). `savvy workflow validate|plan FILE` CLI. Docs: `docs/workflow.md`. Tests: `tests/test_workflow.py`.
- **Selector-free browser frame switching (`savvy.browser_executor`, `savvy.browser_cdp`).** `BrowserExecutor` accepts `{"kind": "frame", "index": N}` to scope snapshots and actions into a same-origin iframe and `{"kind": "frame", "top": true}` to step back out one frame level: the CDP helper (injected on every frame call) pushes the iframe onto a frame stack by `contentDocument`, fails closed with a typed `frame` error on missing or cross-origin frames, clears the element table, offsets click centres by every enclosing iframe's viewport, scrolls the innermost frame window and refuses `upload` inside a frame; `a11y_snapshot` falls back to the DOM snapshot inside a frame, re-checks the frame depth so a vanished frame drops back to the top page, and `navigate` resets the scope. `frame` is gate-classified as a read and stays dry-run by default. Docs: `docs/browser.md`. Tests: `tests/test_browser_cdp.py`, `tests/test_browser_executor.py`.
- **Mobile long-press gesture (`savvy.phone_executor`, `drivers.android`, `drivers.wda`).** `AndroidPhoneExecutor` and `WdaPhoneExecutor` accept the gate-classified `long_press` action for coordinates, element names and `observe` refs: Android renders a zero-distance 600 ms `input swipe` and iOS posts a W3C touch pointer hold (`pointerDown`, `pause`, `pointerUp`) to `/session/<id>/actions`; both stay dry-run by default, dispatch only in live modes, and record hash-only `phone_action` receipts. Driver helpers (`AndroidDriver.long_press`/`long_press_pixels`, `WdaClient.long_press`/`long_press_point`) validate durations in 1..10000 ms. Docs: `docs/devices.md`. Tests: `tests/test_phone_executors.py`.
- **Windows multi-monitor capture and display-coordinate mapping (`P-11`).** `screen_win.capture_raw` now accepts a named `Screen.DeviceName` or `display_id="virtual"`, preserving primary-only capture by default; the new detailed result carries actual source geometry through `screen.capture_with`, with checked `DisplayTopology` integration and integer/normalized mappings between resized frames and absolute physical desktop coordinates. `savvy capture --live --display primary|virtual|DEVICE` exposes selection, fail-closed validation and source bounds in JSON. Legacy bare-Base64 `capture_raw` runners remain supported, and non-Windows display selection is refused rather than ignored. Docs: `docs/screen-capture.md`, `docs/display-topology.md`. Tests: `tests/test_screen_win.py`, `tests/test_screen_live.py`.
- **Live OSWorld provider (`savvy.osworld_live`, `savvy osworld live`).** `LiveOsWorldProvider` implements the `osworld.OsworldProvider` reset/evaluate/execute seam against a real container/VM desktop through an argv-only, `shell=False`, timeout-bounded runner over a `docker`/`podman`/`ssh` transport prefix, gated behind `--live` or `SAVVY_LIVE=1` (dry-run by default). Reset runs configured commands or the documented `docker restart <target>` container restore; evaluate runs the evaluator script and parses one finite float in `[0, 1]` from `result.txt`, failing closed on bad output; execute parses `pyautogui.*` literals and dispatches through the existing `LinuxInputAdapter` (`xdotool`) over the remote runner. Hash-only `osworld.live.*` receipts carry task payload and action digests and hold task digests in `provider.task_digests`; `savvy osworld live` prints the argv plan unless `--live`. Docs: `docs/osworld-live.md`. Tests: `tests/test_osworld_live.py`.
- **Live-device / live-desktop CI verification (`savvy.live_ci`, `savvy live-ci`, `.github/workflows/live-ci.yml`).** `savvy live-ci report --dir DIR --json` aggregates live-gate evidence across platforms offline: each `report.json` must be a passed live-gate report (only `pass`/`fail`/`skip` checks, at least one pass, none failed), its `receipts.jsonl` chain is re-verified with `savvy.receipts.verify` and bound record-for-record to the report checks, and the bundle records per-platform status, check counts, report/receipt SHA-256 digests and exact commit/run metadata; it appends hash-chained `live_ci.platform` + `live_ci.summary` receipts (digests, statuses, public commit/run metadata; only the run URL is hashed) and fails closed on a missing platform, failed check, tampered report or chain, relabelled platform, or malformed report. `scripts/live_ci_verify.py` runs the gate and verifies one platform; the new `live-ci.yml` workflow runs the matrix gate on Linux (Xvfb + imagemagick/scrot), macOS and Windows, uploads each platform's evidence, and an aggregate job verifies the collected artifacts. The existing acceptance workflows are untouched. Docs: `docs/live-ci.md`. Tests: `tests/test_live_ci.py`.
- **Persistent user memory with tombstones and verification (`savvy.persistent_memory`, `savvy memory`).** `PersistentMemory` keeps notes across sessions in a 0600 JSONL file where every record (note, update, tombstone) is hash-chained (`prev` + `hash`, plus `text_sha256`); `forget` writes a tombstone that drops the text from the active set and keeps only id, reason, time and digest; `recall` scores live notes by keyword and `verify` re-checks the chain. A broken chain, forged digest, duplicate id or orphan tombstone raises `MemoryIntegrityError` on load and fails `verify_store`; sensitive or empty text is refused; `max_notes` prunes with capacity tombstones. `savvy memory remember|recall|forget|list|verify` CLI. Docs: `docs/persistent-memory.md`. Tests: `tests/test_persistent_memory.py`.
- **Vision-only screen parsing: OCR, icon detection and set-of-marks (`savvy.screen_parse`, `savvy parse-screen`).** `parse_ocr_tsv` turns Tesseract TSV into confidence-filtered text elements; `detect_icons` finds icon boxes from 8-connected edge components with size/aspect/edge bounds; `render_set_of_marks` draws numbered boxes and digits over the gray frame into a stdlib PNG with a 1-based `legend`; `ScreenParser` composes capture (via `drivers.screen`), OCR (when tesseract is installed) and icons, gated behind `SAVVY_LIVE=1` or `--live`, reporting OCR failures in `ocr_error` and degrading to icons only. Docs: `docs/screen-parsing.md`. Tests: `tests/test_screen_parse.py`.
- **Extension bridge live path (`savvy.browser_extension.ExtensionCdpTransport`, `savvy bridge`).** `ExtensionCdpTransport` subclasses the CDP transport and reroutes `send_cdp` through the MV3 extension bridge, so `DomDriver`'s snapshot/click/fill/press/navigate and the rest of the CDP vocabulary work on the user's logged-in browser tab; extension errors and dropped sockets become `CdpError` naming the method. `savvy bridge status|snapshot|navigate|fill|click|press [--live] [--json]` listens on `ws://127.0.0.1:9223` (`--wait` for the extension, `--timeout` per command), dry-run until `--live`, and snapshots before ref actions. Docs: `docs/extension-bridge.md`. Tests: `tests/test_bridge_live.py`.
- **Attach to a running Chrome over CDP (`savvy.cdp_live`, `savvy cdp`).** `read_version`/`list_pages` read `/json/version` and `/json/list` (stdlib urllib, proxies disabled); `CdpSession` attaches to an existing page target — including a real logged-in profile — and exposes `snapshot`, `navigate`, `fill`, `click` and `press` through the stdlib CDP transport and `DomDriver`. Gated behind `SAVVY_LIVE=1` / `--live`; fail closed with `CdpLiveError` naming the step. `DomDriver.navigate(url)` is now public. Docs: `docs/cdp-attach.md`. Tests: `tests/test_cdp_live.py`.
- **Live accessibility-tree perception across UIA, AX and AT-SPI (`savvy.a11y_live`, `savvy a11y`).** `LiveA11y` reads the real OS accessibility tree on Linux (`LiveAtspiTransport` -> `scripts/atspi_smoke.py --live`), macOS (`LiveAxTransport` -> `scripts/ax_smoke.py --live`) and Windows (`uia.dump_tree`) and exposes `elements()`, `rows()` (the `Observer` channel schema) and a digest-only `summary()` (sample only via `include_sample=True`); every backend requires `SAVVY_LIVE=1` unless called behind `--live`, and a failed or unparsable dump raises `LiveA11yError` / `AtspiLiveError` / `AxLiveError` with the cause. `savvy a11y [--live] [--json]` CLI. Docs: `docs/a11y-live.md`. Tests: `tests/test_a11y_live.py`.
- **Offline grounding evaluation harness (`savvy.grounding_eval`, `savvy grounding-eval`).** Deterministic stdlib scoring of labelled `{instruction, image_size, bbox}` datasets: candidate click points parsed from model replies like `scripts/rescore_screenspot.py` (JSON `{"x","y"}` objects then number pairs; auto or explicit `0-1` / `0-1000` / pixel spaces), strict (first candidate) and lenient (any candidate) hit rules, `xyxy`/`xywh` bbox modes, per-row hits, overall and per-platform accuracy, `parse_failures`, bad rows skipped with reasons or failed closed, and a configurable threshold gate (default 0.55) that reports it is a local yardstick and never claims the ScreenSpot-Pro criterion is met on real data. A separate `--screenspot-pro` path reads saved ScreenSpot-Pro-schema JSON/JSONL files (aliases documented). Synthetic fixture under `tests/fixtures/grounding/`. Docs: `docs/grounding-eval.md`. Tests: `tests/test_grounding_eval.py`.
- **Cross-platform live screen capture (`savvy.drivers.screen`, `savvy capture`).** `capture_with`/`capture_live` capture the full screen as a gray frame on Linux (ImageMagick `import`, `grim`, `scrot`, `gnome-screenshot` in order), macOS (`screencapture` BMP) and Windows (PowerShell driver), with stdlib PNG and BMP decoders, argv-only commands and a required `SAVVY_LIVE=1` gate (`gate=False` for callers already behind `--live`); every tool failure is named and the first working candidate wins. `Observer`'s default capture now dispatches by platform, `savvy live-gate` adds a `perceive_screen` check that fails on a wrong-size or flat frame, and `savvy capture` is dry-run until `--live`. Docs: `docs/screen-capture.md`. Tests: `tests/test_screen_live.py`.
- **Bounded worker pool with a priority queue (`savvy.worker_pool`, `savvy pool`).** `WorkerPool` runs jobs on a capped number of threads with a min-heap priority queue (FIFO ties), bounded queue, duplicate/closed/overflow refusals, capped retries, queued-job cancel and graceful shutdown; with no runner jobs complete as `planned` (dry-run). Every finished job appends a hash-only `worker.job` receipt (job-id digest, priority, status, attempts, duration, error digest; never the job id or payload). `plan_jobs` and `savvy pool plan --jobs FILE` validate a JSONL queue and print the deterministic dispatch plan. Docs: `docs/worker-pool.md`. Tests: `tests/test_worker_pool.py`.
- **Session recording (timeline + frames) (`savvy.recording`, `savvy record`).** `SessionRecorder` collects frames (PNG/JPEG/GIF/WebP sniffed by magic bytes, content-addressed at `frames/<sha256>.<ext>`, bounded by count and size) and privacy-redacted step records into one hash-chained timeline, exports `manifest.json` + `timeline.jsonl`, and appends a hash-only `recording.closed` receipt (manifest digest, counts, duration). `verify_recording` recomputes every entry link, the head and every frame digest offline (fail closed). `render_video` muxes the frames to MP4 through `ffmpeg` with an injected runner and a missing tool fails closed. `savvy record verify|video` CLI. Docs: `docs/session-recording.md`. Tests: `tests/test_recording.py`.
- **Clipboard and notification actions (`savvy.clipboard_actions`, `savvy clipboard`).** Gate-routed `read_text` (clipboard text redacted through `savvy.privacy` before returning), `write_text` (classified as typing: credential text blocked, `CONFIRM` needs an approval id) and `notify` (bounded title/body, control characters stripped, urgency validated) with an injectable `ClipboardBackend` seam, an argv/no-shell `OsClipboardBackend` for Linux (`xclip`/`xsel`/`wl-copy`, `notify-send`), macOS (`pbcopy`/`pbpaste`, `osascript`) and Windows (`Get-Clipboard`/`Set-Clipboard`, WinRT toast) that only runs with `SAVVY_LIVE=1` or `--live`, dry-run by default, and hash-only `clipboard.action` receipts (SHA-256, length, redaction labels; never raw text). Docs: `docs/clipboard-actions.md`. Tests: `tests/test_clipboard_actions.py`.
- **Policy-rendered overlay and timed confirm** (`savvy.overlay`):
  `OverlayHud.set_verdict` renders the exact pending action
  with its gate verdict (`ALLOW` / `REQUIRE_APPROVAL` / `DENY`,
  `#policy-verdict`), and `request_approval(..., verdict=, timeout_s=)` opens a
  bounded human window (max 600 s) shown on the HUD. A no-answer or late answer
  resolves as a fail-closed timeout deny with an `overlay.approval` receipt
  (`source=timeout`, `granted=false`, reason `approval window expired`);
  `wait_for_decision` blocks for the answer and `expire_pending` sweeps elapsed
  prompts. `NativeLoop` renders the verdict beside the stream path and runs the
  timed confirm for every `CONFIRM` action when an overlay is configured (grant
  applies to that step only; overlay errors fall back to the gate's
  `needs_approval` stop). Tests: `tests/test_overlay.py`,
  `tests/test_native_loop.py`.
- **OSWorld-class task harness (`savvy.osworld`, `savvy osworld`).** OSWorld task loader (`task.json`, JSON/JSONL list or `domain/task/task.json` tree, fail-closed validation), an injectable reset/evaluate/execute `OsworldProvider` seam, and a driver that resets the task snapshot, runs an injectable agent loop through `savvy.gate.classify` (BLOCK skipped and counted, CONFIRM requires `approve`), evaluates, and writes the OSWorld layout (`traj.jsonl`, `result.txt`, `savvy_summary.json`) so `failure_classifier` classifies failures; `run_suite` scores in total/domains with a per-task baseline and `check_baseline` regression gate, and each task appends a hash-only `osworld.task` receipt. `savvy osworld list|classify` CLI. No VM launch or network call. Docs: `docs/osworld-harness.md`. Tests: `tests/test_osworld.py`.
- **Signed audit bundle export, SIEM records and opt-in metrics (`savvy.audit_export`, `savvy audit`).** `savvy audit export` verifies the hash-chained receipt log and writes a signed `savvy.audit.bundle.v1` bundle (records, count, chain head, per-kind counts, record-list digest; Ed25519 over a domain-separated canonical JCS preimage, key id from the public key); `savvy audit verify` is offline and fail-closed (tampered record, broken link, wrong digest, wrong key or missing public key). `--format jsonl|cef` emits ECS-shaped SIEM events or Common Event Format lines; `savvy audit metrics` renders opt-in Prometheus text (`savvy_receipts_total`, `savvy_receipts_by_kind`, `savvy_receipts_chain_ok`) or a JSON snapshot. The signing seed and public key come from environment variables, never argv. Docs: `docs/audit-export.md`. Tests: `tests/test_audit_export.py`.
- **Accessibility invoke and set-value actions (`savvy.a11y_actions`).** `A11yActionSession` adds actuation beside the observe-only a11y adapters: `invoke` (click-classified) and `set_value` (type-classified with the value text) resolve a node by ref or exact name, route through `savvy.gate.classify` (BLOCK refuses, CONFIRM returns `needs_approval` without an approval id), dispatch through an injectable `A11yActuationDriver` (dry-run `planned` when absent; `driver_error` on raise), and verify by re-observing the tree (`set_value` matches the node value; `invoke` needs a tree change or a caller predicate). Hash-only `a11y.action` receipts (kind, ref, status, reason, verified, `value_sha256`). Docs: `docs/a11y-actions.md`. Tests: `tests/test_a11y_actions.py`.
- **`savvy totp code|verify` CLI (`savvy.totp_cli`).** Generates and verifies RFC 6238 one-time codes from a `0600` JSON handle -> base32 secret store (`--secrets-file` / `$SAVVY_TOTP_SECRETS_FILE`, default `$SAVVY_HOME/totp.json`), with `--json`, typed fail-closed errors for missing, insecure or malformed stores, and no secret ever printed. Docs: `docs/totp.md`. Tests: `tests/test_totp_cli.py`.
- **Signed webhook triggers (`savvy.webhooks`, `savvy webhook`).** HMAC-SHA256 deliveries over `timestamp.length-prefixed-event-id.type.body` with `v1=` signatures (rotation via multiple values), a +/-300 s replay window, a durable 0600 idempotency store that claims ids before dispatch (duplicates raise `webhook_replayed`), bounded JSON bodies and event labels, hash-only `webhook.delivery` receipts, caller-supplied dispatch (dry-run by default), a loopback-only `POST /webhook` stdlib server with typed status codes, and `savvy webhook sign|verify|serve` CLI. Docs: `docs/webhooks.md`. Tests: `tests/test_webhooks.py`.
- **Operator view mounted on the task HTTP server (`savvy.task_http`).** `TaskServer` mounts an `OperatorView` behind the existing loopback binding and bearer-token auth: `GET /task/operator/status|events|stream` (SSE `operator.frame` with cursor expiry) and `POST /task/operator/frame|acquire|heartbeat|release|inject`. Inject is gate-classified, and a confirmation consumes a single-use token through `TaskService.consume_approval` (`ApprovalAuthority`), returning `approval_denied` on unknown, mismatched or reused ids. `TaskHttpClient` gains matching operator methods. Docs: `docs/task-api.md`. Tests: `tests/test_task_operator.py`.
- **Live OS display and window probe behind `SAVVY_LIVE=1` (`savvy.live_probe`).** `detect_topology()` and `WindowManager(topology)` fall back to real OS probes only when `SAVVY_LIVE=1` is set: `xrandr --query` / `wmctrl -lpGx` on Linux, PowerShell 5.1 (`System.Windows.Forms.Screen` and `user32` window rectangles) on Windows, and CoreGraphics / System Events on macOS. Commands run as argv lists with `shell=False`, a missing tool or malformed output fails closed (`TopologyError` / `WindowProviderError`), and every parser takes an injected runner. Docs: `docs/display-topology.md`, `docs/window-targeting.md`. Tests: `tests/test_live_probe.py`.
- **Live browser acceptance gate (`savvy.live_browser`, `savvy live-browser`).** Real Chrome via the stdlib CDP transport + `DomDriver` behind the live gate: loopback fixture page, launch, DOM perception, fill and click whose state change must read back as `clicked:ada`, and cleanup, as `live_gate` steps in the same hash-chained receipt log; ephemeral or persistent (`--profile`) Chrome profile; dry-run by default and fail-closed on a missing browser, error, missing readback or broken chain. `savvy live-gate --browser` appends the browser checks. Docs: `docs/live-browser.md`. Tests: `tests/test_live_browser.py`.
- **Gate-routed window targeting (`savvy.window_manager`).** `WindowManager` lists windows by display (validated provider rows, focused first), resolves targets by id, exact title or unique substring, and routes focus/move/resize/minimize through the safety gate: block raises, confirmation without an approval id returns `needs_approval`, no dispatcher returns a `planned` dry run, and a supplied dispatcher executes with refusals on error. Every attempt writes a hash-only `window.action` receipt (window/title digests, integer geometry) and geometry clamps to the target display. Docs: `docs/window-targeting.md`. Tests: `tests/test_window_manager.py`.
- **Multi-monitor display topology (`savvy.display_topology`).** Validated display set (unique ids, one primary, no overlaps, DPI scale with physical/logical roundtrip, point/rect lookup, clamping and cross-display translation) from `SAVVY_DISPLAYS` JSON or an injected probe; invalid or missing geometry fails closed. Docs: `docs/display-topology.md`. Tests: `tests/test_display_topology.py`.
- **Live operator view and takeover lease (`savvy.operator_view`).** Cursor-based bounded frame ring from an injected capture callable with `events`/`sse` paging (expired cursors fail closed), and a single-holder takeover lease with TTL, heartbeat, on_acquire/on_release hooks to pause and resume an agent, gate-classified manual `inject` (dry-run plan by default, optional dispatcher), and hash-only `operator.*` receipts (digests and lengths, never pixels, action text or lease id). Docs: `docs/operator-view.md`. Tests: `tests/test_operator_view.py`.
- **TOTP one-time code provider (`savvy.totp`).** RFC 6238 / RFC 4226 codes from base32 secrets (SHA-1/256/512, 6-8 digits, 30 s period), constant-time `verify` with +/- skew, redacted `OneTimeCode` repr, and `{{totp:handle}}` placeholder resolution at the dispatch boundary mirroring the static vault syntax. Docs: `docs/totp.md`. Tests: `tests/test_totp.py`.
- **Live acceptance gate (`savvy.live_gate`, `savvy live-gate`).** One receipted verdict on the live path: `savvy live-gate --live` runs the OS preflight, the live AT-SPI perception of a GTK fixture, a real `xdotool`/`ydotool` click and typing whose state change is read back through AT-SPI, and verifies the hash-chained receipts; on Windows and macOS it runs the UIA/SendInput/Chrome and AX/keystroke acceptance scripts behind the gate. Dry-run by default; fail-closed on a raising probe, a missing tool or no readback. The three acceptance workflows invoke the gate and run as pull-request checks. Docs: `docs/live-gate.md`. Tests: `tests/test_live_gate.py`.
- **Disposable isolated desktop seat (`savvy.desktop_seat`, `savvy desktop-seat`).** Builds a throwaway container desktop from `docker/desktop/Dockerfile` (Xvfb + D-Bus + AT-SPI + GTK + `xdotool`), runs the live acceptance gate inside it and destroys the seat again as a receipted `build -> create -> run -> destroy` lifecycle (hash-chained `desktop_seat.stage` records, output digests only). Network-less (`--network none`), `--cap-drop ALL`, `no-new-privileges`, per-seat name, own Xvfb display; dry-run by default and fail-closed on any failed stage or broken receipt chain. Docs: `docs/desktop-seat.md`. Tests: `tests/test_desktop_seat.py`.
- **Continuous perception stream** (`savvy.perception_stream`): one background
  `LoopbackFrameSource` polls the focused window (default 4 fps, 1 fps floor),
  diffs frames with the perception block rule and emits only change-gated
  events; bursts coalesce (newest pending wins), a bounded ring keeps the last
  frames and step records, and `AudioTokens` merges bounded text-only voice
  transcripts into the prompt (no raw audio retained). `NativeLoop` accepts
  `perception_stream=` / `audio_tokens=` / `overlay=`, plans from the latest
  event instead of screenshot-per-step, receipts each event by frame digest
  (never pixels), and fails closed on a stale stream (`stream.stale` receipt,
  `STREAM_STALE` overlay verdict). Screenshot observation remains the fallback
  when no stream is configured. Tests: `tests/test_perception_stream.py`.
- **Per-OS permission preflight (`savvy.preflight`, `savvy preflight`).** Injectable-probe readiness checks for Windows, macOS and Linux: Accessibility trust and Screen Recording on macOS, display session + AT-SPI/DBus bus + `xdotool`/`ydotool` on Linux, interactive session + profile + PowerShell capture path on Windows. Typed `pass`/`warn`/`fail` checks with fixes, `ready` true only when nothing failed, JSON output. Docs: `docs/preflight.md`. Tests: `tests/test_preflight.py`.
- **Durable recurring schedules (`savvy.scheduler`, `savvy schedule`).** Five-field UTC cron parser (lists, ranges, steps, month/weekday names, Vixie day-field OR), fail-closed validation, atomic `0600` schedule store, dry-run-by-default `tick` that only executes through a caller-supplied runner, hash-chained `schedule.fire` receipts (instruction hash + length, never text), and `savvy schedule add|list|remove|tick` CLI. Docs: `docs/schedule.md`. Tests: `tests/test_scheduler.py`.
- **Perception and action wire schema behind the gate** (`savvy.protocol`):
  versioned `savvy.perception.v1` payloads (frame metadata only, element table
  with refs/bounds/source/interactable, channels, judge flags, secret
  redaction) and `savvy.action.v1` actions (element-ref or normalized-point
  targets, per-kind text/keys/direction/amount, observation-id staleness
  check). `bind_action` maps each action to the gate, classifies it and applies
  the actuation-mode allowlist; malformed, unknown or stale payloads fail
  closed to `BLOCK`. `bind_batch` validates a whole batch before any step runs.
  Docs: `docs/computer-use/PROTOCOL.md`. Tests: `tests/test_protocol.py`.
- **Windows live acceptance path** (`scripts/windows_uia_acceptance.py`,
  `scripts/windows_uia_fixture.ps1`, `scripts/uia_smoke.py`,
  `scripts/windows_browser_acceptance.py`, `.github/workflows/acceptance-windows.yml`):
  a WinForms fixture observed through the live Windows UI Automation tree (`savvy.drivers.uia`),
  a real SendInput click verified by a second UIA read, a real Chrome fixture page worked
  through `CdpTransport` + `DomDriver`, and the platform test matrix in `docs/testing.md`.
- **InstaBox offload integration (`savvy.instabox`, `savvy instabox`, `sandbox/instabox` plug).** Clean-room client for the InstaBox REST API (`https://api.instabox.sh`, `X-API-Key` auth): list/get/create machines, run a command (`cmd` or `argv`), suspend/resume/stop/start, delete (`X-Confirm-Delete`), usage, operations. Injectable transport (`UrllibInstaboxTransport`, redirects refused so the key never leaves the origin, per-request read deadline for long execs), typed fail-closed errors, gate-first `InstaboxPlug` (dry-run default, approval for mutating operations, command classified by the gate, non-2xx never reported as executed, bounded `wait_ready`, hash-only receipts) and `savvy instabox machines|get|usage|create|exec|suspend|resume|stop|start|delete|offload` CLI (`offload` uses the create `machineId`, starts/resumes and waits for `running` before exec). Docs: `docs/instabox.md`. Tests: `tests/test_instabox.py`.
- **Precondition and state checks in the native loop** (`savvy.preconditions`,
  `PreconditionChecker`): `empty_type`, `disabled_target`, `type_without_focus`,
  `repeat_noop` and `repeat_action` checks run before dispatch, block with a
  model hint and a `native.precondition_blocked` receipt, and are bounded by
  `max_reflections` (terminal status `precondition_blocked`). `NativeLoop`
  gains `preconditions=` / `precondition_checker=`, `StepRecord.precondition`
  and `RunResult.precondition_blocks`; `savvy run` gains `--no-preconditions`.
- **Live-GUI failure classifier** (`savvy.failure_classifier`): classifies
  local GUI benchmark records and OSWorld task directories into `setup_error`,
  `gate_refusal`, `ui_state_precondition`, `parse_failure`, `premature_done`,
  `max_steps` and `grounding`, with auditable signal counts.
- **Config-swappable grounder model**: `SAVVY_GROUNDER_MODEL` and `--model`
  resolve the grounder (`indeed-ui-8b` default, `qwen3-vl-4b` laptop fallback,
  sentinels `default`/`8b`/`laptop`/`laptop-fallback`/`fallback`/`4b`),
  `savvy models default` prints the resolved model and source, and
  `SavvyConfig.grounder_model` exposes the setting to library callers.

### Fixed
- **MCP server fails closed on malformed action arguments.** A non-object or `kind`-less `action` argument is now rejected with JSON-RPC `-32602` by both the Python server and the Rust core instead of coercing to an empty click (so `savvy_policy_check` no longer returns Allow for an empty click and `savvy_act` no longer mints a ticket for it), the action schemas declare `kind` as a required string with optional `text`/`target` strings, and JSON-RPC notifications (`notifications/*`) no longer get a reply line. Tests: `tests/test_mcp_server.py`, `rust/tests/mcp_tools.rs`. (#168)
- **Voice provider ids accepted and the voice demo works off Windows.** `open_session`/`run_duplex` resolve a provider id string (or `None`) instead of failing with `AttributeError` on `.local`; `scripts/voice_demo.py` gains `--out-dir` and a `--stt whisper-cpp` choice wired to `WhisperCppSTT` with eager binary/model checks; `play()` falls back to `paplay`/`aplay`/`afplay` and states plainly when the host has no audio output instead of a `winsound` `ImportError`. Tests: `tests/test_voice_demo.py`, `tests/test_voice_duplex.py`. (#167)
- **Browser frame scope fails closed on detach and navigation.** A detached active iframe no longer silently falls back to the top document: `requireScope()`/`scope()` raise `frame_detached`, `exitFrame` prunes detached frames so one top reset restores scope, ref-based `resolve()` calls `requireScope()` so a stale snapshot fails closed instead of computing top-page coordinates, and `navigate` clears the in-page frame stack so DOM and a11y snapshots cannot disagree about scope. Tests: `tests/test_browser_cdp.py`. (#166)
- **Duplex barge-in no longer mutes the next reply.** Barge-in matches whole-word phrases at the start of partial and final transcripts (`stopwatch` no longer fires and a final-only `stop` interrupts), audio from the interrupted turn is dropped while untagged or new-turn audio plays, turn-ack events clear the drain, and `_speaking` resets on final/done/closed so a silent agent never triggers phantom barge-ins. Tests: `tests/test_voice_duplex.py`, `tests/test_voice_confirm_duplex.py`. (#165)
- **Spoken and typed approvals gate `CONFIRM` actions in `DuplexShell`.** Wiring `SpokenApprover` as `DuplexShell(approval=...)` speaks the prompt and honours the spoken answer instead of defaulting a missing `.granted` attribute to true; a failed, denied, unknown or unavailable approver fails closed in `DuplexShell`, `BrowserExecutor` and the phone executors through the shared `savvy.approval_gate` resolver. The default shell keeps an unapproved `CONFIRM` pending until `approve()`/`deny()` or a typed yes/no, the confirmation reply is never reinterpreted as a new command, hesitation and clarification phrases do not grant, and long prompts keep the distinguishing tail. Tests: `tests/test_voice_confirm_duplex.py`. (#164)
- **Live-CI verification fails closed on empty and failed platform bundles.** `savvy.live_ci` now requires at least one passing non-`receipts` live-gate check in every report and reads each platform's `live-ci-bundle.json`, failing the platform when the wrapper/gate exited non-zero or its receipts did not verify. Tests: `tests/test_live_ci.py`.
- **`savvy live-gate --live` short-circuits after a failed preflight.** When the preflight check fails (for example `no_display_session`), the remaining perception, click and type probes are recorded as `skipped_after_failure` instead of each burning the 25 s wait (77 s -> 0.2 s); the cleanup step still runs. Tests: `tests/test_live_gate.py`.
- **`savvy task` subcommands accept `--json`.** `start|status|pause|resume|stop|inject|respond|events|screenshots|serve` now accept the `--json` flag every other verb already took (output was and remains JSON); `action` and `approve` keep their `--json <payload>` value option. Tests: `tests/test_task_cli.py`.
- **macOS AX acceptance runner pool and walk budget**: `.github/workflows/acceptance-macos.yml`
  now runs on the `macos-15-intel` hosted pool by default. The arm64 pool (`macos-latest`)
  failed to acquire a runner on three consecutive runs on 28 Dec (`job was not acquired by
  Runner of type hosted`); `workflow_dispatch` accepts `runner: macos-15` to target the arm64
  pool. `scripts/macos_ax_acceptance.sh` also caps the TextEdit walk at `--depth 4 --max-nodes
  200` (overridable with `SAVVY_AX_DEPTH`/`SAVVY_AX_NODES`), since the default depth-8 /
  800-node walk exceeded 180 s on the Intel runner while depth 4 still yields all 22 elements;
  the capped walk passed on the Intel runner in 1m35s (run 52662934421).

## [0.2.1] - 2026-12-28

### Added
- **TwinSight folded in as `savvy-twinsight` (`packages/savvy-twinsight/`).** Counterfactual
  paired-render UI evaluation engine with the `twinsight` CLI, the `savvy evaluate-pair`
  facade, per-file SHA-256 dataset manifest, integer-only `EVALUATION_VERDICT` emitter, and a
  Savvy CI regression gate (37 synthetic checks, 28 live replay checks, negative fixture).
  Tests: `tests/test_evaluate_pair.py` and `packages/savvy-twinsight/tests/`.
- **Native VLM action protocol and governed multi-step loop** (`savvy.native_loop`,
  `savvy run`): full native action-space parity with `pyautogui` interop, model profiles
  (`indeed-ui-8b` default 8B grounder, `qwen3-vl-4b` laptop fallback, expanded UI-TARS
  profiles), adaptive two-pass zoom and click verifier, Best-of-N inference-time scaling, SDK
  parity (status enum, events, abort, timing, operator adapter), task completion verification,
  trajectory export/import, and memory recall and write-back.
- **Live multi-step GUI task benchmark** (`benchmarks/gui_tasks/`): 40 deterministic tasks
  across four local web apps, plus the 3-step state-aware GUI agent loop (`--loop state`,
  default) with DOM-probe preconditions, no-op click recovery and target overlay HUD.
- **Approval-over-MCP** (`savvy.mcp_approval`, `savvy_approval` tool) with action-hash
  binding, and approval state in the Rust core.
- **Computer-use task surface**: durable task/approval persistence, task API and CLI verbs,
  actuator-backed task adapter, browser executor plug with accessibility-tree fast path,
  content-addressed artifacts, `CdpTransport` page actions, multi-target parallel sessions,
  deterministic instruction-match verifier, local/offline profile (`savvy local`), code-mode
  runtime surface (`savvy code`), and evidence-gated completion verification.
- **Platform and integration**: cross-platform accessibility adapter layer and conformance
  suite, NOCA-compatible controllers and trace import, phone executor plugs (Android ADB, iOS
  WDA), code dictation, deterministic prompt-injection and bot-block judge, offline voice
  loop, benchmark harness, desktop executor plug, stdlib-only overlay/HUD, signed receipt v1
  (RFC 8785 JCS + Ed25519), anchor hook, deterministic replay engine and 50-trace golden
  corpus, and the optional blood-browser backend launcher.
- **Supply chain**: offline licence/SBOM audit gate, CycloneDX SBOM, `NOTICE` attributions,
  offline license/linkage scan, and the org drift-gate workflow.
- **Docs and paper**: README finalized from the 23 Dec content pack with the refreshed
  banner; paper PDF/HTML refreshed (Figures 1-5, Zenodo DOI 10.5281/zenodo.25416440,
  role-based approval wording, superseded audit snapshots unpublished).

### Changed
- **Gate tuning from the 150-task OSWorld-Verified Gate ON/OFF matrix**: `sudo` is a confirm
  surface (destructive commands under `sudo` stay hard-blocked), key-name presses (`delete`,
  `ctrl delete`) are write/allow, `chrome://settings` is allowed while other `chrome://`
  hosts stay blocked, and benign `find -exec` clauses confirm while `find -delete` and
  destructive `-exec` stay hard-blocked.
- **GitHub Actions pinned to commit SHAs**; `publish-pypi.yml` moves
  `actions/download-artifact` off the vulnerable v4 commit and checks the version is not
  already on PyPI before uploading.
- macOS AX acceptance and Linux AT-SPI acceptance made robust on hosted runners; Windows CI
  teardown and browser-extension test determinism fixes.

### Fixed
- Windows durable task store no longer leaks SQLite file handles; remaining Windows Python
  matrix failures cleared.
- Browser executor and extension tests no longer race their fake peers under CPU contention.

### Security
- Fail-closed egress domain guard (`savvy.egress`) wired into browser navigation; signed
  action receipts (`savvy.action_receipts`); secret vault indirection and redaction;
  before-click identity gate and mandatory write read-back; gate hardening (S8) with a
  146-case red-team corpus; embodied robot actions classified as write with unknown embodied
  verbs failing closed; opt-in OS input adapters (`savvy.input_adapters`); reconciliation WAL
  dispatch.

## [Unreleased] - 2026-12-20

### Added
- **Autonomous auto-merge rail (SANC-425).** `.github/workflows/ci-fast.yml` is the blocking pull-request gate (`lint`, `unit`, `drift`, `secret-scan`, `review-guard`; target under five minutes) and `.github/workflows/ci-heavy.yml` replaces `ci.yml` as the post-merge heavy suite (Python on Ubuntu/Windows/macOS, TwinSight, counterfactual gate, release dry-run) with an `open-regression-issue` job that files a P0 `post-merge-regression` issue on failure. `.github/workflows/auto-merge.yml` runs `scripts/auto-merge-guard.mjs` (founder-gate paths, version bumps, blast radius over 15 files or 800 LOC, declared-scope and tests-added checks), applies `risk:*`/`founder-gate` labels, enables `gh pr merge --auto --squash --delete-branch` when `ci-fast` and the `river-review` status pass, and bounces failures with the exact log tail (max 3 attempts, then `needs-human`). `scripts/secret-scan.mjs` scans added diff lines; `scripts/setup-auto-merge.sh` is the idempotent repo setup; `scripts/post-merge-heavy.sh` triggers the heavy suite or an InstaBox run; `docs/auto-merge.md` documents the rail; `.github/CODEOWNERS` lists founder-gate paths only.
- **TwinSight folded in as `savvy-twinsight` (`packages/savvy-twinsight/`).** Counterfactual paired-render UI evaluation engine with the `twinsight` CLI preserved and a new `savvy evaluate-pair` facade that scores one pair and emits bounded evidence; per-file SHA-256 dataset manifest and `twinsight verify-manifest`; integer-only `EVALUATION_VERDICT` emitter for Lokahi's witness adapter; `uv.lock` and a digest-pinned Playwright base image. Savvy CI gains a `twinsight` job (Python 3.11 + 3.12 matrix, unit tests, manifest verification, Harbor pilot checks) and a `gate` job running the 37 synthetic checks, the 28 live replay checks and a committed negative fixture that must exit 1. The Python 3.11 f-string failure in `gate.py` is fixed; `certify.PRODUCT` is `savvy-twinsight`; `cryptography` is declared in the `sign` extra; the local credential-store fallback and the committed demo audit key are removed; README/SUBMISSION/ENTERPRISE_READINESS claim drift is reconciled. Tests: `tests/test_evaluate_pair.py` and `packages/savvy-twinsight/tests/` (275 passing, 6 browser-dependent skips without a browser).

### Changed
- **Original Savvy banner restored.** `docs/assets/savvy-banner.png` and the README alt text return to the pre-27-December versions; the parchment-style refresh from #45 is reverted.
- **Gate tuning from the 150-task OSWorld-Verified Gate ON/OFF matrix: four false-refusal rules narrowed without opening a bypass.** `sudo` is now a confirm surface (privilege escalation a human can approve) instead of a hard block, while destructive commands under `sudo` (`sudo rm -rf /`, `sudo -u root rm -rf /`, `sudo -H rm -rf /`, `sudo -Hu root rm -rf /`, `sudo shutdown now`, `sudo bash -c ...`, `sudo find ... -delete`) stay hard-blocked via wrapper-aware shell parsing that also handles value-taking wrapper flags (`env -u`, `nice -n`, `xargs -I`, `timeout`), nested wrappers, `env -S` split strings and case-sensitive sudo short flags (`sudo -H` does not consume the command). `find -exec`/`-execdir`/`-ok`/`-okdir` clauses whose executed command is benign (`find ... -exec ls -ld {} \;`) now require confirmation instead of hard-blocking; `find -delete`, destructive `-exec` commands, multiple clauses, quoted `';'` terminators, wrappers and shell interpreters stay hard-blocked. Key-press actions (`press`, `key`, `hold`, `release`) whose text is only key names (`delete`, `ctrl delete`) are write/allow rather than confirm surfaces, while prose labels (`delete file`) still confirm. The domain guard allows the browser's own `chrome://settings` page (host `settings`, no port, no `..` path segments) and keeps every other `chrome://` URL blocked. Mirrored in the Rust gate with shared cross-core fixture rows; tests in `tests/test_gate_hardening.py`, `tests/test_adversarial_gate.py`, `tests/test_gate_embodied.py`, `tests/fixtures/gate_embodied.tsv`, `rust/src/gate.rs`; golden traces 018/019/046 updated for the new `sudo rm -rf /` block reason.

### Fixed
- **macOS AX acceptance no longer hangs on TextEdit's first launch.** `scripts/macos_ax_acceptance.sh` suppresses TextEdit state restore, opens the fixture through LaunchServices (`open -a TextEdit`) instead of a blocking `make new document` AppleEvent, polls for the document window with a bounded timeout, and keeps the AppleEvent as a `with timeout` fallback; cleanup bounds the quit AppleEvent and falls back to `pkill -x TextEdit`. `.github/workflows/acceptance-macos.yml` now runs on pull requests touching the AX script, smoke script, AX driver or workflow, and cancels superseded runs per ref. Verified on the hosted macOS runner (run 52183928498, 1m36s).

### Added
- **Drift gate workflow.** `.github/workflows/drift-gate.yml` calls the org-wide reusable gate (`Dirgha-AI/.github/.github/workflows/drift-gate.yml`, pinned to a commit SHA) on every pull request and push to `main`; it fails on version, manifest, naming and doc drift for this repository.

### Security
- **Embodied (robot) actions are classified as physical actuations, not pointer verbs.** The gate now recognises the namespaced kinds `embodied.move`, `embodied.grasp`, `embodied.place`, `embodied.release`, `embodied.hold` and `embodied.stop` as `write` / `ALLOW` (hard rules, credential checks, the domain guard and confirm surfaces still run first), and any other `embodied.*` verb fails closed with `fail-closed: unsupported embodied action kind`. Bare `move` stays the non-mutating pointer/overlay verb and bare `hold`/`release` stay mouse-button verbs; bare `grasp`/`place`/`stop` remain unsupported and blocked. Embodied actions are refused in `guide` and `background` modes. Mirrored in the Rust gate with a shared cross-core fixture. Tests: `tests/test_gate_embodied.py`, `rust/tests/gate_embodied.rs`, `tests/fixtures/gate_embodied.tsv`.
- **GitHub Actions pinned to commit SHAs; publish workflow no longer uses the vulnerable download-artifact commit.** Every `uses:` in `.github/workflows/*.yml` is pinned to a full 40-hex commit SHA (14 references across `ci.yml`, `acceptance-linux.yml` and `acceptance-macos.yml`), and `publish-pypi.yml` moves `actions/download-artifact` from `d3f86a10` (GHSA-cxww-7g56-2vh6) to v4.2.1 (`95815c38`). Regression test: `tests/test_workflow_pins.py`.

### Added
- Default 8B grounder profile `indeed-ui-8b` (Qwen3-VL-8B backbone, 0-1000
  `point_2d` JSON, vLLM / OpenAI-compatible) paired with adaptive two-pass
  zoom: 70.33% two-pass and 62.00% one-shot on the ScreenSpot-Pro 300 slice.
  `qwen3-vl-4b` stays as the laptop fallback (4B SFT fine-tune: 64.33%
  two-pass, 53.33% one-shot). `default_profile()` / `laptop_fallback_profile()`
  and `DEFAULT_PROFILE_ID` / `LAPTOP_FALLBACK_PROFILE_ID` expose the choice;
  `docs/models.md` has the serving recommendation (ModelScope weights, vLLM
  command, `--zoom`). Tests in `tests/test_model_profiles.py` and
  `tests/test_model_serving.py`.
- Adaptive two-pass zoom and click verifier (`savvy.adaptive_zoom`): a zoom-4
  crop centred on the first-pass point (upscaled to the 4 MP budget) runs only
  on high-resolution screens, small target elements, or a low-confidence /
  unparsed first pass; on write, spend and destructive actions a red marker is
  drawn on the cropped target and the model must answer yes before dispatch,
  and a pass-1/pass-2 disagreement or a non-yes answer fails closed and asks
  the user. `NativeLoop(zoom_policy=...)` and `savvy run --zoom
  [--zoom-factor N] [--frame shot.png]` enable it; every decision appends a
  `native.zoom` receipt and the step trace carries the same record under
  `zoom`. Tests in `tests/test_adaptive_zoom.py` (36); docs in
  `docs/models.md` section 5.
- Live multi-step GUI task benchmark (`benchmarks/gui_tasks/`): 40 deterministic
  tasks across four local web apps (Northwind Mail, Signet Files, Harbor Chat,
  Northwind Settings) served on loopback and driven in Chromium on Xvfb with
  real `xdotool` input; success is scored from server-side state, and every
  proposed action is gated by Lokahi and appended to a hash-chained ledger
  verified in memory and offline. Savvy GRPO vs base Qwen3-VL-4B (Q8_0 GGUF,
  greedy, one run each): 18/40 (45.0%) vs 14/40 (35.0%), +10.0 pp, exact
  McNemar p = 0.219; 248 vs 262 receipts, both ledgers verified. Scripted
  oracle self-test 40/40; tests in `tests/test_gui_task_bench.py` (24); docs
  in `benchmarks/gui_tasks/README.md` and `REPORT.md`.
- 3-step state-aware GUI agent loop (`--loop state`, default) for the live GUI
  task benchmark: last three screenshots + actions in the prompt, DOM-probe
  precondition checks (focused field, disabled buttons, selected rows; focus
  repair / next-empty-field advance / `ctrl+a` replace before typing; disabled
  targets blocked with a named reason), no-op click recovery (screen hash +
  pixel diff, repeat-click block, recovery hint) and an amber target overlay
  HUD (circle + `CONFIRM / STOP (Esc×2)` banner) before write/spend/destructive
  steps. Every proposed action and repair click still goes through the Lokahi
  gate and hash-chained ledger. Re-run on the same 40-task pack with the Savvy
  GRPO Q8_0 checkpoint: 35/40 (87.5%) vs 18/40 (45.0%) single-action, +42.5 pp,
  17 gained / 0 lost, exact McNemar p = 1.5e-05, 172 receipts, ledger verified;
  11 of the 13 SANC-290 focus/disabled-button failures eliminated. `--loop
  single` reproduces the 27 Dec baseline prompt unchanged. Tests in
  `tests/test_gui_agent_loop.py` (33); docs in `benchmarks/gui_tasks/README.md`
  and `REPORT.md`.
- Optional blood-browser backend (`savvy.browser_blood`): `find_blood_browser()`
  and `launch_blood_browser()` start `blood-browser serve --cdp --port <port>`,
  wait (bounded) for `/json/version`, then create a page target with
  `PUT /json/new?url=about:blank` because `/json/list` is empty until a target
  exists; the returned `BloodBrowserProcess` exposes `.port` for the unchanged
  `CdpTransport(port=proc.port)` and `close()` stops the child. Chromium and
  Playwright stay the default backend; blood-browser is opt-in only. Verified
  live on 26 Dec 2026 against blood-browser 0.1.1 (Linux x86-64; sha256 of the
  decompressed binary
  `6cd83be6e387386ed6bb9106ce8cf79604e10cb27baed76771a5b1b610de897b`, release
  asset `.gz` `0456b8a9be60a4f03fc6be2628e568885d238a7a9d7c631fa8f5a024e8e0bf03`);
  docs in `docs/browser.md`, tests in `tests/test_browser_blood.py`.
- Multi-target parallel sessions (`savvy.multi_session`): registered targets
  with fixed kinds, all-or-nothing plan validation before any dispatch, bounded
  concurrency that is refused above the bound instead of queued, per-session
  step and deadline budgets, per-target failure isolation, and one hash-chained
  receipt per session carrying target id, status, step count and a fixed reason
  code - never the instruction text. A receipt-append failure halts the
  supervisor rather than letting a run continue unrecorded.
  Closes CU-50 in `docs/computer-use/GAP-MATRIX.md`; tests in
  `tests/test_multi_session.py` (16).
- Deterministic instruction-match verifier (`savvy.instruction_match`): a
  stdlib lexical scorer over fused element labels so a click can be verified
  with no model at all. Fail-closed on a missing element, a blank label, or an
  instruction without content words; refuses an ambiguous field (near-tied
  labels), a better match elsewhere, and a score below the threshold; composes
  with `guarded_click`. Tests in `tests/test_instruction_match.py` (10).
  Closes CU-13.
- Native VLM action protocol and governed multi-step loop
  (`savvy.native_actions`, `savvy.native_loop`, `savvy.model_profiles`): parse
  a `Thought:`/`Action:` reply across the desktop/mobile action space plus
  JSON and `<tool_call>` forms (0-1000, 0-1, box-centre and absolute-pixel
  rules; unknown or out-of-range fails closed); run
  observe -> prompt -> parse -> gate -> act -> receipt -> history with a
  bounded observation/thought window, reflection on refusal or verification
  failure, `call_user` handoff, hybrid `run`/`tool` SDK actions under the same
  gate and receipt chain, and a JSONL trace with credential redaction.
  Dry-run is the default; `savvy run` refuses `--live` without an executor.
  Adds `savvy models list|show`, `savvy run`, `savvy parse`, the opt-in
  `BoundsVerifier` for pixel-only models, and `right_click`/`call_user` gate
  kinds (Python and Rust gate parity). Tests in
  `tests/test_native_actions.py`, `tests/test_native_loop.py`,
  `tests/test_model_profiles.py`, `tests/test_native_cli.py`,
  `tests/test_bounds_verifier.py` (80). Closes CU-51 to CU-58 in
  `docs/computer-use/GAP-MATRIX.md`.
- Full native action-space parity (`savvy.native_actions`): `select` maps to
  `drag`, `keydown`/`hold` to `hold`, `keyup`/`release` to `release`, and
  `press` is a single key (`key`) while `hotkey` stays a chord (`press`);
  `to_pyautogui()` renders any parsed action as pyautogui code for
  OSWorld-style runners (code generation only, never executed) and
  `savvy parse --native --pyautogui --width W --height H` exposes it. Tests in
  `tests/test_native_action_space.py` (22). Closes CU-59.
- Expanded model profiles and serving recipes (`savvy.model_profiles`,
  `savvy models serve`): adds `ui-tars-2b-sft`, `ui-tars-7b-dpo`,
  `ui-tars-72b-dpo` (Apache-2.0, `hf_id` recorded) and the hosted
  `doubao-1.5-ui-tars` (VolcEngine Ark) profile; the closed `ui-tars-2` id
  resolves to `generic` instead of silently to the open 1.5-7B profile;
  `serving_recipe()` / `savvy models serve <model> [--runtime ...]` print
  static vLLM, llama.cpp, HF-endpoint (CUDA_GRAPHS=0, PAYLOAD_LIMIT=8000000,
  65536 input tokens, TGI 3.2.1), VolcEngine Ark and OpenAI-compatible
  recipes, and reject a runtime the profile does not list (exit 2). Tests in
  `tests/test_model_serving.py` (19). Closes CU-60.
- SDK parity for the native loop (`savvy.native_loop`, `savvy run --events`):
  `RunStatus` (`INIT`, `RUNNING`, `END`, `MAX_LOOP`, `CANCELLED`, `ERROR`,
  `NEEDS_APPROVAL`, `USER_INPUT_REQUIRED`, `BLOCKED`) with `RunResult.sdk_status`;
  a redacted JSONL event stream (`run_started`, `step_started`, `observation`,
  `model_reply`, `action`, `reflection`, `error`, `run_finished`) through
  `events_path`, `on_event` and `on_error`; `abort()` / `cancel_event`
  cancellation that stops before the next step or dispatch; per-step and total
  `elapsed_ms`; and `OperatorAdapter` bridging UI-TARS-SDK-style
  `screenshot()`/`execute()` operators to Savvy's observer/executor. Tests in
  `tests/test_native_sdk.py` (16). Closes CU-61.
- Best-of-N inference-time scaling for the native loop (`NativeLoop(best_of_n=N)`,
  `savvy run --best-of-n N`): samples N replies per step and selects one
  deterministically with a lexicographic key (parseable beats unparseable,
  gate ALLOW beats CONFIRM beats BLOCK as the dominant tier, optional
  `sample_scorer` breaks ties within a tier, ties to the earliest sample);
  `samples` (successful replies) and `chosen` (attempt index) recorded on
  steps and events, one `model_reply` event per successful sample, partial
  transport failure tolerated, all samples failing is `model_error`. Tests in
  `tests/test_native_best_of_n.py` (14). Closes CU-62.
- Task completion verification for the native loop (`savvy.task_verify`,
  `NativeLoop(task_verifier=...)`, `savvy run --verify-file/--verify-text`):
  a `finished()` claim is checked by a deterministic verifier
  (`FileExistsVerifier`, `TextContainsVerifier`, `AllOfVerifier`, or any
  callable/object returning `(ok, reason)`); a failed check records
  `task_unverified` with a `native.done_unverified` receipt, reflects and
  retries within `max_reflections`, and ends `task_unverified` with
  `task_verified: False` when the budget is exhausted; a verifier exception
  fails closed; `RunResult.task_verified` is `True`/`False`/`None` and is
  carried in the trace and events. Tests in `tests/test_native_task_verify.py`
  (14). Closes CU-63.
- Trajectory export/import for the native loop (`savvy.native_trajectories`,
  `savvy run --export-trajectories <path>`, `savvy trajectories show <path>`):
  one JSONL file per run with a header row (deterministic `trajectory_id`,
  instruction, model, status, `sdk_status`, `task_verified`, counts) and one
  state-action row per step (observation sha256, thought, parsed action, raw
  action text, status, reason, reflection, receipt hash, `samples`, `chosen`,
  `elapsed_ms`), redacted like the trace; `trajectory_rows()` and
  `export_trajectory()` require a keyword-only `secrets` tuple (the CLI passes
  the loop's vault secrets); `load_trajectory()` validates the header,
  trajectory id, step numbering and step count. Tests in
  `tests/test_native_trajectories.py` (8). Closes CU-64.
- Memory recall and write-back for the native loop (`NativeLoop(memory=...,
  memory_limit=3, memory_write=False)`, `savvy run --memory <path>
  [--memory-write]`): recalled `SessionMemory` notes are redacted and appended
  to the system prompt as `## Relevant prior experience` (whole notes only;
  `memory_recalled` counts the notes actually kept); `memory_limit=0` disables
  recall and a search failure is ignored; a run that ends `done` stores one
  short note through `memory.add` when `memory_write` is on, redacted with the
  same credential-pattern and vault-secret redactor as the trace; a failed
  write never changes the outcome; `memory_recalled` is reported in the result
  and events. Tests in `tests/test_native_memory.py` (16). Closes CU-65.

### Docs
- `docs/computer-use/NATIVE-ACTIONS.md` (protocol, loop, history, reflection,
  receipts/trace, safety posture, CLI) and `docs/models.md` (profiles, serving
  recipes, coordinate conventions); `docs/quickstart.md` and
  `examples/README.md` show `savvy models`, `savvy run` and `savvy parse`.
- `docs/computer-use/GAP-MATRIX.md` reconciled with `main`: CU-44 (egress
  domain guard), CU-45 (secret vault), CU-46 (signed receipts + anchor),
  CU-47 (judge signals) and CU-48 (benchmark packs + CI regression gate) had
  shipped but were still listed as Missing/Partial. Totals now Real 38,
  Partial 11, Missing 1 (CU-49, live VM/device checks).

### Fixed
- Windows closed-port test no longer races the OS SYN-retransmit budget:
  `tests/test_noca_transport.py` used `timeout_s=2` against a closed loopback
  port, but Windows retransmits SYNs for about 2 s before returning
  `WSAECONNREFUSED`, so the test intermittently failed as `NocaTimeout` on
  `windows-latest` (also red on `main`). It now uses the transport's 10 s
  default, keeping the real-socket `NocaUnreachable` assertion deterministic.
- Linux AT-SPI acceptance installs the typelib it imports: the workflow
  installed `python3-gi` and `gir1.2-gtk-3.0` but not `gir1.2-atspi-2.0`, so
  the live walk failed with `Namespace Atspi not available`. Added the package
  to `.github/workflows/acceptance-linux.yml` and the script's Requires note.

- Windows Python teardown for the screenshot 501 test: `ServerTests.
  test_screenshot_verb_unsupported_returns_501` created a second `TaskService`
  (`state2`) without registering `close()` in cleanup, so Windows temp-dir
  removal hit `PermissionError: [WinError 32]` on the open SQLite handle. It
  now calls `self.addCleanup(service.close)` like the suite's shared service.
  `tests/test_task_http.py`.
- Browser executor tests no longer turn CPU contention into a transport
  timeout: `ExecutorTests.make` built `CdpTransport` with a 0.3 s socket
  timeout, so under load `test_live_gate_block_approval_and_mode_fail_closed`
  got `error` instead of `executed` (8 of 80 loaded runs; the reply was late,
  not lost). Functional tests now use a bounded `HANG_GUARD` (10 s) - a
  deadlock guard, not synchronization - while the timeout-honesty test keeps
  its deliberately short timeout against a silent server.
- Remaining Windows CI failures in the Python matrix. `ServerTests`
  (`tests/test_task_http.py`) and `HttpCliTests` (`tests/test_task_cli.py`)
  close their `TaskService` in cleanup, so the SQLite handle no longer keeps
  the temporary directory undeletable (`PermissionError: [WinError 32]`).
  POSIX-only assertions are gated to `os.name == "posix"`: `0600` modes on
  token and database files, rejection of a chmod-loosened token, and the
  symlinked token file - `_read_token_file` deliberately skips the mode check
  on Windows. `ReceiptLog.append` opens with `newline="\n"`, so Windows text
  mode no longer writes CRLF and changes the golden receipt SHA-256.
- Browser-extension tests no longer race their own fake peer: `_http_head`
  read the WebSocket handshake in 4 KiB chunks and silently dropped anything
  after `\r\n\r\n`, so a first frame that arrived in the same read was
  swallowed and the bridge (or the fake) blocked until its timeout - the
  macOS CI failure (`ExtensionTimeout ... waiting for the extension`). It now
  reads byte by byte, the only way to stop exactly at the header terminator on
  a raw socket.
- Live acceptance scripts run again in CI: `scripts/macos_ax_acceptance.sh`
  was committed with CRLF line endings, so `set -euo pipefail` parsed as
  `pipefail\r` and the macOS AX job died on line 14
  (`set: pipefail: invalid option name`); and
  `scripts/linux_atspi_acceptance.sh` re-execs itself through
  `dbus-run-session`, which failed with `EACCES` because the checkout has no
  executable bit on the script. The macOS script is now LF and the Linux
  script re-execs through `bash "$0"` instead of `"$0"`.
- Browser-extension tests are deterministic under load. The fake peers now
  treat a WebSocket close frame as an orderly shutdown instead of parsing its
  payload as JSON (the teardown
  `UnicodeDecodeError('utf-8', b'\x03\xe8', ...)`), `FailureTests` no longer
  runs every reply under a 200 ms deadline - only `test_request_timeout` asks
  for a short one - and every wall-clock bound is the single documented
  `HANG_GUARD` (10 s) deadlock guard instead of 2-5 s per hop. The id-matching
  test queues both events before the matching reply, so it no longer depends
  on a live frame arriving inside a 1 s idle window.

### Added
- Approval-over-MCP (`savvy.mcp_approval`, `savvy_approval` tool): a mutating
  `savvy_act` call over MCP now opens a ticket bound to the canonical action
  hash and reports `approval required: id=... action_hash=... summary=...`
  instead of a dry-run execution. A decision is only accepted for that exact
  hash (a changed action is refused and the ticket stays pending), an approved
  ticket executes exactly once, replays return the recorded outcome instead of
  executing again, a conflicting decision cannot re-label an answered ticket,
  and a ticket past its ttl expires into a deny. A caller-supplied
  `approved: true` boolean grants nothing. Ticket summaries omit typed input
  text and redact secret-looking text, so the prompt and its logs carry no
  secrets. `savvy_act` accepts an optional `wait_ms` so a host answering out
  of band can unblock the call (capped at 60 s, fail closed); the default stays
  non-blocking because a single stdio stream cannot answer its own prompt.
  Tests: `tests/test_mcp_approval.py` (in-memory loopback pair, injected
  clock).
- Approval state in the Rust core (`rust/src/mcp_session.rs`,
  `rust/src/approval_summary.rs`), mirroring the Python reference: tickets keyed
  by the canonical action hash, decisions refused when the hash no longer
  matches (the ticket stays pending so the prompt is not burnt), one execution
  per approved ticket with idempotent replays, `expired` on ttl overrun which is
  a deny, and explicit refusals for unknown ids, unknown verbs, changed actions
  and mismatched hashes. The clock is a parameter on every method, so no test
  depends on wall time; `handle_request_with` takes the session explicitly and
  `handle_request` supplies the per-thread one for the stdio edge. The
  `savvy_approval` tool now answers `request`/`decide`/`status`/`events` on both
  cores with the same key-sorted payloads, and `savvy_act` emits the same
  approval suffix in both. `wait_ms` cannot block in the Rust core - it has one
  stream and no out-of-band channel - so a wait is a "no decision" and therefore
  a refusal to execute. Tests: `rust/tests/mcp_approval.rs`.
- Fail-closed egress domain guard (`savvy.egress`): a per-session allowlist of
  exact hosts plus explicit `*.example.com` subdomain wildcards (a bare `*` is
  rejected at construction), `https` everywhere with `http` allowed to
  loopback only, and a resolved-address check that refuses private,
  loopback, link-local, metadata (`169.254.169.254`) and other non-global
  targets - which is what stops DNS rebinding. Every redirect hop is
  re-validated, DNS failure fails closed, and log lines are redacted to the
  registrable domain. `savvy.gate.classify(..., egress=...)` treats a refused
  host as a hard `BLOCK` and an unlisted host as `CONFIRM` naming the exact
  host; `SafeModeGate`/`SafeModeSession` accept the same guard. Tests:
  `tests/test_egress.py`.
- Egress guard wired into browser navigation (`savvy.egress_navigation`):
  `BrowserExecutor(egress=...)` treats a refused host as a hard `BLOCK` (the
  transport is never called), an unlisted host as `CONFIRM` naming the exact
  host, re-checks at dispatch time to close the DNS-rebinding window, and
  re-validates every redirect hop the transport reports (explicit hop lists,
  relative `Location`, or a final URL that differs from the request). `None`
  keeps the previous executor behaviour exactly. `CdpTransport` and
  `ExtensionBridge` accept the same per-session guard and refuse a blocked URL
  before anything leaves the process. Tests: `tests/test_egress_navigation.py`.
- Signed action receipts (`savvy.action_receipts`): one Ed25519-signed,
  hash-chained record per executed or refused action, reusing the receipt v1
  chain (`ReceiptLogV1`). The payload contract is hashes, fixed reason codes,
  step counts and booleans only - raw action text, URLs and messages are
  rejected, not redacted. Resuming a chain that does not verify against the
  signer's public key is refused at construction, and
  `verify_action_receipts`/`require_action_receipts` fail closed on any
  tamper. `BrowserExecutor(action_receipts=...)` writes one record per step.
  Tests: `tests/test_action_receipts.py`.
- Opt-in real OS input adapters behind `savvy.input_adapters` (`savvy.os_input`):
  Windows `SendInput` via ctypes, macOS `CGEvent` (requires Accessibility trust,
  which is probed), Linux argv-only `ydotool`/`xdotool`. Each adapter declares
  availability from a real probe with a reason when the tool/library is absent,
  raises typed `OsInputError` codes instead of a silent no-op, maps logical
  points to device pixels through injected `DisplayMetrics`, and is reached
  through `dispatch_gated`, which applies the same `gate.classify` block and
  approval path as the actuator. `create_adapter(real=True)` is the only way in;
  the default adapter remains the dry-run fake.
- Reconciliation WAL wired into task dispatch (`savvy.wal_dispatch`): every
  action the actuator task adapter actually dispatches is journaled `in_flight`
  before the call and settled `verified`/`failed`/`uncertain` after, keyed by
  task id + action hash. `uncertain` (a dispatch whose read-back did not confirm,
  an actuator exception, or a crash) refuses a second dispatch with
  `retry_blocked_unknown`; a verified/in-flight repeat is refused with
  `duplicate_action`. On service start and on `resume`, unresolved entries are
  probed and reconciled before any replay, and an unprobeable entry stays
  `uncertain` (fail closed). Dry-run, guidance and gate-blocked actions write no
  journal entry. Service start also records a `task.wal.reconcile` receipt.
  Tests: `tests/test_wal_dispatch.py`.
- End-to-end tests for the egress guard and signed receipts in one executor
  flow (`tests/test_egress_receipts_e2e.py`): a real `BrowserExecutor` over a
  recording fake transport with an injected guard and resolver proves an
  allowlisted navigation dispatches and its action receipt verifies, a blocked
  host never reaches dispatch and no record claims success, an
  allowlisted -> blocked redirect ends `egress_redirect_blocked` with no
  receipt for the blocked hop, an unlisted host needs an approval that a
  withheld `Approval` does not satisfy, tampered/reordered/duplicated receipt
  lines fail verification, and a name that resolves to a private address
  between gate and dispatch is refused before anything is sent. Offline: fake
  resolver, fake transport, no sockets.

- Explicit local/offline profile (`savvy.local_mode`, `savvy local`): every hop
  (planner, decider, STT, TTS) is classified on-device or network, and a
  local-only run (`--local-only` / `SAVVY_LOCAL_ONLY=1`) refuses with typed
  `cloud_required` naming each offending hop instead of silently downgrading.
  The summary is redacted (API-key presence is a boolean, never the value) and
  an optional receipt carries counts only. Tests: `tests/test_local_mode.py`.
- Code-mode runtime surface (`savvy.code_run`, `savvy code`): the AST-bounded
  runtime in `savvy.code_mode` was reachable only from its own test. `ScriptRunner`
  binds it to a `ToolRegistry`: allowlist derived from bound (usable) tools only,
  gate hook re-classifying every call, mutating tools refused without explicit
  approval, dry-run the default via an explicit no-op backend, per-call receipt
  hashes, and tool outputs crossing the boundary through `sanitize_event_data`.
  Dotted tool names are aliased (`browser.read` -> `browser_read`) because code
  mode refuses attribute access. Tests: `tests/test_code_run.py`.
- Evidence-gated completion verification (`savvy.completion_verify`,
  `savvy verify completion`): re-derives a completion verdict from a claim
  instead of trusting its `status`; duplicate ids, unknown requirements,
  citations of unknown evidence and ineligible (failed) evidence are refused or
  downgraded to `unverified`, and a claim asserting `complete` while uncited is
  reported as `claim_mismatch`. Receipts carry counts and a digest of the claim
  only. Tests: `tests/test_completion_verify.py`.

## [Unreleased] - 2026-12-19

### Fixed

- Windows CI: the durable task store no longer leaks SQLite file handles, which
  failed `test_task_service`/`test_task_actuator_adapter` teardown with
  `PermissionError: [WinError 32]` on `tasks.sqlite3`. `close()` is now the
  deterministic release path: roll back a stray transaction, `PRAGMA
  wal_checkpoint(TRUNCATE)`, close the connection (which is what frees the OS
  handle and lets SQLite drop `-wal`/`-shm`), and it is idempotent. Every
  open/create failure path closes its half-built connection before quarantining
  or deleting the file. All SQL now goes through cursor helpers that close the
  cursor in a `finally`, so no prepared statement keeps reading the file.
  `TaskPersistence` and `TaskService` gained context-manager support plus a
  last-resort `__del__`, and `TaskService.close()` cancels and joins worker
  threads (bounded, 2 s) before releasing the store. Connections are counted by
  a tracking factory, so a leak is assertable on POSIX too - where unlinking an
  open file silently succeeds. Regression tests:
  `tests/test_task_store_lifecycle.py` (5 tests, no platform skips; the
  `/proc/self/fd` scan is skipped only where that path does not exist, and the
  connection-count, sidecar, replace and remove assertions still run).

### Changed

- `savvy.task_persistence` (1329 lines, over the 800-line ceiling in
  ENGINEERING-STANDARDS rule 1) split into the `savvy.task_store` package:
  `constants`, `errors`, `schema`, `migrations`, `db`, `validation`, `tasks`,
  `events`, `approvals`, `store`. Every module is under 400 lines. The old
  module remains as a re-export shim, so `from savvy.task_persistence import X`
  is unchanged and no caller or test needed an import edit.
  `tests/test_task_persistence_api.py` pins that identity and the size budget.

### Documentation

- Reconciliation audit for the stale `feat/noca-integration` branch
  (`docs/noca-integration-reconciliation.md`): confirms `main` already carries
  the complete NOCA integration, byte-identical, via `d2eed3c` (#16); nothing
  was missing or required porting.

### Added

- Durable task/approval persistence (`savvy.task_persistence`): tasks, state
  transitions, the append-only event log and approvals are stored in a 0600
  SQLite database (WAL mode) under the task state directory. Server startup
  reloads non-terminal tasks as `paused` (never silently resuming execution);
  approvals survive restarts and decisions are idempotent and action-hash
  bound; event appends are idempotent by `event_id` with monotonic per-task
  `seq`; bounded retention/prune policy for events and terminal tasks; corrupt
  or partially written databases are quarantined and fail closed with
  `task_store_corrupt`. Docs: `docs/task-api.md`; tests in
  `tests/test_task_service.py`.
- Actuator-backed task adapter path (`savvy.task_service.ActuatorTaskAdapter`):
  task actions now classify through `gate.classify` in the adapter as well as
  the service, require an `ApprovalAuthority` token bound to the action hash for
  any mutating/destructive action, call the injected actuator exactly once and
  report `executed` only after the ladder's read-back succeeds. Evidence
  (`readback_ok`, `readback_reason`, `identity_ok`, `identity_reason`) travels
  into task events and receipts alongside one `task.actuator` receipt per
  action; adapter/device errors fail closed with `actuator_error`/
  `executor_unavailable` and are never retried. `savvy task action --adapter
  actuator|dry-run` selects the live ladder for one in-process action (default
  stays `dry-run`; the loopback HTTP API is unchanged and refuses per-request
  adapter selection). Tests use a fake executor, identity gate and read-back
  probe: `tests/test_task_actuator_adapter.py`.
- Computer-use task surface (`savvy.task_service`, `savvy.task_http`,
  `savvy.task_cli`): pending/running/paused/stopped/failed/completed state
  machine with cooperative cancellation, append-only event log (reusing
  `noca_tasks.TaskStore`), operator `inject`/`respond` handshake and
  `savvy task start|status|pause|resume|stop|inject|respond|events|screenshots`
  CLI with JSON output and documented exit codes. Loopback-only (`127.0.0.1`)
  HTTP API with bearer-token auth from a 0600 file (constant-time compare,
  re-validated per request), request size limits, SSE event stream, mutating
  action gating via `approval.ApprovalAuthority` approval ids, and screenshots
  stored as receipt-referenced content-addressed artifacts. Unsupported
  capabilities (default dry-run actuator, screenshot capture without an
  injected backend) fail closed with `unsupported_action` /
  `screenshot_unsupported`. Docs: `docs/task-api.md`; tests:
  `tests/test_task_service.py`, `tests/test_task_http.py`,
  `tests/test_task_cli.py`.
- Browser executor plug (`savvy.browser_executor.BrowserExecutor`, registered as
  `browser-executor/cdp`): gate-first `navigate`, `click`, `type`, `select`, `upload`,
  `scroll`, `screenshot` and `snapshot` over an injectable CDP transport; dry-run is the
  default and every step appends a hash-only `browser` receipt.
- Accessibility-tree fast path (`savvy.browser_a11y`): `Accessibility.getFullAXTree`
  flattened into a numbered element table with deterministic `a11y-*` ids; selector-free
  target resolution fails closed on missing, disabled or ambiguous targets.
- Content-addressed artifacts for a11y snapshots and screenshots (SHA-256 + path) with
  selector-free `BrowserReplay`; 20-task web fixture suite replays against a loopback fake
  CDP server (login, forms, search, list, upload, settings, checkout, logout, filters).
- `CdpTransport` page actions (`a11y_snapshot`, `navigate`, `select`, `upload`, `scroll`,
  `screenshot`) and optional `launch_chromium()` with bounded readiness wait, process
  cleanup and temporary-profile removal; typed timeout errors name the failed call.

### Fixed

- Safety gate classifies desktop `locate` and `readback` as read-only observation verbs
  (`_READ_KINDS`), fixing fail-closed `unsupported action kind` blocks in `DesktopRunner`
  while keeping hard rules, confirmation surfaces and write/unknown-kind behavior intact.

## [Unreleased]

### Fixed
- **Auto-merge rail post-merge fixes (SANC-425).** `auto-merge.yml` now dispatches `ci-heavy.yml` on `main` after an auto-merged pull request lands, because a merge made with the workflow token does not trigger `push` workflows. `ci-heavy.yml`'s `open-regression-issue` job now fires on cancelled jobs and on dispatch and schedule runs on `main`, not only `push`. `setup-auto-merge.sh` no longer touches branch protection and points to `scripts/setup-branch-protection.sh` in `Dirgha-AI/.github`. `ci-heavy.yml` no longer cancels an in-flight heavy run on a new push, and the Python job timeout is 30 minutes so a slow macOS runner queue does not cancel it.

### Added

- Cross-platform accessibility adapter layer (`savvy.a11y`): canonical observe-only tree
  with stable refs/ids, normalized roles, names, values, states, actions and bounds;
  Linux AT-SPI, Windows UIA, macOS AX and AccessKit-style JSON adapters behind injected
  JSON/text fixture transports; honest unavailable result when a backend is absent;
  bounded tree size; semantic lookup; gate-first `ObserveOnlySession.propose` with no
  dispatch path.
- Shared adapter conformance suite (`savvy.a11y_conformance`) and platform-shaped fixtures
  for all four adapters (`tests/fixtures/a11y/`).
- Offline license/linkage scan (`scripts/license_scan.py`) enforcing stdlib-only runtime,
  no GPL/AGPL linkage or imports, and documented non-bundled backend license metadata,
  with tests and CI security-job step.
- `docs/a11y.md` and plug-registry built-ins for `a11y/{accesskit,atspi,ax,uia}`.
- Computer-use v2:
  - NOCA compatibility deepened: `{param}` route templates and fresh `state_id`
    epochs (`savvy.noca_state`), Lite session lifecycle with one running session
    (`savvy.noca_lite`), append-only task event store with pause/stop/inject/respond
    and feedback (`savvy.noca_tasks`), `traj.jsonl` + `summary.json` export and a
    deterministic replay plan with screenshot refs (`compile_replay_plan`), an
    in-process Savvy-as-NOCA target adapter (`savvy.noca_adapter`) and the
    `savvy noca tools|health|send|import|export` CLI (`savvy.noca_cli`).
  - Verification and safety: post-action expectations with bounded retry/abort
    (`savvy.post_action`), evidence-gated completion (`savvy.evidence`),
    reconciliation write-ahead journal that never blindly replays (`savvy.wal`),
    safe-mode destructive confirmations bound to host approval tokens
    (`savvy.safe_mode`), and a bounded AST-interpreted code-mode runtime with no
    eval/exec/shell escape (`savvy.code_mode`).
  - Discovery and interfaces: unified browser/desktop/terminal tool registry with
    capability discovery and NOCA v2 catalog export (`savvy.tool_registry`), and
    cross-platform input adapters behind one interface (`savvy.input_adapters`).
  - Docs: `docs/computer-use/ARCHITECTURE.md` (module map, data flow, trust
    boundaries) and `docs/computer-use/GAP-MATRIX.md` (50 capabilities, before/after
    status). Tests: `tests/test_noca_lite.py`, `tests/test_noca_tasks.py`,
    `tests/test_noca_adapter.py`, `tests/test_tool_registry.py`,
    `tests/test_input_adapters.py`, `tests/test_post_action.py`,
    `tests/test_evidence.py`, `tests/test_wal.py`, `tests/test_code_mode.py`,
    `tests/test_safe_mode.py`.
- NOCA controller integration: `savvy.noca_transport` (injectable authenticated HTTPS,
  typed `auth_denied`/`not_found`/`timeout`/`unreachable` errors, token never logged),
  `savvy.noca_controllers` (catalog-driven route allowlist, path-traversal rejection,
  mutating-route tagging, `state_id` for screen actions, content-addressed
  screenshot/response artifacts), `savvy.noca_trace` (`traj.jsonl` + `summary.json`
  import with secret redaction, Savvy observation records and hash-chained receipts)
  and `savvy.noca_plug` (`noca/computer`, `noca/browser`, `noca/terminal`: gate-first,
  dry-run default, honest unavailable with cooldown, hash-only receipts). Clean-room
  Apache-2.0 interface compatibility with NVIDIA NOCA; no NOCA code copied. Docs:
  `docs/noca-integration.md`; loopback fake service and tests in `tests/fixtures/noca/`
  and `tests/test_noca_*.py`.

- Offline licence/SBOM audit gate (`scripts/license_audit.py`): dependency inventory from
  `pyproject.toml`, requirements files, Python lockfiles and the Rust manifests; copyleft
  linkage checks with explicit weak-copyleft boundaries; deterministic CycloneDX 1.5 SBOM;
  NOTICE/CREDITS attribution generation and a machine-checkable JSON report.
- `NOTICE` now carries third-party attributions for the declared optional components; CI
  runs the licence audit.

- Code dictation (`savvy.code_dictation`): spoken-code formatter for exact camelCase,
  snake_case, PascalCase and SCREAMING_SNAKE_CASE identifiers, dotted paths, operators,
  brackets, quotes and newlines; spoken edit commands (`delete line`, `undo`, `redo`,
  `select word`, `replace X with Y`, `go to line N`, `comment`/`uncomment line`, `rename`)
  over a text buffer with snapshot undo/redo; push-to-talk session state machine with an
  injected clock and a strict first-partial latency budget. 30-case fixture corpus,
  edit-command and latency tests, and `docs/code-dictation.md`.

- Phone executor plugs: `phone/android-adb` (`AndroidPhoneExecutor`) and `phone/ios-wda`
  (`WdaPhoneExecutor`) wrap injectable ADB/WDA transports with gate-first dispatch, dry-run
  default, typed `timeout`/`device_absent`/`error` outcomes, hash-only receipts and
  content-addressed screenshot/UI-dump/page-source artifacts. Selector-free element targeting
  resolves names, refs or normalized coordinates; 5 Android + 3 iOS fixture tasks cover
  observe, tap, swipe, type, keyevent, screenshot and app launch.
- `AndroidDriver` adds `tap_pixels`, `keyevent` and validated `launch`; `WdaClient` adds
  `tap_point`, validated `launch_app` and `parse_source_elements`.

- Deterministic prompt-injection and bot-block/captcha judge (`savvy.judge`) with fixed
  reason codes, bounded redacted excerpts, an optional model hook that cannot clear
  deterministic flags, and a `judge/deterministic` plug registration.
- Judge flags and signals on `Observation`, `ActOutcome`, `Savvy.status()`, and additive
  receipt payload fields for `judge`, `observe` and `actuation` records, plus
  `Savvy.judge` for ad-hoc page/tool text and schema validation for the new fields.
- Injection/bot-block/benign corpus fixture and tests covering detection, false
  positives, determinism, redaction and receipt wiring.

- Secret vault indirection (`savvy.vault`): stdlib-only `SecretVault` protocol with
  in-memory (`vault/memory`) and encrypted-file (`vault/file-encrypted`) plugs;
  `{{secret:name}}` handles in plans and prompts are resolved only at the actuator
  boundary with domain/app/target/action scope, and unknown, malformed or out-of-scope
  handles fail closed without leaking the value.
- Known-secret redaction helpers (`privacy.known_secret_values`, `redact_payload`,
  `redact_metadata`) applied to planner prompts, decider input, receipts, error reasons
  and `Observation` screenshot metadata; `ReceiptLog` can bind a vault and reject payload
  values containing known secrets.

- Gate hardening (S8): exhaustive read/write/spend/destructive action
  classification; unknown, malformed and unparseable JSON actions fail closed
  with named `fail-closed:` reasons (`classify_json`); unicode NFKC/confusable
  normalization; hard blocks for obfuscated destructive shell/API commands,
  command injection, path traversal, secret values, secret-file access and
  exfiltration; and a `DomainGuard` for browser/network targets (allow/deny
  domain patterns, IP literals including decimal/hex/octal/IPv6, unsafe
  schemes, userinfo, non-ASCII/percent-encoded hosts and internal hostnames).
- 146-case red-team corpus (`tests/fixtures/gate_redteam.jsonl`) across eight
  adversarial categories with deterministic output and zero bypass, plus unit
  tests in `tests/test_gate_hardening.py` and `tests/test_gate_redteam.py`.
- Gate/security documentation in `docs/gate.md`, `SECURITY.md`,
  `docs/architecture.md` and `docs/browser.md`.

- Before-click identity gate (`savvy.identity_gate`): compares a planned
  window/element context against fresh evidence through an injectable
  `ContextProvider`, failing closed with fixed reason codes for unavailable
  evidence, stale/future/backwards evidence, wrong window, missing/disabled/
  changed/moved/ambiguous targets, plus `ObservationContextProvider`.
- Mandatory write read-back (`savvy.readback`): polls an injectable
  `ReadBackProbe` with an injected clock/sleeper for `value_equals`,
  `state_changed` or `target_present`, bounded by attempts/timeout, with
  hash-only evidence that never stores raw typed text.
- `Observation` records window identity, monotonic sequence, frame SHA-256 and
  capture clock; `Element` carries optional `stable_id` and `value`.
- Actuator live writes require a planned identity context and a read-back
  probe; new statuses `identity_failed`/`readback_failed` and receipt fields
  `identity_ok`, `identity_reason`, `readback_ok`, `readback_reason`,
  `readback_attempts`, `readback_evidence_sha256`. Dry-run/guide make no probe
  calls. `Savvy` facade wires the new plugs; docs in
  `docs/identity-and-readback.md` and `docs/plugs.md`.

### Fixed

- Rust: clippy-clean under `-D warnings` (redundant field names, needless borrow, manual char
  comparisons, complex callback types named via aliases, `as_chunks` in SHA-256, `is_none_or`,
  `while let` in the MCP stdio loop, doc-continuation indent); no behavior change.
### Added

- Offline voice loop (`savvy.voice_offline`): wake word -> VAD -> streaming STT ->
  action -> TTS read-back behind injectable adapters, with an
  `idle`/`listening`/`thinking`/`speaking`/`interrupted` state machine, an injected
  clock, p50 first-partial latency tracking, barge-in that stops playback and cancels
  in-flight work, a stdlib energy VAD, lazy on-device adapter loading, zero network
  access, and honest unavailable errors when a backend is missing.
- Benchmark harness (`savvy.benchmark`): JSONL/JSON task packs with a strict
  loader/validator, deterministic browser/phone/desktop fixture executors, selector-free
  plan replay with conformance checks, per-task hash-chained receipts, a JSON and human
  score report, and a baseline regression gate that exits non-zero on a score drop or task
  regression. Ships a clean-room 50-task fixture pack (`tests/fixtures/bench/`) wired into
  CI, with a guide in `docs/benchmark-harness.md`.
- Desktop executor plug (`savvy.desktop`): `DesktopExecutor` contract
  (`capabilities`, `observe`, `locate`, `act`, `readback` hook) with honest
  optional-dependency probes for Windows UIA (`pywinauto`), macOS AX
  (`pyobjc`), Linux AT-SPI and a `pyautogui` fallback; missing libraries or a
  missing display report `available=False` with a reason. Includes
  `AutoDesktopExecutor`, deterministic `FakeDesktopExecutor`, `DesktopRunner`
  with hash-chained step/task receipts and the dry-run/live action-sequence
  invariant (`diff_dry_live`), plus a 15-task fixture suite covering click,
  type, key, scroll, drag, wait, observe, locate and read-back. Registered as
  `desktop/*` built-ins in the plug registry.
- Stdlib-only local overlay/HUD (`savvy.overlay`): loopback-only HTML/canvas server (rejects
  non-loopback bind hosts) showing session status, current step, action-highlight bounds and an
  accessible approval prompt (ARIA dialog/status roles, labels, tabindex, A/D/Escape shortcuts,
  focus trap with deny-focused safe default, reduced-motion support).
- Pluggable pending-approval store (`ApprovalStore` / `InMemoryApprovalStore`) with approve/deny
  state transitions; decisions append `overlay.approval` receipts with timestamp, step and
  decision (injected input can never approve).
- Observation capture exclusion for overlay windows (`OverlayWindow`, `Observer(exclude_windows=...)`):
  overlay pixels are masked from frames, skipped by changed-region diffing, removed from the fused
  element table, and listed in observation metadata.
- Docs: `docs/overlay.md`, architecture/quickstart/README overlay notes and tests.
- Signed receipt v1 (`savvy.receipt_v1`): RFC 8785 canonical JSON (`savvy.jcs`),
  per-record Ed25519 signatures (`savvy.ed25519`, stdlib RFC 8032 reference with
  frozen vectors and optional `receipts-ed25519` extra), versioned schema
  `schema/receipt-v1.schema.json`, offline `verify_v1` with tamper/duplicate-key/
  legacy-downgrade rejection, and resumable `ReceiptLogV1`.
- Injectable anchor hook (`savvy.anchor`): `AnchorHead`/`AnchorProof`/`AnchorHook`
  with `NullAnchor`, `FileAnchor`, `CallbackAnchor`, `verify_anchor` and
  `anchor_every` cadence; no network calls in core.
- Deterministic replay engine: injectable `Clock`/`Rng`/`Sleeper` seams
  (`savvy.clock`), integer `dispatch_ms`/`clock_ms` payloads, stable `trace_id`/
  `workflow_sha256`, `CONFIRM` fail-closed unless explicitly approved,
  `ReplayResult.to_dict()`/`receipt_hashes`/`receipt_sha256`/`rng_draws`.
- Golden replay corpus (`savvy.golden`, 50 pinned traces under
  `tests/golden/traces/`) with byte-identical repeat-run and drift-detection tests.

### Changed

- `ReplayEngine` defaults to `FakeClock(0)` + `SeededRng(0)` for deterministic
  replay; live actuation keeps `SystemClock`. v0 `ReceiptLog`/`verify` contracts
  remain unchanged and replay receipts work with signed v1 chains too.

### Notes

- Rust parity for receipt v1 (JCS/Ed25519/signed chain) and full Rust replay
  remain follow-up work; v0 cross-core receipt verification is unchanged.

## [0.2.0] - 2026-12-19

### Added

- Python stdlib MCP stdio server (`savvy.mcp_server` / `savvy mcp`) with the same six dry-run
  tools and JSON-RPC behavior as the Rust CLI; loopback client tests and CLI subcommand.
- Final paper PDF compiled with Tectonic 0.17 (18 pages); public repository/PyPI wording and
  arXiv bundle refreshed.

## [0.1.1] - 2026-12-19

### Changed

- README: centered Savvy banner, title and description; Research links; SubQ Savant 1.4
  attribution and verification note.
- Version metadata aligned across Python, Rust and extension manifests; no functional code
  changes.

## [0.1.0] - 2026-12-17

### Added

**Rust core**

- Zero-dependency `rust/` crate: command grammar and parser, fail-closed policy gate, decider,
  session state machine, device action mapping, executor interface, perception diffing, provider
  and voice registries, and SHA-256 hash-chained receipts.
- Durable hash-chained session log (JSONL, tamper-detecting replay, resume, latest-state lookup)
  with no serde dependency.
- `savvy` CLI with `doctor`, `parse`, `bench`, `replay` and `mcp` commands, plus offline
  `demo parse|gate|receipt|replay`.
- MCP server over stdio exposing `savvy_observe`, `savvy_plan`, `savvy_act`, `savvy_decide`,
  `savvy_stop` and `savvy_replay`; every call replies with a dry-run answer.

**Python SDK**

- Voice loop and protocols, with local voice backends as optional extras: lazy faster-whisper
  STT, openWakeWord, Piper and Phonon 31M TTS (40M NC checkpoints refused unless supplied by
  the user), barge-in on partials, and Windows microphone capture.
- Drivers: Windows UIA, macOS AX, Linux AT-SPI, browser DOM (injected transport), iOS WDA and
  Windows screen capture.
- Locate fusion across perception channels, a pre-click geometry verifier with a model-scorer
  wrapper, and a GUI-Actor click verifier that fails closed for write/spend clicks.
- Planner loop, fail-closed actuator, remote decider plug (strict JSON, calibration, fail-closed)
  and a fail-closed MCP client.
- Memory (session store and search), macros (library, routing, replay plan), app map, privacy
  redaction, conformance checks and SKILL.md discovery and matching.
- Receipt schema and hash-chained receipt log with offline verification; EnvRisk consequence
  detectors; argv-only terminal executor with an allowlist and gate-first dispatch.

**Data and research**

- risk-v0 dataset and smoke test: pipeline validation only, not a production training set.
- risk-v1 plan and pilot: source selection, annotation schema, manifest and annotation queue.
- Dataset catalog with licence-tagged entries mapped to Savvy phases.
- Grounding evaluation receipts and a paper draft with evidence.

**Docs**

- README, quickstart, architecture, plugs, devices, browser, receipts, evaluation, benchmarks,
  testing, packaging, prior art, contributing, security, roadmap, release and changelog.
