# Prior art

Savvy composes existing ideas rather than claiming to invent them. GUI grounding models and
benchmarks, operating-system accessibility APIs, browser automation protocols, policy gates,
hash-chained logs, record-and-replay testing, on-device speech models and the Model Context
Protocol all predate it. This page credits those lines of work and states what Savvy adds.

## GUI grounding benchmarks and models

| Work | What it contributes | Reference |
|---|---|---|
| ScreenSpot / SeeClick | Early visual GUI grounding benchmark and model for clicking UI targets from instructions | [SeeClick, arXiv:2401.10935](https://arxiv.org/abs/2401.10935) |
| ScreenSpot-Pro | High-resolution professional-application grounding benchmark | [arXiv:2504.07981](https://arxiv.org/abs/2504.07981), [dataset](https://huggingface.co/datasets/likaixin/ScreenSpot-Pro) |
| OSWorld | Open-ended desktop task benchmark in real operating-system environments | [arXiv:2404.07972](https://arxiv.org/abs/2404.07972) |
| AndroidWorld | Dynamic benchmark environment for autonomous agents on Android | [arXiv:2405.14573](https://arxiv.org/abs/2405.14573) |
| Mind2Web | Generalist web-agent benchmark and dataset | [arXiv:2306.06070](https://arxiv.org/abs/2306.06070) |
| WebArena, WebVoyager | Realistic web environments and end-to-end web-agent evaluation | [WebArena, arXiv:2307.13854](https://arxiv.org/abs/2307.13854), [WebVoyager, arXiv:2401.13919](https://arxiv.org/abs/2401.13919) |
| OS-Atlas | Open foundation action model and cross-platform GUI grounding data | [arXiv:2410.23218](https://arxiv.org/abs/2410.23218) |
| UGround | Universal visual grounding for GUI agents | [arXiv:2410.05243](https://arxiv.org/abs/2410.05243) |
| GUI-Actor | Coordinate-free visual grounding with an action-aware verifier | [arXiv:2506.03143](https://arxiv.org/abs/2506.03143) |
| UI-TARS | Native end-to-end GUI agent model family | [arXiv:2501.12326](https://arxiv.org/abs/2501.12326), [UI-TARS-1.5-7B model card](https://huggingface.co/ByteDance-Seed/UI-TARS-1.5-7B) |
| Fara | Small computer-use model family | [Fara1.5-9B model card](https://huggingface.co/microsoft/Fara1.5-9B) |
| AMEX-8k, Grounding-Anything-GUI | Open grounding training datasets used in Savvy's SFT mix | [AMEX-8k](https://huggingface.co/datasets/zonghanHZH/AMEX-8k), [Grounding-Anything-GUI](https://huggingface.co/datasets/Miaosen/Grounding-Anything-GUI) |

Savvy's evaluation harnesses under `modal/` run these benchmarks and models and record
receipts. Savvy does not introduce a new grounding architecture; its geometry and model
verifiers build on the idea, explored in GUI-Actor and related work, that a proposed click
should be checked before it is dispatched.

## Accessibility-tree automation

- **Windows UI Automation** is the standard Windows accessibility and automation API. Savvy's
  `drivers/uia.py` reads the UIA control tree through PowerShell and only reads: it never
  invokes UIA patterns. [Microsoft Learn: UI Automation](https://learn.microsoft.com/en-us/windows/win32/winauto/entry-uiauto-win32)
- **macOS Accessibility (AX)** exposes UI elements as `AXUIElement` objects. Savvy parses AX
  tree dumps (`drivers/ax.py`) and reads them through a JXA script for live acceptance.
  [Apple Developer: AXUIElement](https://developer.apple.com/documentation/applicationservices/axuielement)
- **Linux AT-SPI** is the accessibility bus used by GTK and other toolkits. Savvy parses
  AT-SPI snapshots (`drivers/atspi.py`). [AT-SPI documentation](https://docs.gtk.org/atspi2/),
  [at-spi2-core repository](https://gitlab.gnome.org/GNOME/at-spi2-core)

## Browser automation and DOM protocols

- **Chrome DevTools Protocol (CDP)** is an open JSON-over-WebSocket protocol for inspecting
  and controlling Chromium browsers. Savvy's `browser_cdp.py` implements a stdlib-only
  WebSocket client (RFC 6455) that speaks CDP directly. [CDP](https://chromedevtools.github.io/devtools-protocol/),
  [RFC 6455](https://www.rfc-editor.org/rfc/rfc6455)
- **Playwright** is an open-source browser automation library (Apache-2.0). Savvy's
  `PlaywrightTransport` is an optional plug over the `DomDriver` transport protocol.
  [playwright.dev](https://playwright.dev/)
- **WebDriver** is the W3C browser automation standard; **WebDriverAgent** is an open-source
  WebDriver implementation for iOS. Savvy's `drivers/wda.py` speaks the WDA HTTP API.
  [WebDriverAgent](https://github.com/appium/WebDriverAgent)
- **DOM snapshots and numbered element references** are standard practice in browser agent
  tooling; Savvy's DOM driver normalizes snapshots into the same numbered element table used
  by accessibility and pixel channels.

## Policy gates, approvals and capability security

- **Least privilege and fail-safe defaults** are classic protection principles: default to
  no access, check every request, and make errors deny rather than allow. Savvy's gate and
  session worker follow this shape. [Saltzer and Schroeder, 1975](https://doi.org/10.1109/PROC.1975.9939)
- **Object-capability security** argues that authority should be an unforgeable reference
  given explicitly to a component, not ambient permission. Savvy's approval tokens and
  injected executors follow the same separation: the model has no authority to approve or
  dispatch by itself.
- **Prompt injection and untrusted tool output.** Indirect prompt injection through web
  pages, documents and tool results is a known threat. Savvy treats model output and
  tool/screen content as untrusted input; see [Greshake et al., arXiv:2302.12173](https://arxiv.org/abs/2302.12173)
  and [OWASP LLM01: Prompt Injection](https://genai.owasp.org/llmrisk/llm01-prompt-injection/).
- **Human confirmation** for consequential actions is standard practice in automation and
  financial controls. Savvy implements it as an out-of-band approval token bound to the
  action hash, expiry and a single-use nonce.

## Hash-chained logs and verifiable receipts

- **Hash chaining and timestamping** are established tamper-evidence tools: each record
  commits to the previous one, and a timestamp proves a record existed at a point in time.
  See Haber and Stornetta, [*How to time-stamp a digital document* (1991)](https://doi.org/10.1007/BF00196791)
  and [RFC 3161](https://www.rfc-editor.org/rfc/rfc3161).
- **Transparency logs** such as Certificate Transparency use Merkle trees to make append-only
  logs publicly auditable ([RFC 6962](https://www.rfc-editor.org/rfc/rfc6962)).
- **Provenance and attestations** for software artifacts follow the same idea (for example
  [in-toto](https://in-toto.io/) and [SLSA](https://slsa.dev/)); SBOMs use the open
  [CycloneDX](https://cyclonedx.org/docs/1.5/) format.

Savvy's receipts apply the append-only hash-chain pattern to agent sessions: decisions,
timings and evidence hashes, with media- and secret-bearing keys rejected at the boundary.

## Deterministic record-and-replay

Record-and-replay is a long-standing technique in GUI testing and browser automation
(for example [Selenium IDE](https://www.selenium.dev/selenium-ide/) and
[Playwright codegen](https://playwright.dev/docs/codegen)). Savvy keeps the same idea but
derives replays only from steps that were both executed and verified, and re-gates every
replayed step through the same safety gate.

## On-device voice stacks

- **Whisper** showed that large-scale weakly supervised speech recognition transfers well
  across domains ([Radford et al., arXiv:2212.04356](https://arxiv.org/abs/2212.04356)).
  [faster-whisper](https://github.com/SYSTRAN/faster-whisper) reimplements Whisper inference
  on CTranslate2 for CPU use.
- **sherpa-onnx** provides offline speech recognition, synthesis and VAD runtimes on ONNX
  ([repository](https://github.com/k2-fsa/sherpa-onnx)).
- **Piper** is a fast local neural text-to-speech system ([repository](https://github.com/rhasspy/piper)).
- **openWakeWord** provides an open wake-word detector ([repository](https://github.com/dscripka/openWakeWord)).
- **Phonon** is a small flow-matching text-to-speech model family; Savvy defaults to the
  Apache-2.0 31M English checkpoint and excludes non-commercial checkpoints from defaults.
  [gradium/phonon-31m-en](https://huggingface.co/gradium/phonon-31m-en)

## Model Context Protocol

The **Model Context Protocol (MCP)** is an open protocol for connecting models and
applications to tools and data over JSON-RPC. Savvy implements a dependency-free MCP stdio
server and a Python MCP client. [MCP specification 2024-11-05](https://modelcontextprotocol.io/specification/2024-11-05),
[modelcontextprotocol organization](https://github.com/modelcontextprotocol)

## Supporting standards and packaging conventions

Savvy uses established Python and packaging mechanisms rather than inventing new ones:
structural typing via `typing.Protocol` ([PEP 544](https://peps.python.org/pep-0544/)),
PyPI trusted publishing over OIDC ([PyPI docs](https://docs.pypi.org/trusted-publishers/)),
CycloneDX SBOMs, JSON Schema for the receipt contract, and PEP 517/518 builds through
`python -m build`.

## Savvy's distinct contribution

- **Embeddable dual cores with zero runtime dependencies.** A stdlib-only Python package
  and a zero-dependency Rust crate implement the same core contracts (grammar, gate,
  approval, session, receipts, verifier, device mapping), share parity fixtures and verify
  each other's receipt chains.
- **A fail-closed gate below the model.** Every proposed action passes hard rules, risk
  classification, mode allowlisting and credential checks before any dispatch. Approval is
  an out-of-band host decision bound to the action; default policy denies by default.
- **Media- and secret-free receipts with replay.** Receipts reject forbidden key names at
  the boundary, store decisions and hashes rather than raw action text, verify offline and
  compile only executed and verified steps into a deterministic replay that gates every
  step again.
- **Pluggable devices, voice and models.** Drivers, transports, executors, voice backends,
  verifiers, planners and deciders sit behind small protocols and a named plug registry.
  Importing the core opens no sockets, starts no audio and loads no model.
- **Dry-run by default everywhere.** The CLI, library facade, actuator, MCP server and
  demos dispatch nothing unless a live mode and an executor are both configured.

## What we don't claim

- **No new grounding model or benchmark.** Savvy evaluates and integrates existing models
  and datasets under their licences; it does not claim state-of-the-art results, and
  reported numbers are harness-specific with receipts and caveats in
  [benchmarks.md](benchmarks.md).
- **Not the first accessibility or browser automation library.** Savvy builds on OS
  accessibility APIs, CDP, WebDriver, Playwright and WebDriverAgent.
- **Not a sandbox or a formal security boundary.** The gate is application-level policy
  with heuristic hard rules plus mandatory confirmation. Savvy is a library; run it and any
  untrusted conformance tasks inside an OS sandbox.
- **Receipts are tamper-evident, not tamper-proof.** Chains are unsigned by default; a
  party who can rewrite the whole file can recompute hashes. Key filtering is a boundary
  check, not encryption.
- **No invention of approvals, capability security, hash chaining, record-and-replay,
  on-device speech models or MCP.** Those ideas and tools are credited above; Savvy's
  contribution is how they are composed into one small, governed, embeddable toolkit.
