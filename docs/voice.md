# Voice: offline backends and confirmation

Voice is optional and never required for Savvy core: every backend is imported
lazily and a missing runtime raises a typed error naming what to install.

## Local / offline STT backends

| Backend | Adapter | Runtime | Notes |
|---|---|---|---|
| faster-whisper | `voice_backends.FasterWhisperSTT`, `voice_local.FasterWhisperSTT` | `pip install dirgha-savvy[voice-local]` | CTranslate2, weights downloaded on first use |
| sherpa-onnx | `voice_sherpa.SherpaSTT` | `pip install sherpa-onnx` | whisper tiny.en int8; model dir via `SAVVY_SHERPA_MODEL` |
| whisper.cpp | `voice_whisper_cpp.WhisperCppSTT` | `whisper-cli` binary + GGML model | argv-only CLI (`-m`, `-f`, `-nt`, `-otxt`, `-of`), no shell |

`WhisperCppSTT` refuses anything but a 16 kHz mono 16-bit PCM WAV, fails closed
on a missing binary, missing model, non-zero exit, timeout, missing transcript
file or empty text, and takes an injectable runner so tests never spawn a
process. Configure with `SAVVY_WHISPER_CPP_BIN` and `SAVVY_WHISPER_CPP_MODEL`
(or pass `binary=` / `model=`).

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
