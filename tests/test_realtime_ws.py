"""WebSocket Realtime transport tests: real loopback socket, protocol and gate safety."""
import base64
import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_cdp import OPCODE_CONT, OPCODE_TEXT, accept_key, decode_frame, encode_frame  # noqa: E402
from savvy.gate import Action  # noqa: E402
from savvy.voice_backends import VoiceBackendError  # noqa: E402
from savvy.voice_duplex import DuplexShell, run_duplex  # noqa: E402
from savvy.voice_realtime import resolve_provider  # noqa: E402
from savvy.voice_realtime_ws import (  # noqa: E402
    RealtimeWebSocketSession, open_realtime_websocket, realtime_transport_factory,
)


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, value=None):
        self.calls.append(value)
        return {"ok": True}


class RealtimeServer:
    """Minimal in-process WebSocket server speaking Realtime JSON events."""

    def __init__(self, on_message=None):
        self.on_message = on_message
        self.received = []
        self.headers = {}
        self._lock = threading.Lock()
        self._stop = False
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(2)
        self.listener.settimeout(5.0)
        self.port = self.listener.getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}/v1/realtime"
        self.conn = None
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.listener.accept()
            self.conn = conn
            conn.settimeout(5.0)
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(4096)
            lines = head.decode("latin-1").split("\r\n")
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    self.headers[name.strip().lower()] = value.strip()
            accept = accept_key(self.headers.get("sec-websocket-key", ""))
            conn.sendall((f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            raw = b""
            while not self._stop:
                try:
                    chunk_in = conn.recv(4096)
                    if not chunk_in:
                        break
                    raw += chunk_in
                except OSError:
                    break
                while raw:
                    if len(raw) < 2:
                        break
                    length = raw[1] & 0x7F
                    header_len = 2 + (2 if length == 126 else 8 if length == 127 else 0)
                    masked = bool(raw[1] & 0x80)
                    header_len += 4 if masked else 0
                    plen = length if length < 126 else int.from_bytes(
                        raw[2:4] if length == 126 else raw[2:10], "big")
                    if len(raw) < header_len + plen:
                        break
                    chunk, raw = raw[:header_len + plen], raw[header_len + plen:]
                    frame = decode_frame(chunk)
                    if frame.opcode == 0x8:
                        raise EOFError
                    if frame.opcode != OPCODE_TEXT:
                        continue
                    msg = json.loads(frame.payload.decode("utf-8"))
                    with self._lock:
                        self.received.append(msg)
                    if self.on_message is not None:
                        self.on_message(msg, self)
        except (EOFError, OSError, ValueError):
            pass
        finally:
            if self.conn is not None:
                try:
                    self.conn.close()
                except OSError:
                    pass

    def push(self, event: dict) -> None:
        data = encode_frame(json.dumps(event), OPCODE_TEXT, mask=False)
        with self._lock:
            if self.conn is not None:
                try:
                    self.conn.sendall(data)
                except OSError:
                    pass

    def wait_for(self, predicate, timeout: float = 2.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if predicate(list(self.received)):
                    return True
            time.sleep(0.01)
        return False

    def close(self):
        self._stop = True
        for s in (self.conn, self.listener):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self.thread.join(timeout=2.0)


class FakeWS:
    def __init__(self, events):
        self.events = [json.dumps(e) for e in events]
        self.sent = []
        self.closed = False

    def connect(self):
        return None

    def send_text(self, text):
        self.sent.append(json.loads(text))

    def recv_message(self):
        return self.events.pop(0) if self.events else None

    def close(self):
        self.closed = True


class RawWsServer:
    """Loopback WebSocket server that lets a test write arbitrary frame bytes."""

    def __init__(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.url = f"ws://127.0.0.1:{self.listener.getsockname()[1]}/v1/realtime"
        self.conn = None
        self.accepted = threading.Event()
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        try:
            conn, _ = self.listener.accept()
            self.conn = conn
            conn.settimeout(5.0)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            key = ""
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            conn.sendall((f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept_key(key)}\r\n\r\n").encode())
            self.accepted.set()
        except OSError:
            pass

    def send(self, data):
        self.conn.sendall(data)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
        try:
            self.listener.close()
        except OSError:
            pass
        self.thread.join(timeout=2.0)


class RealtimeTransportTests(unittest.TestCase):
    def test_handshake_session_update_audio_and_text_over_wire(self):
        server = RealtimeServer()
        self.addCleanup(server.close)
        session = open_realtime_websocket(
            "hf-s2s", url=server.url, headers={"Authorization": "Bearer local-test"},
            instructions="Be brief.")
        session.send_audio(b"\x01\x02")
        session.send_text("open settings")
        self.assertTrue(server.wait_for(lambda r: len(r) >= 4), server.received)
        self.assertEqual(server.headers.get("authorization"), "Bearer local-test")
        self.assertEqual(server.received[0]["type"], "session.update")
        audio_in = server.received[0]["session"]["audio"]["input"]
        self.assertNotIn("format", audio_in)  # native 16 kHz local pipeline rate
        self.assertEqual(audio_in["turn_detection"]["type"], "server_vad")
        types = [m["type"] for m in server.received]
        self.assertEqual(types[1:], ["input_audio_buffer.append", "conversation.item.create",
                                     "response.create"])
        self.assertEqual(base64.b64decode(server.received[1]["audio"]), b"\x01\x02")
        self.assertEqual(server.received[2]["item"]["content"][0]["text"], "open settings")
        session.close()
        with self.assertRaises(VoiceBackendError):
            session.send_audio(b"x")

    def test_transcript_delta_accumulation_snapshots_and_completed(self):
        ws = FakeWS([
            {"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "open"},
            {"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": " settings"},
            {"type": "speech_to_speech.input_audio_transcription.snapshot", "item_id": "i1", "transcript": "open the settings"},
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "Open settings."},
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "empty", "transcript": ""},
        ])
        session = RealtimeWebSocketSession("ws://127.0.0.1:9/v1/realtime", ws_factory=lambda: ws)
        self.addCleanup(session.close)
        got = list(session.events())
        self.assertEqual([e["type"] for e in got], ["partial", "partial", "partial", "final"])
        self.assertEqual(got[1]["text"], "open settings")
        self.assertEqual(got[2]["text"], "open the settings")
        self.assertEqual(got[3], {"type": "final", "text": "Open settings."})
        self.assertEqual(ws.sent[0]["type"], "session.update")

    def test_idle_timeout_ends_pump_cleanly_and_socket_stays_open(self):
        class TimeoutWS(FakeWS):
            def recv_message(self):
                if self.events:
                    return super().recv_message()
                raise TimeoutError

        ws = TimeoutWS([{"type": "conversation.item.input_audio_transcription.completed",
                         "item_id": "i1", "transcript": "open settings"}])
        session = RealtimeWebSocketSession("ws://127.0.0.1:9/v1/realtime", ws_factory=lambda: ws, idle_timeout_s=0.05)
        shell = DuplexShell(session, interpret=lambda text: Action(kind="read", text=text))
        result = shell.pump()
        self.assertEqual(result["status"], "planned")
        self.assertFalse(ws.closed)
        self.assertEqual(result["finals"], ["open settings"])

    def test_cloud_key_check_and_provider_protocol_restrictions(self):
        with self.assertRaises(VoiceBackendError) as caught:
            open_realtime_websocket("openai-realtime", env={})
        self.assertIn("OPENAI_API_KEY", str(caught.exception))
        for pid in ("openrouter", "localhost-moshi"):
            with self.assertRaises(VoiceBackendError):
                open_realtime_websocket(pid, env={})
        cloud = open_realtime_websocket("openai-realtime", env={"OPENAI_API_KEY": "sk-secret"})
        self.addCleanup(cloud.close)
        self.assertIn("model=gpt-realtime", cloud.url)
        self.assertEqual(cloud.input_sample_rate, 24000)
        self.assertTrue(cloud.openai_transcription)
        spoof = open_realtime_websocket("openai-realtime", url="wss://openai.com.evil.test/v1/realtime",
                                        env={"OPENAI_API_KEY": "sk-secret"})
        self.assertNotIn("Authorization", spoof._headers)
        spoof.close()
        local = realtime_transport_factory(resolve_provider("hf-s2s"))
        self.assertEqual(local.input_sample_rate, 16000)
        self.assertEqual(local.url, "ws://127.0.0.1:8765/v1/realtime")
        local.close()
        self.assertEqual(resolve_provider("hf-s2s").provider_id, "hf-s2s")
        bad_scheme = open_realtime_websocket("hf-s2s", url="ftp://127.0.0.1/x")
        with self.assertRaises(VoiceBackendError):
            bad_scheme.send_audio(b"x")
        bad_scheme.close()

    def test_handshake_refusal_never_leaks_bearer_token(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def refuse():
            try:
                conn, _ = listener.accept()
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=refuse, daemon=True)
        t.start()
        session = open_realtime_websocket("hf-s2s", url=f"ws://127.0.0.1:{port}/v1/realtime",
                                          headers={"Authorization": "Bearer sk-secret-token"})
        with self.assertRaises(VoiceBackendError) as caught:
            session.send_audio(b"x")
        self.assertNotIn("sk-secret-token", str(caught.exception))
        session.close()
        listener.close()
        t.join(timeout=1.0)

    def test_barge_in_over_real_socket_drops_stale_audio_and_gates_confirm(self):
        def on_message(msg, server):
            if msg["type"] == "input_audio_buffer.append":
                server.push({"type": "response.created", "response": {"id": "r1"}})
                server.push({"type": "response.output_audio.delta", "response_id": "r1", "delta": base64.b64encode(b"OLD").decode()})
                server.push({"type": "input_audio_buffer.speech_started"})
            elif msg["type"] == "response.cancel":
                server.push({"type": "response.output_audio.delta", "response_id": "r1", "delta": base64.b64encode(b"STALE").decode()})
                server.push({"type": "response.done", "response": {"id": "r1", "status": "cancelled"}})
                server.push({"type": "response.created", "response": {"id": "r2"}})
                server.push({"type": "response.output_audio.delta", "response_id": "r2", "delta": base64.b64encode(b"NEW").decode()})
                server.push({"type": "conversation.item.input_audio_transcription.completed", "item_id": "u1", "transcript": "delete file"})

        server = RealtimeServer(on_message=on_message)
        self.addCleanup(server.close)
        session = open_realtime_websocket("hf-s2s", url=server.url)
        played = Recorder()
        act = Recorder()
        shell = DuplexShell(
            session, speak=played, stop_speaking=session.cancel, act=act,
            interpret=lambda _t: Action(kind="click", text="Delete Item Alpha"))
        shell.feed(b"pcm")
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 1, result)
        self.assertEqual(played.calls, [b"OLD", b"NEW"], result)
        self.assertEqual(result["status"], "needs_approval")
        self.assertEqual(act.calls, [])
        self.assertTrue(server.wait_for(
            lambda r: any(m["type"] == "response.cancel" for m in r)))
        session.close()

    def test_server_error_fails_closed_and_run_duplex_closes(self):
        ws = FakeWS([{"type": "error", "error": {"message": "bad"}}])
        session = RealtimeWebSocketSession("ws://127.0.0.1:9/v1/realtime", ws_factory=lambda: ws)
        result = DuplexShell(session, interpret=lambda _t: None).pump()
        self.assertEqual(result["status"], "error")
        self.assertFalse(ws.closed)
        session.close()
        self.assertTrue(ws.closed)

        class FakeDuplex:
            def __init__(self):
                self.closed = False

            def send_audio(self, frame):
                pass

            def send_text(self, text):
                pass

            def events(self):
                yield {"type": "closed"}

            def close(self):
                self.closed = True

        fake = FakeDuplex()
        out = run_duplex("hf-s2s", lambda _p: fake)
        self.assertEqual(out["status"], "ok")
        self.assertTrue(fake.closed)

    def test_idle_timeout_mid_frame_keeps_the_stream_in_sync(self):
        server = RawWsServer()
        self.addCleanup(server.close)
        session = open_realtime_websocket("hf-s2s", url=server.url, idle_timeout_s=0.3)
        self.addCleanup(session.close)
        session.send_audio(b"x")
        self.assertTrue(server.accepted.wait(2.0))
        frame = encode_frame(json.dumps({
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "u1", "transcript": "after timeout"}), OPCODE_TEXT, mask=False)
        server.send(frame[:5])
        self.assertEqual(list(session.events()), [])
        server.send(frame[5:])
        self.assertEqual(list(session.events()), [{"type": "final", "text": "after timeout"}])

    def test_idle_timeout_between_fragments_keeps_the_message(self):
        server = RawWsServer()
        self.addCleanup(server.close)
        session = open_realtime_websocket("hf-s2s", url=server.url, idle_timeout_s=0.3)
        self.addCleanup(session.close)
        session.send_audio(b"x")
        self.assertTrue(server.accepted.wait(2.0))
        payload = json.dumps({
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "u1", "transcript": "fragments survive"}).encode()
        server.send(encode_frame(payload[:10], OPCODE_TEXT, fin=False, mask=False))
        self.assertEqual(list(session.events()), [])
        server.send(encode_frame(payload[10:], OPCODE_CONT, fin=True, mask=False))
        self.assertEqual(list(session.events()), [{"type": "final", "text": "fragments survive"}])

    def test_concurrent_first_sends_open_a_single_connection(self):
        created = []

        class SlowWS(FakeWS):
            def connect(self):
                created.append(self)
                time.sleep(0.05)

        session = RealtimeWebSocketSession("ws://127.0.0.1:9/v1/realtime",
                                           ws_factory=lambda: SlowWS([]))
        self.addCleanup(session.close)
        barrier = threading.Barrier(8)
        errors = []

        def worker():
            try:
                barrier.wait()
                session.send_audio(b"x")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(created), 1)
        self.assertEqual([m["type"] for m in created[0].sent],
                         ["session.update"] + ["input_audio_buffer.append"] * 8)

    def test_completed_response_done_is_emitted_and_clears_playback(self):
        events = [
            {"type": "response.created", "response": {"id": "r1"}},
            {"type": "response.output_audio.delta", "response_id": "r1",
             "delta": base64.b64encode(b"abc").decode()},
            {"type": "response.done", "response": {"id": "r1", "status": "completed"}},
            {"type": "input_audio_buffer.speech_started"},
            {"type": "partial", "text": "stop"},
        ]
        ws = FakeWS(events)
        session = RealtimeWebSocketSession("ws://127.0.0.1:9/v1/realtime", ws_factory=lambda: ws)
        self.addCleanup(session.close)
        got = list(session.events())
        self.assertEqual(got[0], {"type": "audio", "data": b"abc", "turn": "r1"})
        self.assertEqual(got[1], {"type": "response_done", "turn": "r1", "status": "completed"})

        played = Recorder()
        stop = Recorder()
        shell = DuplexShell(
            RealtimeWebSocketSession("ws://127.0.0.1:9/v1/realtime", ws_factory=lambda: FakeWS(events)),
            speak=played, stop_speaking=stop, interpret=lambda _t: None)
        result = shell.pump()
        self.assertEqual(result["barge_ins"], 0, result)
        self.assertEqual(stop.calls, [])
        self.assertFalse(shell._speaking)


if __name__ == "__main__":
    unittest.main()
