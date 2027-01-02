"""Realtime duplex provider tests: fakes only, no network, no audio device."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_realtime import (  # noqa: E402
    PROVIDERS,
    FakeDuplexTransport,
    check_provider,
    open_session,
    provider_key,
    resolve_provider,
)


class RegistryTests(unittest.TestCase):
    def test_registry_entries_are_well_formed(self):
        self.assertEqual(
            set(PROVIDERS), {"openrouter", "openai-realtime", "gemini-live", "localhost-moshi", "hf-s2s"})
        for pid, provider in PROVIDERS.items():
            self.assertEqual(provider.provider_id, pid)
            self.assertIn(provider.transport, ("websocket", "webrtc", "http"))
            self.assertTrue(provider.model)
            self.assertTrue(provider.base_url)

    def test_openrouter_is_free_audio_in_default(self):
        provider = PROVIDERS["openrouter"]
        self.assertEqual(provider.api_key_env, "OPENROUTER_API_KEY")
        self.assertEqual(provider.base_url, "wss://openrouter.ai")
        self.assertTrue(provider.model.endswith(":free"))

    def test_localhost_moshi_is_local_and_keyless(self):
        provider = PROVIDERS["localhost-moshi"]
        self.assertTrue(provider.local)
        self.assertIsNone(provider.api_key_env)
        self.assertEqual(provider.base_url, "ws://127.0.0.1:8998")
        self.assertEqual(provider.model, "kyutai/moshiko")

    def test_cloud_endpoints(self):
        self.assertEqual(PROVIDERS["openai-realtime"].base_url, "wss://api.openai.com/v1/realtime")
        self.assertEqual(PROVIDERS["openai-realtime"].model, "gpt-realtime")
        self.assertEqual(
            PROVIDERS["gemini-live"].base_url, "wss://generativelanguage.googleapis.com")
        self.assertEqual(PROVIDERS["gemini-live"].api_key_env, "GEMINI_API_KEY")


class ResolveProviderTests(unittest.TestCase):
    def test_none_resolves_to_openrouter(self):
        self.assertIs(resolve_provider(None), PROVIDERS["openrouter"])

    def test_exact_ids(self):
        self.assertIs(resolve_provider("openai-realtime"), PROVIDERS["openai-realtime"])
        self.assertIs(resolve_provider("gemini-live"), PROVIDERS["gemini-live"])
        self.assertIs(resolve_provider("localhost-moshi"), PROVIDERS["localhost-moshi"])

    def test_bare_prefixes(self):
        self.assertIs(resolve_provider("openai"), PROVIDERS["openai-realtime"])
        self.assertIs(resolve_provider("gemini"), PROVIDERS["gemini-live"])
        self.assertIs(resolve_provider("local"), PROVIDERS["localhost-moshi"])

    def test_unknown_id_names_known_ids(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_provider("acme-duplex")
        message = str(ctx.exception)
        self.assertIn("acme-duplex", message)
        self.assertIn("openrouter", message)
        self.assertIn("localhost-moshi", message)


class ProviderKeyTests(unittest.TestCase):
    def test_key_present_from_env_dict(self):
        key = provider_key(PROVIDERS["openai-realtime"], {"OPENAI_API_KEY": "sk-test"})
        self.assertEqual(key, "sk-test")

    def test_missing_key_is_none(self):
        self.assertIsNone(provider_key(PROVIDERS["openai-realtime"], {}))

    def test_empty_key_is_none(self):
        self.assertIsNone(provider_key(PROVIDERS["openrouter"], {"OPENROUTER_API_KEY": ""}))

    def test_gemini_accepts_google_api_key_fallback(self):
        provider = PROVIDERS["gemini-live"]
        self.assertEqual(provider_key(provider, {"GOOGLE_API_KEY": "g"}), "g")
        self.assertEqual(
            provider_key(provider, {"GEMINI_API_KEY": "primary", "GOOGLE_API_KEY": "g"}),
            "primary")

    def test_local_provider_needs_no_key(self):
        self.assertIsNone(provider_key(PROVIDERS["localhost-moshi"], {}))


class CheckProviderTests(unittest.TestCase):
    def test_cloud_without_key_fails_closed(self):
        self.assertEqual(
            check_provider(PROVIDERS["openrouter"], {}),
            (False, "missing OPENROUTER_API_KEY"))

    def test_cloud_with_key_is_ready(self):
        self.assertEqual(
            check_provider(PROVIDERS["openai-realtime"], {"OPENAI_API_KEY": "k"}),
            (True, "key present"))

    def test_local_is_ready_without_key(self):
        self.assertEqual(check_provider(PROVIDERS["localhost-moshi"], {}), (True, "local"))


class OpenSessionTests(unittest.TestCase):
    def test_refuses_without_key_and_never_calls_factory(self):
        opened = []

        def factory(provider):
            opened.append(provider)
            return FakeDuplexTransport()

        with self.assertRaises(VoiceBackendError) as ctx:
            open_session(PROVIDERS["openai-realtime"], factory, env={})
        self.assertIn("OPENAI_API_KEY", str(ctx.exception))
        self.assertEqual(opened, [])

    def test_opens_with_key_through_fake_transport(self):
        session = open_session(
            PROVIDERS["openai-realtime"], lambda provider: FakeDuplexTransport(),
            env={"OPENAI_API_KEY": "k"})
        self.assertIsInstance(session, FakeDuplexTransport)

    def test_local_opens_without_key(self):
        session = open_session(
            PROVIDERS["localhost-moshi"], lambda provider: FakeDuplexTransport(), env={})
        self.assertIsInstance(session, FakeDuplexTransport)


class ScriptedExchangeTests(unittest.TestCase):
    def test_send_text_receives_partial_audio_event(self):
        fake = FakeDuplexTransport(
            script=[{"type": "session.ready"}],
            reply_to_text={"type": "audio.delta", "partial": True, "audio": b"\x00\x01"},
        )
        session = open_session(
            PROVIDERS["openrouter"], lambda provider: fake, env={"OPENROUTER_API_KEY": "k"})
        self.assertIs(session, fake)
        session.send_text("hello")
        events = list(session.events())
        self.assertEqual(events[0], {"type": "session.ready"})
        self.assertEqual(events[1]["type"], "audio.delta")
        self.assertTrue(events[1]["partial"])
        self.assertEqual(events[1]["audio"], b"\x00\x01")
        self.assertEqual(fake.sent_text, ["hello"])

    def test_send_audio_and_close(self):
        fake = FakeDuplexTransport(script=[{"type": "audio.done"}])
        session = open_session(PROVIDERS["localhost-moshi"], lambda provider: fake)
        session.send_audio(b"\x00\x01")
        session.close()
        self.assertEqual(fake.sent_audio, [b"\x00\x01"])
        self.assertTrue(fake.closed)
        self.assertEqual(list(session.events()), [])


if __name__ == "__main__":
    unittest.main()
