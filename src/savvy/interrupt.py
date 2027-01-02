"""User-interrupt contract: mouse move, double-Esc, stop button and hotkey.

An interrupt is a fixed, closed vocabulary with one effect: the session stops
before the next actuation, and the interrupt is receipted with
``reason="user_interrupt"``. The signal is a plain ``threading.Event`` so the
same object can be handed to ``NativeLoop(cancel_event=...)``; a pending
approval is never consumed by an interrupt (the token stays unspent and the
session is already stopped).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

from .receipts import ReceiptLog
from .session import SessionMachine

INTERRUPT_SOURCES = ("mouse_move", "double_esc", "stop_button", "hotkey")
REASON_USER_INTERRUPT = "user_interrupt"
INTERRUPT_RECEIPT_KIND = "session.interrupt"
DOUBLE_ESCAPE_WINDOW_S = 0.6


@dataclass(frozen=True)
class InterruptOutcome:
    """One interrupt attempt: whether the session stopped and the receipt."""

    stopped: bool
    source: str
    reason: str
    receipt_hash: str = ""
    state: str = ""

    def to_dict(self) -> dict:
        return {
            "stopped": self.stopped,
            "source": self.source,
            "reason": self.reason,
            "receipt_hash": self.receipt_hash,
            "state": self.state,
        }


def validate_source(source: str) -> str:
    if source not in INTERRUPT_SOURCES:
        raise ValueError(
            f"unknown interrupt source {source!r}: expected one of {INTERRUPT_SOURCES}")
    return source


class InterruptSignal:
    """Latch for the first interrupt source; later triggers are ignored.

    ``event`` is the cancel event shared with a ``NativeLoop``: once set, the
    loop stops before its next actuation. The first source wins so the receipt
    names what actually interrupted the run.
    """

    def __init__(self) -> None:
        self.event = threading.Event()
        self._lock = threading.Lock()
        self._source = ""

    @property
    def triggered(self) -> bool:
        return self.event.is_set()

    @property
    def source(self) -> str:
        return self._source

    def trigger(self, source: str) -> bool:
        """Latch ``source``; True only for the first trigger."""
        validate_source(source)
        with self._lock:
            if self.event.is_set():
                return False
            self._source = source
            self.event.set()
        return True

    def clear(self) -> None:
        with self._lock:
            self._source = ""
            self.event.clear()


class InterruptHandler:
    """Stop the session on the first interrupt and receipt it once."""

    def __init__(
        self,
        machine: SessionMachine,
        signal: InterruptSignal | None = None,
        *,
        receipts: ReceiptLog | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(machine, SessionMachine):
            raise TypeError("machine must be a SessionMachine")
        self.machine = machine
        self.signal = signal if signal is not None else InterruptSignal()
        self.receipts = receipts
        self._now = now or time.time

    def trigger(self, source: str) -> InterruptOutcome:
        """A user interrupt arrived: stop once, receipt once, ignore repeats."""
        validate_source(source)
        if not self.signal.trigger(source):
            return InterruptOutcome(False, source, "already interrupted",
                                    state=self.machine.state.value)
        stopped = self.machine.stop()
        receipt_hash = ""
        if self.receipts is not None:
            record = self.receipts.append(INTERRUPT_RECEIPT_KIND, {
                "reason": REASON_USER_INTERRUPT,
                "source": source,
                "state": self.machine.state.value,
                "ts_ms": int(self._now() * 1000),
            })
            receipt_hash = str(record.get("hash", ""))
        return InterruptOutcome(stopped, source, REASON_USER_INTERRUPT,
                                receipt_hash, self.machine.state.value)


class DoubleEscapeDetector:
    """Two Escape presses inside ``window_s`` are one interrupt.

    A single Escape stays the approval-prompt deny key; only the second press
    within the window reports an interrupt. The window is measured on the
    injected clock (``FakeClock`` in tests).
    """

    def __init__(self, window_s: float = DOUBLE_ESCAPE_WINDOW_S,
                 now: Callable[[], float] | None = None) -> None:
        if not isinstance(window_s, (int, float)) or not window_s > 0:
            raise ValueError("window_s must be positive")
        self.window_s = float(window_s)
        self._now = now or time.monotonic
        self._last_press: float | None = None

    def press_escape(self) -> bool:
        """Record one Escape press; True when it completes a double-Esc."""
        now = float(self._now())
        first = self._last_press
        self._last_press = now
        return first is not None and (now - first) <= self.window_s

    def reset(self) -> None:
        self._last_press = None
