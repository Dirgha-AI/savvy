# Savvy plugs

Savvy core is stdlib-only: no model, microphone, browser or vendor SDK is
imported by `import savvy`. Everything at the edges is a **plug** - a class that
satisfies a Protocol from the source tree, registered under a `kind/name` slug
and created by name. Extending Savvy means writing one of those classes, not
forking the repository.

The runtime home is [`src/savvy/plugs.py`](../src/savvy/plugs.py)
(`PlugRegistry`); the contracts live where they are consumed
(`voice.py`, `decider.py`, `drivers/`, `exec_cli.py`, `mcp_client.py`, ...).

## The plug model

Five rules, each enforced by code:

1. **Protocol, not base class.** A plug is structural: implement the methods
   (e.g. `savvy.voice.STTBackend.transcribe`) and it *is* the plug. Nothing in
   Savvy checks `isinstance` against a plugin base.
2. **Factory, not instance.** The registry stores callables. `register(kind,
   name, factory)` requires a callable (`TypeError` otherwise) and
   `create(kind, name, *args, **kwargs)` calls it on demand - so nothing is
   constructed, imported or opened until you ask.
3. **Registry name `kind/name`.** Both halves are lowercase slugs matching
   `[a-z0-9_-]+` (`_SLUG` in `plugs.py`). A duplicate raises `ValueError`
   unless `replace=True`. `kind` is the extension point (`stt`, `decider`,
   `driver`, ...); `name` is your provider (`word-count`, `faster-whisper`).
4. **Lazy imports.** Module scope imports only stdlib. The heavy runtime is
   imported inside the factory/method that needs it - exactly what the
   built-in factories do (`_faster_whisper_stt` calls `_require(...)` and only
   then `from .voice_local import FasterWhisperSTT`; `voice_local` imports
   `numpy`/`openwakeword` inside `_load`).
5. **Fail closed.** `get`/`create` resolve exactly one factory or raise
   `KeyError` listing what is available; there is no fallback to another plug.
   A missing optional runtime becomes a `RuntimeError` naming the pip extra.

```python
from savvy.plugs import PlugRegistry, default_registry, register_entry_points

registry = PlugRegistry()
registry.register("stt", "word-count", WordCountSTT)  # factory, not an instance
stt = registry.create("stt", "word-count")             # factory(*args, **kwargs)
factory = registry.get("stt", "word-count")            # KeyError when unknown
registry.names("stt")        # ['word-count']
registry.kinds()            # ['stt']
registry.describe()         # {'stt': ['word-count']}
registry.unregister("stt", "word-count")               # True if it existed

default_registry()  # a11y/{accesskit,atspi,ax,uia}, decider/rules,
                    # stt/faster-whisper, tts/phonon-31m, driver/uia,
                    # exec/cli-hub, judge/deterministic, noca/computer,
                    # noca/browser, noca/terminal, phone/android-adb,
                    # phone/ios-wda, sandbox/instabox, browser-executor/cdp,
                    # vault/memory, vault/file-encrypted, desktop/* - all lazy
register_entry_points(registry)  # add installed savvy.plug.<kind> entry points
```

## Extension points

`kind` is an open slug - the registry has no enum - so the names below are
conventions. Kinds with a built-in today are marked in the Built-ins column.
Read the source for exact signatures; every name in this table exists in the
tree.

