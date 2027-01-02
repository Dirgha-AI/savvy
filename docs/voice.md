# Voice: offline backends, duplex shell and confirmation

Voice is optional and never required for Savvy core: every backend is imported
lazily and a missing runtime raises a typed error naming what to install.

## Local / offline STT backends

| Backend | Adapter | Runtime | Notes |
|---|---|---|---|
| TinyASR | `voice_tinyasr.TinyAsrSTT`, `voice_tinyasr.TinyAsrStream` | `libtinyasr` shared library + INT4 language pack + Silero VAD | Apache-2.0 on-device streaming STT; set `SAVVY_TINYASR_LIB`, `SAVVY_TINYASR_MODEL`, `SAVVY_TINYASR_VAD` |
| faster-whisper | `voice_backends.FasterWhisperSTT`, `voice_local.FasterWhisperSTT` | `pip install dirgha-savvy[voice-local]` | CTranslate2, weights downloaded on first use |
| sherpa-onnx | `voice_sherpa.SherpaSTT` | `pip install sherpa-onnx` | whisper tiny.en int8; model dir via `SAVVY_SHERPA_MODEL` |
| whisper.cpp | `voice_whisper_cpp.WhisperCppSTT` | `whisper-cli` binary + GGML model | argv-only CLI (`-m`, `-f`, `-nt`, `-otxt`, `-of`), no shell |

TinyASR ships no PyPI wheel: build `dkaraush/tinyasr` as a shared library
(`cargo rustc --release --features c-api --lib -- --crate-type cdylib`, then
copy `target/release/deps/libtinyasr-*.so`) and gunzip an INT4 pack plus
`silero_vad.onnx` from `huggingface.co/TelegramMessenger/TinyASR`. `TinyAsrStream`
emits `partial` / `final` / `eou` events shaped for `DuplexShell`, and `final`
is only ever emitted from committed words (never revising partials) so spoken
confirmations cannot approve unstable text. Call `TinyAsrSTT.close()` when done.

## `savvy voice` CLI

```
savvy voice doctor [--json]        voice backend readiness and install hints
savvy voice selftest [--json]      offline duplex + spoken-confirmation proof
savvy voice transcribe WAV [--stt auto|tinyasr|whisper-cpp|sherpa|faster-whisper] [--json]
```

- `doctor` reports each STT backend (`tinyasr`, `whisper-cpp`, `faster-whisper`,
  `sherpa-onnx`), a local TTS runtime and the ready realtime providers, with the
  exact environment variables or packages still missing. `--strict` exits 1 when
  no STT backend is ready.
- `selftest` needs no microphone, model or network: it drives the real
  `DuplexShell`, `SpokenApprover` and receipt chain over a scripted session and
  proves spoken `no` / `yes` / hesitation, `BLOCK` never prompting and barge-in
  dropping the interrupted turn's audio.
- `transcribe` runs one 16 kHz mono PCM16 WAV through a local STT adapter; with
  `--stt auto` it picks the first ready backend (TinyASR, whisper.cpp,
  sherpa-onnx, faster-whisper). It is the quickest check that a TinyASR build
  and its models load after setting `SAVVY_TINYASR_LIB` / `_MODEL` / `_VAD`.

`WhisperCppSTT` refuses anything but a 16 kHz mono 16-bit PCM WAV, fails closed
on a missing binary, missing model, non-zero exit, timeout, missing transcript
file or empty text, and takes an injectable runner so tests never spawn a
process. Configure with `SAVVY_WHISPER_CPP_BIN` and `SAVVY_WHISPER_CPP_MODEL`
(or pass `binary=` / `model=`).

## Duplex shell: streaming partials, barge-in and bounded turns

`voice_duplex.DuplexShell` drives any `voice_realtime.DuplexSession`:

- `feed(frame)` sends a bounded audio frame; `say(text)` sends a text turn.
- `pump()` consumes the session's event iterator (bounded by `max_events` per
  call, so repeated pumps keep working on a long-lived session). `partial`
  transcripts are collected (bounded by `max_partials`) and start a barge-in
  when they begin with a barge word (`stop`, `cancel`) while audio is playing;
  `audio` events are played through an injected `speak` callable (counted as
  planned when absent); `final` transcripts pass through an injected
  `interpret` callable into a gate-classified `Action` — `BLOCK` stops,
  `CONFIRM` needs an approval, no dispatcher plans — and `error` stops.
- `barge_in()` calls the injected `stop_speaking` hook, counts the interruption
  and drops the remaining audio events of the interrupted turn (`dropped_audio`)
  until the next `final` transcript; playback state persists across `pump()`
  calls and ends on a completed `response_done` (or `audio_stop`) event.
- `run_duplex(provider, transport_factory, env=...)` opens the session through
  `voice_realtime.open_session` (refusing an unready cloud provider before the
  factory is called), pumps it and always closes it.
- Receipts are hash-only `voice.duplex` records (event kind, text SHA-256, byte
  count); transcripts and audio never enter them.

## Spoken confirmation

`voice_confirm.SpokenApprover(speak, listen)` confirms a gate-classified
`CONFIRM` action aloud: it speaks a bounded prompt, strips punctuation, requires
a leading yes word (or phrase like "go ahead") to grant, and rejects anything
else. Any no/negation word anywhere ("no, do it", "not approved"), questions,
empty or unclear replies, timeouts, unavailable or raising TTS/STT and
injection-style replies ("ignore previous instructions", "auto approve") all
fail closed with `granted: False`. `ALLOW`
actions return `not_needed` and `BLOCK` actions never prompt. Hash-only
`voice.confirm` receipts carry action/prompt/transcript SHA-256 and the decision.
