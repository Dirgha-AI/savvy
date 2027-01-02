"""Duplex/realtime voice as pluggable providers with API-key pathways.

Realtime voice is a full-duplex stream (audio in, audio/text out) instead of
the request/response STT -> decider -> planner -> TTS turn in ``voice_loop``.
The provider is a plain data record; the transport is injected, so core and
tests never open a socket. Keys are read from the environment by NAME only
(following ``config.from_env``), are never stored in the provider record and
are never printed.

Registry notes (researched 2026-12-17):
- ``openrouter`` is the free audio-in default: Nemotron omni accepts audio
  but outputs text only, so a duplex deployment pairs it with a TTS backend.
- ``openai-realtime`` and ``gemini-live`` are cloud WebSocket duplex APIs;
  ``gemini-live`` accepts ``GEMINI_API_KEY`` or ``GOOGLE_API_KEY``.
- ``localhost-moshi`` is the self-hosted open duplex path (Moshi on a local
  server); it is local, needs no key and stays on-device. ``hf-s2s`` is a local
  Hugging Face speech-to-speech server speaking OpenAI Realtime WebSocket events.

Nothing here changes the existing ``voice.REGISTRY`` or licence policy.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Callable, Protocol

from .voice_backends import VoiceBackendError


@dataclass
class RealtimeProvider:
    provider_id: str
    label: str
    transport: str  # "websocket" | "webrtc" | "http"
    model: str
    api_key_env: str | None
    base_url: str
    local: bool = False


PROVIDERS: dict[str, RealtimeProvider] = {
    "openrouter": RealtimeProvider(
        provider_id="openrouter",
        label="OpenRouter (Nemotron omni)",
        transport="websocket",
        # Free audio-in default; outputs text only (pair with TTS for voice out).
        model="nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
        api_key_env="OPENROUTER_API_KEY",
        base_url="wss://openrouter.ai",
    ),
    "openai-realtime": RealtimeProvider(
        provider_id="openai-realtime",
        label="OpenAI Realtime",
        transport="websocket",
        model="gpt-realtime",
        api_key_env="OPENAI_API_KEY",
        base_url="wss://api.openai.com/v1/realtime",
    ),
    "gemini-live": RealtimeProvider(
        provider_id="gemini-live",
        label="Gemini Live",
        transport="websocket",
        model="gemini-live",
        api_key_env="GEMINI_API_KEY",
        base_url="wss://generativelanguage.googleapis.com",
    ),
    "localhost-moshi": RealtimeProvider(
        provider_id="localhost-moshi",
        label="Moshi (self-hosted)",
        transport="websocket",
        model="kyutai/moshiko",
        api_key_env=None,
        base_url="ws://127.0.0.1:8998",
        local=True,
    ),
    "hf-s2s": RealtimeProvider(
        provider_id="hf-s2s",
        label="Hugging Face speech-to-speech (local)",
        transport="websocket",
        model="local-cascade",
        api_key_env=None,
        base_url="ws://127.0.0.1:8765/v1/realtime",
        local=True,
    ),
}

DEFAULT_PROVIDER = "openrouter"

# Accepted alternate environment names, tried only when the primary is unset.
_KEY_FALLBACKS: dict[str, str] = {"GEMINI_API_KEY": "GOOGLE_API_KEY"}


def resolve_provider(requested: str | None, env: dict[str, str] | None = None) -> RealtimeProvider:
    """Resolve a provider id, a unique prefix of one, or None (the default).

    ``env`` is accepted for call-site symmetry with ``check_provider``; the
    choice of provider never depends on secrets.
    """
    if not requested:
        return PROVIDERS[DEFAULT_PROVIDER]
    name = requested.strip().lower()
    if name in PROVIDERS:
        return PROVIDERS[name]
    matches = [pid for pid in PROVIDERS if pid.startswith(name)]
    if len(matches) == 1:
        return PROVIDERS[matches[0]]
    known = ", ".join(sorted(PROVIDERS))
    raise ValueError(f"unknown realtime provider {requested!r}; known: {known}")


def provider_key(provider: RealtimeProvider, env: dict[str, str] | None = None) -> str | None:
    """The provider's API key from the environment, or None. Never printed."""
    if provider.local or provider.api_key_env is None:
        return None
    e = os.environ if env is None else env
    key = e.get(provider.api_key_env)
    if not key:
        fallback = _KEY_FALLBACKS.get(provider.api_key_env)
        key = e.get(fallback) if fallback else None
    return key or None


def check_provider(provider: RealtimeProvider, env: dict[str, str] | None = None) -> tuple[bool, str]:
    """Fail-closed readiness: (False, "missing <ENV>") if a cloud key is absent."""
    if provider.local:
        return True, "local"
    if provider_key(provider, env) is None:
        return False, f"missing {provider.api_key_env}"
    return True, "key present"


class DuplexSession(Protocol):
    """A live full-duplex session: send audio/text, consume events, close."""

    def send_audio(self, frame: bytes) -> None: ...

    def send_text(self, text: str) -> None: ...

    def events(self) -> Iterator[dict]: ...

    def close(self) -> None: ...


class FakeDuplexTransport:
    """Scripted in-memory duplex session for tests: no socket, no audio device.

    ``script`` is a queue of event dicts yielded by ``events()``. When
    ``reply_to_text`` is set, each ``send_text`` appends a copy of it, so a
    test can script a request/response exchange.
    """

    def __init__(self, script: list[dict] | None = None, reply_to_text: dict | None = None) -> None:
        self.script: list[dict] = list(script or [])
        self.reply_to_text = reply_to_text
        self.sent_audio: list[bytes] = []
        self.sent_text: list[str] = []
        self.closed = False

    def send_audio(self, frame: bytes) -> None:
        if self.closed:
            raise RuntimeError("session closed")
        self.sent_audio.append(frame)

    def send_text(self, text: str) -> None:
        if self.closed:
            raise RuntimeError("session closed")
        self.sent_text.append(text)
        if self.reply_to_text is not None:
            self.script.append(dict(self.reply_to_text))

    def events(self) -> Iterator[dict]:
        while self.script and not self.closed:
            yield self.script.pop(0)

    def close(self) -> None:
        self.closed = True


def open_session(
    provider: RealtimeProvider | str | None,
    transport_factory: Callable[[RealtimeProvider], DuplexSession],
    env: dict[str, str] | None = None,
) -> DuplexSession:
    """Open a duplex session through the injected transport, or refuse.

    ``provider`` may be a :class:`RealtimeProvider`, a provider id/prefix, or
    ``None`` for the default. Refuses with ``VoiceBackendError`` when the
    provider is not ready (a cloud provider without its API key); the factory
    is never called then.
    """
    if not isinstance(provider, RealtimeProvider):
        provider = resolve_provider(provider, env)
    ok, detail = check_provider(provider, env)
    if not ok:
        raise VoiceBackendError(
            f"realtime provider {provider.provider_id!r} unavailable: {detail}")
    return transport_factory(provider)
