"""Dictation as a first-class mode: hold-to-talk or toggle, STT, guarded sinks.

Dictation is the Handy/Hex pattern: capture speech while a key is held (HOLD)
or between two presses (TOGGLE), transcribe, then deliver the transcript to a
sink. Delivery is the dangerous half, so every sink that touches the real
desktop goes through :func:`savvy.gate.classify` first and refuses -- with a
named reason and no output -- credential text, destructive/spend surfaces and
password-like focused controls.

The session is dependency-injected (capture, STT and sink are protocols), so
it runs with fakes, no audio device and no real desktop.
"""
from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Protocol

from .gate import Action, GateDecision, Risk, classify
from .voice_loop import Capture, STT

#: 100 ms of 16 kHz mono PCM16 at a time; the device dictates the exact chunk.
CHUNK_BYTES = 3200
#: Receipts keep at most this many characters of transcript.
RECEIPT_TEXT_LIMIT = 200
#: A sink result starting with this prefix means "nothing was typed".
REFUSAL_PREFIX = "refused: "


class DictationMode(Enum):
    HOLD = "hold"      # push-to-talk: start on press, stop on release
    TOGGLE = "toggle"  # two presses: start, then stop


@dataclass
class DictationConfig:
    """Mode plus the bounds every dictation session runs under."""

    mode: DictationMode = DictationMode.HOLD
    max_seconds: float = 60.0
    paste_delay_ms: int = 0
    language: str = "en"


class DictationSink(Protocol):
    """Where a transcript goes. Returns a short receipt line, never the text."""

    def write(self, text: str) -> str: ...


@dataclass
class DictationResult:
    """One dictation turn; ``to_receipt`` keeps it media-free and short."""

    text: str = ""
    seconds: float = 0.0
    sink_result: str = ""
    refused_reason: str = ""

    @property
    def refused(self) -> bool:
        return bool(self.refused_reason)

    def to_receipt(self) -> dict:
        return {
            "chars": len(self.text),
            "truncated": len(self.text) > RECEIPT_TEXT_LIMIT,
            "text_preview": self.text[:RECEIPT_TEXT_LIMIT],
            "seconds": round(float(self.seconds), 3),
            "sink_result": self.sink_result,
            "refused_reason": self.refused_reason,
        }


def refusal_reason(sink_result: str) -> str:
    """The named reason carried by a refusing sink result, else ``""``."""
    if isinstance(sink_result, str) and sink_result.startswith(REFUSAL_PREFIX):
        return sink_result[len(REFUSAL_PREFIX):]
    return ""


def _refused(reason: str) -> str:
    return REFUSAL_PREFIX + reason


def _gate_typing(text: str) -> tuple[Risk, GateDecision, str]:
    """Classify text exactly as the actuator's typing path does."""
    return classify(Action(kind="type", text=text))


# -- sinks -------------------------------------------------------------------


class DryRunSink:
    """Records and announces the transcript; types nothing (the safe default)."""

    def __init__(self) -> None:
        self.writes: list[str] = []

    def write(self, text: str) -> str:
        self.writes.append(text)
        print(f"would type: {text}")
        return f"dry-run: would type {len(text)} chars"


class Runner(Protocol):
    """Argv runner with optional stdin (``clip`` reads the text from stdin)."""

    def run(self, argv: list[str], timeout_s: int, stdin_text: str = "") -> tuple[int, str, str]: ...


class SubprocessRunner:
    """Real runner: argv list only, no shell, bounded timeout, never raises."""

    def run(self, argv: list[str], timeout_s: int, stdin_text: str = "") -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                argv,
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return 124, "", "timeout"
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, "", str(exc)
        return proc.returncode, proc.stdout or "", proc.stderr or ""


class ClipboardSink:
    """Copies the transcript to the Windows clipboard through ``clip``.

    The gate runs first: credential text is refused instead of copied. The
    runner is injectable so tests never touch the real clipboard.
    """

    def __init__(self, runner: Runner | None = None, timeout_s: int = 10) -> None:
        self.runner: Runner = runner if runner is not None else SubprocessRunner()
        self.timeout_s = timeout_s

    def write(self, text: str) -> str:
        if not text:
            return "clipboard: nothing to copy"
        _risk, decision, gate_reason = _gate_typing(text)
        if decision is GateDecision.BLOCK:
            return _refused(gate_reason)
        exit_code, _stdout, stderr = self.runner.run(["clip"], self.timeout_s, text)
        if exit_code != 0:
            detail = stderr.strip() or f"exit {exit_code}"
            return _refused(f"clip failed: {detail}")
        return f"clipboard: copied {len(text)} chars"


class UiaTransport(Protocol):
    """The minimal UIA ability UiaTypeSink needs; the driver itself is read-only.

    ``focused_element`` returns the driver's flat element dict
    (``ref``/``role``/``name``/``enabled``/...) and should include
    ``is_password`` when it can read ``IsPasswordProperty``. ``type_text``
    performs the actual input and returns whether it succeeded.
    """

    def focused_element(self) -> dict | None: ...

    def type_text(self, ref: int, text: str) -> bool: ...


_EDITABLE_ROLES = frozenset({"edit", "document", "text", "combobox", "richedit"})
_PASSWORD_NAME_WORDS = frozenset({
    "password", "passwd", "passphrase", "passcode", "pin", "otp", "secret", "cvv", "token",
})