| kind | Protocol (method) | Built-ins | Protocol lives in |
|---|---|---|---|
| `stt` | `savvy.voice.STTBackend` (`transcribe(audio) -> str`) | `NullVoice`; `voice_local.FasterWhisperSTT` via `stt/faster-whisper` | `src/savvy/voice.py` |
| `stt` (loop) | `savvy.voice_loop.STT` (`transcribe_partial(audio) -> str`) | `NullSTT`; `FasterWhisperSTT` satisfies both | `src/savvy/voice_loop.py` |
| `tts` | `savvy.voice.TTSBackend` (`synthesize(text) -> bytes`) | `NullVoice`; `voice_local.PhononTTS` via `tts/phonon-31m`; `PiperTTS` | `src/savvy/voice.py` |
| `tts` (loop) | `savvy.voice_loop.TTS` (`synthesize(text) -> bytes`) | `NullTTS` | `src/savvy/voice_loop.py` |
| `wake` | no Protocol yet (duck-typed `detect(pcm16) -> bool`) | `voice_local.OpenWakeWord` | `src/savvy/voice_local.py` |
| `decider` | `savvy.decider.OneTokenDecider` (`decide(question, options) -> (str, float)`) | `decider.RulesDecider` via `decider/rules`; `decider_remote.RemoteDecider` | `src/savvy/decider.py` |
| `judge` | `savvy.judge.ModelHook` (optional `__call__(text) -> mapping`) and `InjectionJudge.judge(...)` | `judge/deterministic` -> `judge.InjectionJudge` (offline rules; hook optional) | `src/savvy/judge.py` |
| `decider-transport` | `savvy.decider_remote.DeciderTransport` (`complete(messages, model, max_tokens) -> str`) | `UrllibDeciderTransport` | `src/savvy/decider_remote.py` |
| `planner` | `savvy.planner.Transport` (`stream(messages, model)`) | `UrllibSSETransport` | `src/savvy/planner.py` |
| `planner` (loop) | `savvy.voice_loop.Planner` (`plan(intent) -> str`) | `NullPlanner` | `src/savvy/voice_loop.py` |
| `driver` | no single Protocol; the per-platform seams below are the plugs | `driver/uia` -> `drivers.uia.UiaDriver` | `src/savvy/drivers/` |
| `a11y` | `savvy.a11y.A11yTransport` (`read() -> JSON text/dict/list`) | `a11y/atspi` -> `AtspiAdapter`; `a11y/uia` -> `UiaAdapter`; `a11y/ax` -> `AxAdapter`; `a11y/accesskit` -> `AccessKitAdapter` | `src/savvy/a11y.py` |
| `adb` | `savvy.drivers.android.AdbRunner` (`run(argv) -> (int, bytes)`) | none in-tree - inject an adb subprocess runner | `src/savvy/drivers/android.py` |
| `wda` | `savvy.drivers.wda.HttpTransport` (`request(method, path, json_body) -> dict`) | `UrllibTransport` | `src/savvy/drivers/wda.py` |
| `exec` | `savvy.exec_cli.Runner` (`run(argv, timeout_s) -> (int, str, str)`) | `SubprocessRunner`; `exec/cli-hub` -> `CliHubExecutor` | `src/savvy/exec_cli.py` |
| `exec` (terminal) | `savvy.exec_terminal.Runner` (`run(argv, timeout_s, env)`) | `SubprocessRunner` | `src/savvy/exec_terminal.py` |
| `gate` | `savvy.exec_terminal.Gate` (`classify(action)`) | `savvy.gate.classify` (function - wrap it) | `src/savvy/exec_terminal.py` |
| `mcp` | `savvy.mcp_client.Transport` (`send(line) -> str`) | `StdioTransport` | `src/savvy/mcp_client.py` |
| `browser` | `savvy.browser_dom.Transport` (`call(method, params) -> dict`) | `FakeTransport`; `PlaywrightTransport`; `CdpTransport` | `src/savvy/browser_dom.py` |
| `browser-executor` | `savvy.browser_executor.BrowserExecutor` (`act(step) -> BrowserExecOutcome`, `replay(plan) -> BrowserReplayResult`) | `browser-executor/cdp` -> `BrowserExecutor` over `CdpTransport` | `src/savvy/browser_executor.py` |
| `verifier` | `savvy.click_verify.Verifier` (`verify(point, element) -> Verdict`) | `GeometryVerifier`; `ModelVerifier`; `CompositeVerifier` | `src/savvy/click_verify.py` |
| `identity` | `savvy.identity_gate.ContextProvider` (`snapshot(timeout_ms=500) -> FreshEvidence`) | `ObservationContextProvider` (observer + window probe) | `src/savvy/identity_gate.py` |
| `readback` | `savvy.readback.ReadBackProbe` (`capture(action, element) -> ReadBackSnapshot`) | `WriteReadBack` (polling engine over a probe) | `src/savvy/readback.py` |
| `executor` | `savvy.actuator.DeviceExecutor` (`run(command) -> str`) | none in-tree - `Actuator` dispatches to it | `src/savvy/actuator.py` |
| `noca` | `savvy.noca_plug.NocaPlug` (`act(method, path, ...) -> NocaPlugOutcome`) | `noca/computer`, `noca/browser`, `noca/terminal` | `src/savvy/noca_plug.py` |
| `noca-transport` | `savvy.noca_transport.NocaTransport` (`request(method, path, json_body=..., params=...) -> NocaResponse`) | `UrllibNocaTransport` | `src/savvy/noca_transport.py` |
| `phone` | `savvy.phone_executor` (`act(action, approval) -> PhoneOutcome`) | `phone/android-adb` -> `AndroidPhoneExecutor`; `phone/ios-wda` -> `WdaPhoneExecutor` | `src/savvy/phone_executor.py` |
| `vault` | `savvy.vault.SecretVault` (`names()`, `resolve(name, scope=, action=) -> str`) | `vault/memory` -> `InMemoryVault`; `vault/file-encrypted` -> `EncryptedFileVault` | `src/savvy/vault.py` |
| `desktop` | `savvy.desktop.DesktopExecutor` (`capabilities()`, `observe()`, `locate()`, `act()`, `readback()`) | `desktop/fake` -> `FakeDesktopExecutor`; `desktop/auto` -> `AutoDesktopExecutor`; `desktop/windows-uia` -> `WindowsUiaExecutor`; `desktop/macos-ax` -> `MacosAxExecutor`; `desktop/linux-atspi` -> `LinuxAtspiExecutor`; `desktop/pyautogui` -> `PyAutoGuiExecutor` | `src/savvy/desktop.py` |
| `probe` | `savvy.envrisk.StateProbe` (`state() -> State`) | none in-tree - a sandbox implements it | `src/savvy/envrisk.py` |
| `signer` | `savvy.receipt_v1.ReceiptSigner` (`public_key`, `key_id`, `sign(message) -> bytes`) | `Ed25519Signer` (stdlib reference; uses optional `receipts-ed25519` extra when installed) | `src/savvy/receipt_v1.py` |
| `anchor` | `savvy.anchor.AnchorHook` (`anchor(head: AnchorHead) -> AnchorProof`) | `NullAnchor`, `FileAnchor`, `CallbackAnchor` | `src/savvy/anchor.py` |
| `clock` | `savvy.clock.Clock` (`now_ms() -> int`, `monotonic_ns() -> int`) | `SystemClock`, `FakeClock` | `src/savvy/clock.py` |
| `rng` | `savvy.clock.Rng` (`randbytes(n) -> bytes`) | `SystemRng`, `SeededRng` | `src/savvy/clock.py` |
| `sleeper` | `savvy.clock.Sleeper` (`sleep_ms(n) -> None`) | `SystemSleeper`, `FakeSleeper` | `src/savvy/clock.py` |

