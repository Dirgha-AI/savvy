"""WebSocket transport for OpenAI Realtime-compatible duplex endpoints.

Implements ``DuplexSession`` over RFC 6455 (``ws://`` and ``wss://`` with TLS and
bearer auth) for OpenAI Realtime and local OpenAI-Realtime servers such as
Hugging Face ``speech-to-speech`` (``ws://127.0.0.1:8765/v1/realtime``, id ``hf-s2s``).
``send_audio`` sends PCM16 at ``input_sample_rate`` (24 kHz OpenAI, 16 kHz local
default); ``events`` yields ``partial``, ``final``, ``audio`` (tagged with
``turn=response_id``), ``speech_started``, ``response_done`` (completed
responses) and ``audio_stop`` (cancelled responses).
Pass ``stop_speaking=session.cancel`` to ``DuplexShell`` so barge-in cancels the
active response and drops further audio from cancelled responses. Idle timeouts
end ``events()`` cleanly without closing the socket so ``pump()`` can repeat.
Only ``openai-realtime`` and ``hf-s2s`` are accepted without an explicit ``url``
(Moshi and OpenRouter do not speak OpenAI Realtime JSON events). API keys come
from environment variable names only and never appear in error strings.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import threading
import urllib.parse
from collections.abc import Iterator
from typing import Any, Callable

from .browser_cdp import (
    OPCODE_BINARY, OPCODE_CLOSE, OPCODE_CONT, OPCODE_PING, OPCODE_PONG, OPCODE_TEXT,
    accept_key, encode_frame,
)
from .voice_backends import VoiceBackendError
from .voice_realtime import DuplexSession, RealtimeProvider, provider_key, resolve_provider

MAX_FRAME_BYTES = 1024 * 1024
OPENAI_TRANSCRIPTION_MODEL = "gpt-4o-mini-transcribe"
SUPPORTED_PROVIDER_IDS = ("openai-realtime", "hf-s2s")


class _WebSocketClient:
    """Small RFC 6455 client with TLS and custom headers, stdlib only."""

    def __init__(self, url: str, *, headers: dict[str, str] | None = None,
                 timeout: float = 10.0, ssl_context: ssl.SSLContext | None = None) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise VoiceBackendError(f"realtime websocket url must use ws or wss, got {parts.scheme!r}")
        if not parts.hostname:
            raise VoiceBackendError("realtime websocket url has no host")
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = parts.path or "/"
        self.path = f"{path}?{parts.query}" if parts.query else path
        self.secure = parts.scheme == "wss"
        self.headers = dict(headers or {})
        self.timeout = float(timeout)
        self.ssl_context = ssl_context
        self.sock: socket.socket | None = None
        self._buf = bytearray()
        self._fragments: list[bytes] | None = None
        self._send_lock = threading.Lock()

    def connect(self) -> None:
        if self.sock is not None:
            return
        default_port = 443 if self.secure else 80
        try:
            sock = socket.create_connection((self.host, self.port), self.timeout)
            sock.settimeout(self.timeout)
            if self.secure:
                ctx = self.ssl_context or ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=self.host)
            sock.settimeout(self.timeout)
        except OSError as exc:
            raise VoiceBackendError(f"cannot connect to {self.host}:{self.port} ({type(exc).__name__})") from exc
        self.sock = sock
        host_header = self.host if self.port == default_port else f"{self.host}:{self.port}"
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"GET {self.path} HTTP/1.1", f"Host: {host_header}", "Upgrade: websocket",
            "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13",
        ]
        for name, value in self.headers.items():
            if "\r" in name or "\n" in value or ":" in name:
                raise VoiceBackendError("invalid websocket header")
            lines.append(f"{name}: {value}")
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            head = self._read_until(b"\r\n\r\n").decode("latin-1").split("\r\n")
        except (OSError, TimeoutError) as exc:
            self.close()
            raise VoiceBackendError(f"websocket handshake failed: {type(exc).__name__}") from exc
        status = head[0] if head else ""
        if " 101 " not in status and not status.endswith(" 101"):
            self.close()
            raise VoiceBackendError(f"websocket handshake refused: {status!r}")
        accept = ""
        for line in head[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "sec-websocket-accept":
                accept = value.strip()
        if accept != accept_key(key):
            self.close()
            raise VoiceBackendError("websocket handshake accept mismatch")

    def _read_more(self) -> None:
        if self.sock is None:
            raise VoiceBackendError("websocket is closed")
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError("peer closed")
        self._buf.extend(chunk)

    def _read_until(self, marker: bytes) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx >= 0:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            self._read_more()

    def _send(self, data: bytes) -> None:
        with self._send_lock:
            if self.sock is None:
                raise VoiceBackendError("websocket is not connected")
            try:
                self.sock.sendall(data)
            except OSError as exc:
                raise VoiceBackendError("websocket send failed") from exc

    def send_text(self, text: str) -> None:
        self._send(encode_frame(text, OPCODE_TEXT))

    def _frame(self) -> tuple[bool, int, bytes]:
        """Parse one complete frame; buffered bytes stay intact until it is whole."""
        while True:
            buf = self._buf
            if len(buf) >= 2:
                b0, b1 = buf[0], buf[1]
                length = b1 & 0x7F
                masked = bool(b1 & 0x80)
                offset = 2
                if length == 126:
                    if len(buf) >= 4:
                        length = struct.unpack("!H", buf[2:4])[0]
                        offset = 4
                    else:
                        length = None
                elif length == 127:
                    if len(buf) >= 10:
                        length = struct.unpack("!Q", buf[2:10])[0]
                        offset = 10
                    else:
                        length = None
                if length is not None:
                    if length > MAX_FRAME_BYTES:
                        raise VoiceBackendError("websocket frame exceeds size limit")
                    key_len = 4 if masked else 0
                    total = offset + key_len + length
                    if len(buf) >= total:
                        fin = bool(b0 & 0x80)
                        opcode = b0 & 0x0F
                        key = bytes(buf[offset:offset + key_len])
                        payload = bytes(buf[offset + key_len:total])
                        del buf[:total]
                        if masked:
                            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
                        return fin, opcode, payload
            try:
                self._read_more()
            except EOFError:
                return False, OPCODE_CLOSE, b""

    def set_timeout(self, seconds: float) -> None:
        if self.sock is not None:
            self.sock.settimeout(seconds)

    def recv_message(self) -> str | None:
        """Next complete text/binary message, ``None`` on close, or TimeoutError on idle."""
        while True:
            try:
                fin, opcode, payload = self._frame()
            except TimeoutError:
                raise
            except OSError as exc:
                raise VoiceBackendError("websocket read failed") from exc
            if opcode == OPCODE_PING:
                self._send(encode_frame(payload, OPCODE_PONG))
                continue
            if opcode == OPCODE_PONG:
                continue
            if opcode == OPCODE_CLOSE:
                self._fragments = None
                return None
            if opcode in (OPCODE_TEXT, OPCODE_BINARY):
                self._fragments = [payload]
            elif opcode == OPCODE_CONT and self._fragments:
                self._fragments.append(payload)
            else:
                raise VoiceBackendError("invalid websocket frame sequence")
            if sum(len(c) for c in self._fragments) > MAX_FRAME_BYTES:
                self._fragments = None
                raise VoiceBackendError("websocket message exceeds size limit")
            if fin:
                data = b"".join(self._fragments)
                self._fragments = None
                return data.decode("utf-8", "replace")

    def close(self) -> None:
        with self._send_lock:
            sock, self.sock = self.sock, None
            if sock is None:
                return
            self._fragments = None
            try:
                sock.sendall(encode_frame(b"", OPCODE_CLOSE))
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class RealtimeWebSocketSession:
    """A live ``DuplexSession`` over an OpenAI Realtime-compatible WebSocket."""

    def __init__(self, url: str, *, headers: dict[str, str] | None = None,
                 instructions: str | None = None, sample_rate: int = 24000,
                 openai_transcription: bool = False, interrupt_response: bool = True,
                 idle_timeout_s: float = 30.0, connect_timeout_s: float = 10.0,
                 ssl_context: ssl.SSLContext | None = None,
                 ws_factory: Callable[..., Any] | None = None) -> None:
        if int(sample_rate) not in (16000, 24000):
            raise ValueError("sample_rate must be 16000 (local) or 24000 (OpenAI)")
        if float(idle_timeout_s) <= 0:
            raise ValueError("idle_timeout_s must be positive")
        self.url = url
        self.instructions = instructions
        self.input_sample_rate = int(sample_rate)
        self.openai_transcription = bool(openai_transcription)
        self.interrupt_response = bool(interrupt_response)
        self.idle_timeout_s = float(idle_timeout_s)
        self.connect_timeout_s = float(connect_timeout_s)
        self._headers = dict(headers or {})
        self._ssl_context = ssl_context
        self._ws_factory = ws_factory
        self._ws = None
        self._closed = False
        self._transcripts: dict[str, str] = {}
        self._active_response = ""
        self._cancelled: set[str] = set()
        self._send_lock = threading.RLock()

    def _session_update(self) -> dict:
        audio_in: dict[str, Any] = {
            "turn_detection": {"type": "server_vad", "interrupt_response": self.interrupt_response},
        }
        audio_out: dict[str, Any] = {}
        if self.input_sample_rate == 24000:
            fmt = {"type": "audio/pcm", "rate": 24000}
            audio_in["format"] = fmt
            audio_out["format"] = dict(fmt)
        if self.openai_transcription:
            audio_in["transcription"] = {"model": OPENAI_TRANSCRIPTION_MODEL}
        session: dict[str, Any] = {
            "type": "realtime", "audio": {"input": audio_in, "output": audio_out},
        }
        if self.instructions:
            session["instructions"] = self.instructions
        return {"type": "session.update", "session": session}

    def _ensure_connected(self) -> None:
        with self._send_lock:
            if self._closed:
                raise VoiceBackendError("realtime session is closed")
            if self._ws is not None:
                return
            if self._ws_factory is not None:
                ws = self._ws_factory()
            else:
                ws = _WebSocketClient(
                    self.url, headers=self._headers, timeout=self.connect_timeout_s,
                    ssl_context=self._ssl_context)
            try:
                ws.connect()
                ws.send_text(json.dumps(self._session_update()))
            except VoiceBackendError:
                ws.close()
                raise
            except Exception as exc:
                ws.close()
                raise VoiceBackendError(f"realtime websocket setup failed ({type(exc).__name__})") from exc
            self._ws = ws

    def _send_event(self, payload: dict) -> None:
        with self._send_lock:
            self._ensure_connected()
            try:
                self._ws.send_text(json.dumps(payload))
            except VoiceBackendError:
                raise
            except Exception as exc:
                raise VoiceBackendError("realtime websocket send failed") from exc

    def send_audio(self, frame: bytes) -> None:
        if not isinstance(frame, (bytes, bytearray)):
            raise ValueError("audio frame must be bytes")
        if len(frame) > MAX_FRAME_BYTES:
            raise ValueError("audio frame too large")
        self._send_event({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(bytes(frame)).decode("ascii"),
        })

    def send_text(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be non-empty")
        self._send_event({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": text[:4000]}]},
        })
        self._send_event({"type": "response.create"})

    def cancel(self) -> bool:
        """Cancel the active response; safe to pass as ``stop_speaking``."""
        rid = self._active_response
        if not rid or rid in self._cancelled or self._closed:
            return False
        self._cancelled.add(rid)
        try:
            self._send_event({"type": "response.cancel"})
        except VoiceBackendError:
            return False
        return True

    def events(self) -> Iterator[dict]:
        self._ensure_connected()
        while not self._closed:
            try:
                if hasattr(self._ws, "set_timeout"):
                    self._ws.set_timeout(self.idle_timeout_s)
                raw = self._ws.recv_message()
            except TimeoutError:
                return
            except EOFError:
                return
            except VoiceBackendError:
                yield {"type": "error"}
                return
            if raw is None:
                return
            try:
                event = json.loads(raw)
            except ValueError:
                yield {"type": "error"}
                return
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type") or "")
            item_id = str(event.get("item_id") or "")
            if kind == "conversation.item.input_audio_transcription.delta":
                text = (self._transcripts.get(item_id, "") + str(event.get("delta") or ""))
                self._transcripts[item_id] = text
                if text.strip():
                    yield {"type": "partial", "text": text, "item_id": item_id}
            elif kind == "speech_to_speech.input_audio_transcription.snapshot":
                text = str(event.get("transcript") or "")
                self._transcripts[item_id] = text
                if text.strip():
                    yield {"type": "partial", "text": text, "item_id": item_id}
            elif kind == "conversation.item.input_audio_transcription.completed":
                text = str(event.get("transcript") or "").strip()
                self._transcripts.pop(item_id, None)
                if text:
                    yield {"type": "final", "text": text}
            elif kind == "response.created":
                response = event.get("response") or {}
                self._active_response = str(response.get("id") or "") if isinstance(response, dict) else ""
            elif kind == "response.output_audio.delta":
                rid = str(event.get("response_id") or self._active_response or "")
                if rid and rid in self._cancelled:
                    continue
                try:
                    data = base64.b64decode(str(event.get("delta") or ""), validate=True)
                except ValueError:
                    yield {"type": "error"}
                    return
                yield {"type": "audio", "data": data, "turn": rid}
            elif kind == "input_audio_buffer.speech_started":
                if self.interrupt_response:
                    self.cancel()
                yield {"type": "speech_started"}
            elif kind == "response.done":
                response = event.get("response") or {}
                rid = str(response.get("id") or self._active_response) if isinstance(response, dict) else self._active_response
                status = str(response.get("status") or "") if isinstance(response, dict) else ""
                if rid == self._active_response:
                    self._active_response = ""
                if rid in self._cancelled or status == "cancelled":
                    self._cancelled.discard(rid)
                    yield {"type": "audio_stop", "turn": rid}
                else:
                    yield {"type": "response_done", "turn": rid, "status": status or "completed"}
            elif kind == "error":
                yield {"type": "error"}
                return

    def close(self) -> None:
        with self._send_lock:
            self._closed = True
            ws, self._ws = self._ws, None
            if ws is not None:
                ws.close()


def open_realtime_websocket(provider: RealtimeProvider | str | None = None, *,
                            url: str | None = None, env: dict[str, str] | None = None,
                            instructions: str | None = None,
                            **kwargs: Any) -> RealtimeWebSocketSession:
    """Build a fail-closed WebSocket session, checking keys before connecting."""
    resolved = provider if isinstance(provider, RealtimeProvider) else resolve_provider(provider, env)
    if url is None and resolved.provider_id not in SUPPORTED_PROVIDER_IDS:
        raise VoiceBackendError(
            f"realtime provider {resolved.provider_id!r} does not speak OpenAI Realtime; "
            f"supported: {', '.join(SUPPORTED_PROVIDER_IDS)} (or pass an explicit compatible url)")
    api_key = provider_key(resolved, env)
    if not resolved.local and not api_key and url is None:
        raise VoiceBackendError(
            f"realtime provider {resolved.provider_id!r} unavailable: missing {resolved.api_key_env}")
    endpoint = url or resolved.base_url
    parts = urllib.parse.urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    openai_cloud = (resolved.provider_id == "openai-realtime" and parts.scheme == "wss"
                    and (host == "openai.com" or host.endswith(".openai.com")))
    if resolved.provider_id == "openai-realtime" and url is None:
        sep = "&" if "?" in endpoint else "?"
        endpoint = f"{endpoint}{sep}model={urllib.parse.quote(resolved.model)}"
    headers: dict[str, str] = {}
    if openai_cloud:
        if not api_key:
            raise VoiceBackendError("realtime provider 'openai-realtime' unavailable: missing OPENAI_API_KEY")
        headers["Authorization"] = f"Bearer {api_key}"
    user_headers = kwargs.pop("headers", None)
    headers.update(dict(user_headers or {}))
    kwargs.setdefault("sample_rate", 24000 if openai_cloud else 16000)
    kwargs.setdefault("openai_transcription", openai_cloud)
    return RealtimeWebSocketSession(endpoint, headers=headers, instructions=instructions, **kwargs)


def realtime_transport_factory(provider: RealtimeProvider) -> DuplexSession:
    """Factory for ``run_duplex``: ``run_duplex("hf-s2s", realtime_transport_factory)``."""
    return open_realtime_websocket(provider, env=dict(os.environ))


__all__ = ["OPENAI_TRANSCRIPTION_MODEL", "RealtimeWebSocketSession",
           "SUPPORTED_PROVIDER_IDS", "open_realtime_websocket", "realtime_transport_factory"]
