"""Clock, RNG and sleeper seam tests: determinism and monotonic fail-closed."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.clock import (  # noqa: E402
    ClockError,
    FakeClock,
    FakeSleeper,
    SeededRng,
    SystemClock,
    SystemRng,
    SystemSleeper,
)


class FakeClockTests(unittest.TestCase):
    def test_int_mode_advances_by_step(self):
        clock = FakeClock(0)
        self.assertEqual([clock.now_ms() for _ in range(4)], [0, 1, 2, 3])
        clock = FakeClock(10, step=5)
        self.assertEqual([clock.now_ms() for _ in range(3)], [10, 15, 20])

    def test_list_mode_returns_ticks_then_holds_last(self):
        clock = FakeClock([0, 10, 20])
        self.assertEqual([clock.now_ms() for _ in range(5)], [0, 10, 20, 20, 20])

    def test_backwards_tick_raises_on_read(self):
        clock = FakeClock([0, 10, 5])
        self.assertEqual(clock.now_ms(), 0)
        self.assertEqual(clock.now_ms(), 10)
        with self.assertRaises(ClockError):
            clock.now_ms()

    def test_bad_construction_and_advance_rejected(self):
        with self.assertRaises(ClockError):
            FakeClock(0, step=-1)
        with self.assertRaises(ValueError):
            FakeClock([])
        with self.assertRaises(TypeError):
            FakeClock("nope")
        with self.assertRaises(TypeError):
            FakeClock([0, True])
        clock = FakeClock(0)
        with self.assertRaises(ClockError):
            clock.advance(-1)
        clock.advance(5)
        self.assertEqual(clock.now_ms(), 5)

    def test_monotonic_ns_tracks_ms(self):
        clock = FakeClock([100])
        clock.now_ms()
        self.assertEqual(clock.monotonic_ns(), 100_000_000)

    def test_fake_sleeper_advances_clock_and_records(self):
        clock = FakeClock(0, step=0)
        sleeper = FakeSleeper(clock)
        sleeper.sleep_ms(250)
        sleeper.sleep_ms(50)
        self.assertEqual(sleeper.sleeps, [250, 50])
        self.assertEqual(clock.now_ms(), 300)
        with self.assertRaises(ValueError):
            sleeper.sleep_ms(-1)


class RngTests(unittest.TestCase):
    def test_seeded_rng_is_deterministic_and_counts_draws(self):
        a = SeededRng(42)
        b = SeededRng(42)
        self.assertEqual(a.randbytes(8), b.randbytes(8))
        self.assertEqual(a.draws, 1)
        c = SeededRng(43)
        self.assertNotEqual(SeededRng(42).randbytes(8), c.randbytes(8))
        with self.assertRaises(ValueError):
            a.randbytes(-1)

    def test_system_rng_and_clock_and_sleeper_smoke(self):
        rng = SystemRng()
        self.assertEqual(len(rng.randbytes(4)), 4)
        self.assertEqual(rng.draws, 1)
        clock = SystemClock()
        self.assertIsInstance(clock.now_ms(), int)
        self.assertGreaterEqual(clock.monotonic_ns(), 0)
        SystemSleeper().sleep_ms(0)
        with self.assertRaises(ValueError):
            SystemSleeper().sleep_ms(-1)


if __name__ == "__main__":
    unittest.main()
