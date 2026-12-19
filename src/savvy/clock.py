"""Injectable clock, RNG and sleeper seams (stdlib only).

Replay and receipt timestamps must never read ambient wall-clock time or
``os.urandom`` directly: both are nondeterministic and would make a
re-executed workflow hash differently. Core code takes a :class:`Clock`, an
:class:`Rng` and a :class:`Sleeper`; production uses the ``System*`` defaults
and deterministic tests/replay use :class:`FakeClock`, :class:`SeededRng`
and :class:`FakeSleeper`.

``FakeClock`` is monotonic by construction: a prescribed tick list that
moves backwards raises :class:`ClockError` on read, and ``step`` may not be
negative.
"""
from __future__ import annotations

import os
import random
import time
from typing import Protocol


class ClockError(ValueError):
    """A clock read or advance moved backwards or was malformed."""


class Clock(Protocol):
    def now_ms(self) -> int: ...

    def monotonic_ns(self) -> int: ...


class SystemClock:
    """Wall-clock milliseconds plus monotonic nanoseconds (production default)."""

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


class FakeClock:
    """Deterministic clock driven by an integer start or a list of ticks.

    ``FakeClock(0)`` returns ``0, 1, 2, ...`` (advancing by ``step`` on each
    read). ``FakeClock([0, 10, 20])`` returns those values in order and holds
    the last one once the list is exhausted. A decreasing tick list raises
    :class:`ClockError` when the backwards tick is read. ``advance(ms)`` moves
    the clock forward (used by :class:`FakeSleeper`) and rejects negatives.
    """

    def __init__(self, ticks: list[int] | tuple[int, ...] | int = 0, step: int = 1) -> None:
        if isinstance(step, bool) or not isinstance(step, int) or step < 0:
            raise ClockError("step must be a non-negative integer")
        self.step = step
        if isinstance(ticks, (list, tuple)):
            if not ticks:
                raise ValueError("ticks must not be empty")
            for value in ticks:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise TypeError("ticks must be integers")
            self._ticks: list[int] | None = [int(v) for v in ticks]
            self._index = 0
            self._current = self._ticks[0]
        elif isinstance(ticks, int) and not isinstance(ticks, bool):
            self._ticks = None
            self._index = 0
            self._current = ticks
        else:
            raise TypeError("ticks must be an int or a list of ints")
        self._last: int | None = None

    def now_ms(self) -> int:
        if self._ticks is not None:
            if self._index < len(self._ticks):
                value = self._ticks[self._index]
                self._index += 1
            else:
                value = self._ticks[-1]
            if self._last is not None and value < self._last:
                raise ClockError(f"fake clock moved backwards: {self._last} -> {value}")
            self._last = value
            self._current = value
            return value
        value = self._current
        self._last = value
        self._current = value + self.step
        return value

    def monotonic_ns(self) -> int:
        return self._current * 1_000_000

    def advance(self, delta_ms: int) -> None:
        if isinstance(delta_ms, bool) or not isinstance(delta_ms, int) or delta_ms < 0:
            raise ClockError("advance must be a non-negative integer")
        self._current += delta_ms
        if self._last is not None:
            self._last += delta_ms
        if self._ticks is not None:
            self._ticks[self._index:] = [v + delta_ms for v in self._ticks[self._index:]]


class Rng(Protocol):
    def randbytes(self, n: int) -> bytes: ...


class SystemRng:
    """Ambient cryptographic randomness (IDs/nonces/jitter only, never keys)."""

    def __init__(self) -> None:
        self.draws = 0

    def randbytes(self, n: int) -> bytes:
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError("randbytes length must be a non-negative integer")
        self.draws += 1
        return os.urandom(n)


class SeededRng:
    """Deterministic RNG backed by ``random.Random(seed).randbytes``."""

    def __init__(self, seed: int = 0) -> None:
        self.seed = seed
        self._random = random.Random(seed)
        self.draws = 0

    def randbytes(self, n: int) -> bytes:
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError("randbytes length must be a non-negative integer")
        self.draws += 1
        return self._random.randbytes(n)


class Sleeper(Protocol):
    def sleep_ms(self, n: int) -> None: ...


class SystemSleeper:
    """Wall-clock sleeper for production polling loops."""

    def sleep_ms(self, n: int) -> None:
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError("sleep_ms must be a non-negative integer")
        time.sleep(n / 1000.0)


class FakeSleeper:
    """Deterministic sleeper that advances a :class:`FakeClock` and records calls."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sleeps: list[int] = []

    def sleep_ms(self, n: int) -> None:
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError("sleep_ms must be a non-negative integer")
        self.sleeps.append(n)
        self.clock.advance(n)