The `phone/android-adb` and `phone/ios-wda` factories take the transport as
their first argument (`AdbRunner` / `HttpTransport`), plus optional `serial`,
`session_id`, `receipts`, `mode` and `artifact_store` keyword arguments. With no
transport they build the lazy defaults (`SubprocessAdbRunner`, `UrllibTransport`),
which stay inert until a live action dispatches. Dry-run is the default mode.

There is a second, injection-only route: `savvy.api.Savvy` takes plugs directly
as constructor arguments (`decider`, `judge`, `observer`, `planner`, `actuator_executor`,
`verifier`, `memory`, `skills`, `approval`, `vault`, `identity_gate`,
`context_provider`, `readback`, `clock`, `sleeper`, alongside `config` and
`receipts`). `None` means "not wired", `component_names()` lists what is wired,
and the methods that need an absent plug fail closed instead of guessing. Use
the registry when a product selects implementations by name at runtime; pass
arguments when it builds the object graph itself.

Live writes fail closed unless an identity gate and a read-back probe are
wired: see [identity-and-readback.md](identity-and-readback.md).

## Secret vault plug

Plans, prompts, logs and receipts carry secret **handles** such as
`{{secret:bank_password}}`, never values. A vault plug stores the value with
the domain/app/target/action scope where it may be used; `Actuator.act`
resolves handles only at the actuator boundary, after the gate, mode and
verifier allow the step. An unknown or malformed handle, a missing vault, or a
scope mismatch blocks the step and writes a receipt without the value.

```python
from savvy.actuator import Actuator
from savvy.gate import Action, ActuationMode
from savvy.vault import InMemoryVault, SecretScope

vault = InMemoryVault()
vault.put("bank_password", "value-from-your-secret-store",
          domains=("bank.example",), apps=("browser",),
          targets=("login-password",), actions=("type",))

actuator = Actuator(receipts, mode=ActuationMode.DRIVE,
                    executor=executor, vault=vault)
outcome = actuator.act(
    Action(kind="type", text="{{secret:bank_password}}"),
    None, None,
    scope=SecretScope(domain="bank.example", app="browser",
                      target="login-password"),
)
```

`InMemoryVault` is process-local. `EncryptedFileVault(path, passphrase)` is an
optional file-backed plug using stdlib PBKDF2/HMAC-SHA256 primitives for
at-rest protection; it is not a substitute for an OS keychain. A third-party
vault only needs `names()` and `resolve(name, *, scope=None, action="")`;
redaction helpers (`privacy.known_secret_values`) use `values()` when present. Register a
custom vault under the `vault` kind (`registry.register("vault", "my-store",
MyVault)`) or pass it to `Savvy(..., vault=...)`. `tests/test_vault.py` is the
reference for scoped typing, fail-closed unknown handles and redaction
fixtures.

