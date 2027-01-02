"""Opt-in live test against a real Hugging Face ``speech-to-speech`` server."""
import os
import sys
import time
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.voice_realtime_ws import open_realtime_websocket  # noqa: E402

LIVE_URL = os.environ.get("SAVVY_HF_S2S_URL", "")
LIVE_WAV = os.environ.get("SAVVY_HF_S2S_WAV", "")


@unittest.skipUnless(
    LIVE_URL and LIVE_WAV,
    "set SAVVY_HF_S2S_URL and SAVVY_HF_S2S_WAV for the live speech-to-speech test",
)
class HfS2sLiveServerTests(unittest.TestCase):
    def test_real_server_transcribes_audio_and_streams_response_audio(self):
        with wave.open(LIVE_WAV, "rb") as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels(), wav.getsampwidth()),
                             (16000, 1, 2), "live WAV must be 16 kHz mono PCM16")
            raw = wav.readframes(wav.getnframes())

        session = open_realtime_websocket(
            "hf-s2s", url=LIVE_URL,
            idle_timeout_s=float(os.environ.get("SAVVY_HF_S2S_IDLE_TIMEOUT", "15")),
        )
        events = []
        audio_bytes = 0
        deadline = time.time() + float(os.environ.get("SAVVY_HF_S2S_TIMEOUT", "30"))
        try:
            step = 3200
            for offset in range(0, len(raw), step):
                session.send_audio(raw[offset:offset + step])
                time.sleep(0.05)
            for event in session.events():
                events.append(event)
                if event["type"] == "audio":
                    audio_bytes += len(event["data"])
                has_final = any(e["type"] == "final" for e in events)
                if has_final and audio_bytes > 0:
                    break
                if time.time() > deadline:
                    break
        finally:
            session.close()

        kinds = [event["type"] for event in events]
        self.assertIn("speech_started", kinds, f"event types seen: {kinds}")
        finals = [event["text"] for event in events if event["type"] == "final"]
        self.assertTrue(finals, f"no final transcript; event types seen: {kinds}")
        self.assertIn("country", " ".join(finals).casefold())
        self.assertGreater(audio_bytes, 0, "server streamed no response audio")


if __name__ == "__main__":
    unittest.main()