def looks_like_password_field(element: dict) -> bool:
    """Fail closed on anything that reads like a secure field.

    UIA exposes the real answer as ``IsPasswordProperty``; when the transport
    carries it as ``is_password`` it wins. Otherwise the role and name are
    matched against the usual password-box vocabulary.
    """
    value = element.get("is_password")
    if value is True or value in (1, "1", "true", "True"):
        return True
    role = str(element.get("role", "")).casefold()
    if "password" in role:
        return True
    words = set(re.findall(r"[a-z0-9]+", str(element.get("name", "")).casefold()))
    return bool(words & _PASSWORD_NAME_WORDS)


def _editable(element: dict) -> bool:
    role = str(element.get("role", "")).casefold()
    return role in _EDITABLE_ROLES and element.get("enabled") is not False


class UiaTypeSink:
    """Types the transcript into the focused editable control, or refuses.

    Refusal (named reason, nothing typed) covers: gate BLOCK (credentials,
    hard rules), DESTRUCTIVE/SPEND surfaces (payment, send, delete), a
    password-like or non-editable focused element, and a transport failure.
    """

    def __init__(self, transport: UiaTransport) -> None:
        self.transport = transport

    def write(self, text: str) -> str:
        if not text:
            return "uia: nothing to type"
        risk, decision, gate_reason = _gate_typing(text)
        if decision is GateDecision.BLOCK:
            return _refused(gate_reason)
        if risk in (Risk.DESTRUCTIVE, Risk.SPEND):
            return _refused(f"{risk.value} text is never typed by an agent")
        element = self.transport.focused_element()
        if not element:
            return _refused("no focused element")
        if looks_like_password_field(element):
            return _refused("focused control is a password/secure field")
        if not _editable(element):
            role = element.get("role", "unknown")
            return _refused(f"focused element is not an editable control ({role})")
        ref = element.get("ref")
        if not isinstance(ref, int) or isinstance(ref, bool):
            return _refused("focused element has no usable ref")
        if not self.transport.type_text(ref, text):
            return _refused("uia could not type into the focused element")
        role = element.get("role", "control")
        return f"uia: typed {len(text)} chars into {role} #{ref}"


# -- session -----------------------------------------------------------------


class DictationSession:
    """One dictation turn wired from injected parts.

    ``capture`` is the raw microphone source, ``stt`` anything with
    ``transcribe_partial(audio) -> str``, ``sink`` a :class:`DictationSink`.
    Audio is drained from ``capture.read`` in a loop bounded by
    ``config.max_seconds``; an empty or failed transcript never reaches the
    sink. ``clock`` and ``sleep`` are injectable so tests stay instant.
    """

    def __init__(
        self,
        capture: Capture,
        stt: STT,
        sink: DictationSink,
        config: DictationConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.capture = capture
        self.stt = stt
        self.sink = sink
        self.config = config if config is not None else DictationConfig()
        self._clock = clock
        self._sleep = sleep
        self._active = False
        self._stop_requested = False
        self._started_at = 0.0
        self._audio = bytearray()
        self._capped = False
        self.last_result: DictationResult | None = None

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> None:
        """Begin a turn; a second start while active is a no-op."""
        if self._active:
            return
        self._active = True
        self._stop_requested = False
        self._started_at = self._clock()
        self._audio = bytearray()
        self._capped = False

    def _elapsed(self) -> float:
        return max(0.0, self._clock() - self._started_at)

    def _capture_until_stop(self) -> None:
        while not self._stop_requested:
            if self._elapsed() >= self.config.max_seconds:
                self._capped = True
                break
            chunk = self.capture.read(CHUNK_BYTES)
            if not chunk:
                break
            self._audio += chunk

    def stop(self) -> DictationResult:
        """End the turn: transcribe, then hand the text to the sink."""
        if not self._active:
            return self._record(DictationResult(refused_reason="not recording"))
        try:
            self._capture_until_stop()
        except Exception as exc:  # a dead device must not take the caller down
            self._active = False
            self._stop_requested = True
            return self._record(DictationResult(
                refused_reason=f"capture failed: {type(exc).__name__}: {exc}"))
        self._stop_requested = True
        seconds = round(min(self._elapsed(), self.config.max_seconds), 3)
        self._active = False
        try:
            text = (self.stt.transcribe_partial(bytes(self._audio)) or "").strip()
        except Exception as exc:
            return self._record(DictationResult(
                seconds=seconds,
                refused_reason=f"stt failed: {type(exc).__name__}: {exc}"))
        if not text:
            return self._record(DictationResult(seconds=seconds))
        if self.config.paste_delay_ms > 0:
            self._sleep(self.config.paste_delay_ms / 1000.0)
        sink_result = self.sink.write(text)
        return self._record(DictationResult(
            text=text,
            seconds=seconds,
            sink_result=sink_result,
            refused_reason=refusal_reason(sink_result),
        ))

    def push_to_talk(self, pressed: bool) -> DictationResult | None:
        """HOLD mode: press starts, release stops and returns the result."""
        if self.config.mode is not DictationMode.HOLD:
            return None
        if pressed:
            self.start()
            return None
        return self.stop()

    def toggle(self) -> DictationResult | None:
        """TOGGLE mode: the first press starts, the second returns the result."""
        if self.config.mode is not DictationMode.TOGGLE:
            return None
        if not self._active:
            self.start()
            return None
        return self.stop()

    def _record(self, result: DictationResult) -> DictationResult:
        self.last_result = result
        return result