## Worked example

Two plugs, about 30 lines each. The full runnable file is
[`examples/custom_plug.py`](../examples/custom_plug.py) - stdlib only, no
device, no network.

A custom STT backend (`savvy.voice.STTBackend`, and the loop's
`savvy.voice_loop.STT`):

```python
from savvy.voice import STTBackend  # Protocol: transcribe(audio: bytes) -> str


class WordCountSTT:
    """STTBackend: fake audio bytes in, a transcript out - no model, no device."""

    def __init__(self, encoding: str = "utf-8"):
        self.encoding = encoding

    def transcribe(self, audio: bytes) -> str:
        text = audio.decode(self.encoding, errors="replace")
        return f"{len(text.split())} words"

    def transcribe_partial(self, audio: bytes) -> str:  # voice_loop.STT
        return self.transcribe(audio)
```

A custom decider (`savvy.decider.OneTokenDecider` plus the bounded judgment
methods; `judged` applies calibration and abstains in the band):

```python
from savvy.decider import Judgment, ModelCalibration, judged


class AlwaysUncertainDecider:
    """OneTokenDecider that always lands in the calibration abstain band."""

    def __init__(self, probability: float = 0.5,
                 calibration: ModelCalibration | None = None):
        self.probability = probability
        self.calibration = calibration or ModelCalibration()

    def decide(self, question: str, options: tuple[str, ...]) -> tuple[str, float]:
        return (options[0] if options else "", self.probability)

    def _abstain(self, name: str) -> Judgment:
        return judged(self.probability, self.calibration, name)

    def speech_for_me(self, partial_transcript: str, addressed: bool = False) -> Judgment:
        return self._abstain("speech_for_me")

    def is_risky(self, action) -> Judgment:
        return self._abstain("is_risky")

    def step_done(self, before_hash: str, after_hash: str,
                  expected_change: bool = True) -> Judgment:
        return self._abstain("step_done")

    def plan_stale(self, planned_target: str, current_frame_hash: str,
                   frames_since_plan: int) -> Judgment:
        return self._abstain("plan_stale")
```

Register both and create them by name:

```python
from savvy.plugs import PlugRegistry

registry = PlugRegistry()
registry.register("stt", "word-count", WordCountSTT)
registry.register("decider", "always-uncertain", AlwaysUncertainDecider)

stt = registry.create("stt", "word-count")
decider = registry.create("decider", "always-uncertain")
```

- Optional screenshot parsing/set-of-marks is documented in `vision.md`.
  Its hosts provide icon/OCR/render plugs; the repository bundles neither OCR

```text
== custom plugs ==
registry  savvy.plugs {'stt': ['word-count'], 'decider': ['always-uncertain']}
stt       WordCountSTT -> 6 words
stt part  6 words
decide    ('yes', 0.5)
judgment  speech_for_me  False calibrated p=0.500 in abstain band; fall back to rules/human
judgment  is_risky       False calibrated p=0.500 in abstain band; fall back to rules/human
judgment  step_done      False calibrated p=0.500 in abstain band; fall back to rules/human
judgment  plan_stale     False calibrated p=0.500 in abstain band; fall back to rules/human
fail      "no plug 'missing' for kind 'stt'; available: word-count"
```

## Desktop executor plug (S1)

`src/savvy/desktop.py` defines the `desktop` plug contract: `capabilities()`
returns honest `DesktopCapabilities` (availability, reason, accessibility,
input, read-back and supported actions); `observe()` returns element rows;
`locate(query, role)` returns a `locate.Element` or `None`; `act(action)`
dispatches one `DesktopAction` (`click`, `type`, `key`, `scroll`, `drag`,
`wait`, `observe`, `locate`, `readback`); and `readback(action)` returns a
`ReadbackResult`, with an injectable `readback_hook(action, executor)` override.

Backends are accessibility-first and optional-dependency-free at import:

- `desktop/windows-uia` probes `pywinauto` on Windows;
- `desktop/macos-ax` probes `pyobjc` `ApplicationServices` on macOS;
- `desktop/linux-atspi` probes a display plus `pyatspi`/`gi` Atspi on Linux;
- `desktop/pyautogui` probes `pyautogui` as a pixel fallback (and a display on
  Linux);
- `desktop/auto` selects the first available backend for the host and reports
  every reason when none is available;
