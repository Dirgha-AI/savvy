//! Pluggable voice backends — ultra-small on-device defaults, licence-honest.
//! Default TTS: gradium/phonon-31m-en (31M, Apache-2.0). Phonon 40M
//! multilingual checkpoints are CC-BY-NC-4.0 -> excluded from core defaults.

#[derive(Debug, Clone, PartialEq)]
pub struct BackendInfo {
    pub id: &'static str,
    pub kind: &'static str, // stt | tts | wake
    pub license: &'static str,
    pub on_device: bool,
}

pub const PHONON_31M_EN: BackendInfo = BackendInfo {
    id: "gradium/phonon-31m-en",
    kind: "tts",
    license: "Apache-2.0",
    on_device: true,
};
pub const PHONON_40M_NC: BackendInfo = BackendInfo {
    id: "gradium/phonon-40m-*",
    kind: "tts",
    license: "CC-BY-NC-4.0",
    on_device: true,
};
pub const PIPER: BackendInfo = BackendInfo { id: "rhasspy/piper", kind: "tts", license: "MIT", on_device: true };
pub const COSYVOICE: BackendInfo = BackendInfo { id: "QwenAudio/CosyVoice", kind: "tts", license: "Apache-2.0", on_device: true };
pub const FASTER_WHISPER: BackendInfo = BackendInfo { id: "SYSTRAN/faster-whisper", kind: "stt", license: "MIT", on_device: true };
pub const WHISPER_CPP: BackendInfo = BackendInfo { id: "ggml-org/whisper.cpp", kind: "stt", license: "MIT", on_device: true };
pub const SHERPA_ONNX: BackendInfo = BackendInfo { id: "k2-fsa/sherpa-onnx", kind: "stt", license: "Apache-2.0", on_device: true };
pub const OPENWAKEWORD: BackendInfo = BackendInfo { id: "dscripka/openWakeWord", kind: "wake", license: "Apache-2.0", on_device: true };

pub const DEFAULT_TTS: BackendInfo = PHONON_31M_EN;

pub const REGISTRY: &[BackendInfo] = &[
    PHONON_31M_EN, PHONON_40M_NC, PIPER, COSYVOICE, FASTER_WHISPER, WHISPER_CPP, SHERPA_ONNX, OPENWAKEWORD,
];

/// Fail-closed placeholder: explicitly no microphone, no audio.
pub struct NullVoice;

impl NullVoice {
    pub fn transcribe(&self, _audio: &[u8]) -> Result<String, String> {
        Err("no STT backend configured (default plug: faster-whisper)".into())
    }
    pub fn synthesize(&self, _text: &str) -> Result<Vec<u8>, String> {
        Err("no TTS backend configured (default plug: gradium/phonon-31m-en)".into())
    }
}