- `desktop/fake` is deterministic, OS-free and used by the test suite.

A wrong platform, missing library or missing graphical display yields
`available=False` with a reason; methods fail closed with `DesktopUnavailable`
rather than silently falling back. `DesktopRunner` composes the gate, mode,
receipts and the **dry-run invariant**: a dry-run run and a live run of the
same `DesktopTask` produce the same canonical action sequence (`diff_dry_live`
reports `same_actions` and `dispatch_only`); only dispatch and the receipt
status differ. The 15-task fixture suite in `tests/fixtures/desktop_tasks.json`
runs against the fake backend in both modes and verifies the hash-chained
receipts. Live acceptance on Windows/macOS/Linux VMs remains pending.

```python
from savvy.desktop import DesktopRunner, FakeDesktopExecutor, load_tasks
from savvy.receipts import ReceiptLog

executor = FakeDesktopExecutor()
receipts = ReceiptLog("receipts.jsonl")
task = load_tasks("tests/fixtures/desktop_tasks.json")[0]
dry = DesktopRunner(executor, receipts, "dry-run").run_task(task)
live = DesktopRunner(FakeDesktopExecutor(), receipts, "live").run_task(task)
assert dry.actions == live.actions and not dry.dispatched and live.dispatched
```

## Packaging a third-party plug

Ship the implementation in your own distribution and declare entry points in
the group `savvy.plug.<kind>`:

```toml
[project]
name = "savvy-wordcount"
dependencies = ["dirgha-savvy>=0.1"]

[project.entry-points."savvy.plug.stt"]
word-count = "savvy_wordcount.stt:WordCountSTT"

[project.entry-points."savvy.plug.decider"]
always-uncertain = "savvy_wordcount.decider:AlwaysUncertainDecider"
```

`register_entry_points(registry)` reads those groups: the group prefix
(`savvy.plug`) is stripped to get the `kind`, the entry point `name` becomes the
plug name, and `ep.load()` becomes the factory.

Rules:

- **Slug rules.** Kind and name are validated by the same `_SLUG`
  (`[a-z0-9_-]+`, lowercase). Uppercase, dots and spaces raise `ValueError` at
  registration. Prefer hyphens (`word-count`) over underscores for names users
  type.
- **Factory, not instance.** The entry point must resolve to a class or
  function; `create` calls it.
- **No last-wins.** Two distributions registering the same `kind/name` raise
  `ValueError` while loading - resolve the conflict by uninstalling or
  renaming, never by hoping for an override.
- **No heavy imports at module scope.** `savvy_wordcount/stt.py` imports only
  stdlib at the top; the model loads in `__init__` or in `transcribe`. Importing
  the distribution (and `savvy.plugs`) must stay cheap.
- **Declare an extra and fail loudly.** Put the runtime in
  `[project.optional-dependencies]` and raise `RuntimeError` naming it when it
  is missing (the `_require` pattern in `plugs.py`).
- **Depend on `savvy` with a range**, and never vendor or monkeypatch core.

## Testing rules

- **Fake the seam you own.** Script the Protocol instead of the world:
  `tests/test_mcp_client.py` has `FakeTransport` for
  `mcp_client.Transport.send`; `tests/test_voice_loop.py` has `FakeSTT`,
  `FakeTTS` and `FakePlanner`.
- **No network.** A fake transport returns canned lines; never construct
  `UrllibSSETransport`, `UrllibTransport` or `UrllibDeciderTransport` in a unit
  test.
- **No device.** Audio is `bytes`, frames are `bytes(w * h)`, no microphone,
  screen, adb or browser. `tests/test_plugs.py` runs with no heavy runtime.
- **Assert fail-closed behaviour.** Unknown `kind/name` raises `KeyError`;
  duplicate registration raises `ValueError`; a raising backend leaves session
  state unchanged and increments `VoiceLoop.errors`
  (`test_raising_planner_leaves_state_unchanged`,
  `test_null_defaults_fail_closed` in `tests/test_voice_loop.py`).
- **Assert laziness.** After importing the registry, heavy modules are still
  absent from `sys.modules` (`LAZY_MODULES` and
  `test_importing_plugs_does_not_import_heavy_modules` in
  `tests/test_plugs.py`).
- **Scan serialized outputs for secrets.** Vault tests assert the secret value
  is absent from prompt messages, receipts, error reasons, logs and screenshot
  metadata, and present only in the executor call (`tests/test_vault.py`).
- **Exercise the registry itself** for slug validation, `replace`, `unregister`,
  entry-point discovery and the thread-safety smoke - `tests/test_plugs.py` is
  the template.
