"""Operator view tests: frame ring, SSE paging, takeover lease, gated inject, receipts."""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import Action  # noqa: E402
from savvy.operator_view import (  # noqa: E402
    CursorExpired, FrameCaptureError, OperatorError, OperatorView,
    TakeoverConflict, TakeoverDenied, TakeoverRequired,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class FakeClock:
    def __init__(self, start=1_000_000):
        self.now = start

    def __call__(self):
        return self.now


def make_view(tmp, **kwargs):
    log = ReceiptLog(Path(tmp) / "receipts.jsonl")
    kwargs.setdefault("clock_ms", FakeClock())
    return OperatorView(receipts=log, **kwargs), log


class FrameStreamTests(unittest.TestCase):
    def test_grab_hashes_and_keeps_bounded_ring(self):
        frames = [b"\x01" * 10, b"\x02" * 10, b"\x03" * 10]
        view, _ = make_view(tempfile.mkdtemp(), capture=lambda w, h: frames.pop(0),
                            max_frames=2)
        first = view.grab(5, 2)
        second = view.grab(5, 2)
        third = view.grab(5, 2)
        self.assertEqual([first.seq, second.seq, third.seq], [0, 1, 2])
        self.assertEqual(len(third.sha256), 64)
        self.assertEqual(view.latest_seq, 2)
        with self.assertRaises(CursorExpired):
            view.events(after=-1, limit=5)
        events = view.events(after=1, limit=5)
        self.assertEqual([e["seq"] for e in events], [2])
        self.assertNotIn("image_b64", events[0])

    def test_capture_failures_fail_closed(self):
        for capture in (None, lambda w, h: (_ for _ in ()).throw(OSError("no display")),
                        lambda w, h: b"", lambda w, h: "text"):
            with tempfile.TemporaryDirectory() as tmp:
                view, log = make_view(tmp, capture=capture)
                with self.assertRaises(FrameCaptureError):
                    view.grab(4, 4)
                self.assertFalse(log.path.exists())
        view, _ = make_view(tempfile.mkdtemp(), capture=lambda w, h: b"x")
        with self.assertRaises(FrameCaptureError):
            view.grab(0, 4)
        with self.assertRaises(FrameCaptureError):
            view.grab(True, 4)

    def test_events_sse_and_include_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, _ = make_view(tmp, capture=lambda w, h: b"abcd")
            view.grab(2, 2)
            view.grab(2, 2)
            page = view.events(after=0, limit=10, include_bytes=True)
            self.assertEqual(page[0]["image_b64"], base64.b64encode(b"abcd").decode())
            wire = view.sse(after=-1, limit=10)
            self.assertEqual(wire.count("event: operator.frame"), 2)
            first_line = wire.splitlines()[0]
            self.assertEqual(first_line, "id: 0")
            data = json.loads(wire.splitlines()[2][len("data: "):])
            self.assertEqual(data["bytes"], 4)
            self.assertEqual(view.sse(after=1), "")

    def test_invalid_arguments(self):
        view, _ = make_view(tempfile.mkdtemp(), capture=lambda w, h: b"x")
        with self.assertRaises(OperatorError):
            view.events(after=-2)
        with self.assertRaises(OperatorError):
            view.events(after=0, limit=500)
        with self.assertRaises(OperatorError):
            OperatorView(capture=123)
        with self.assertRaises(OperatorError):
            OperatorView(max_frames=0)
        with self.assertRaises(OperatorError):
            OperatorView(max_bytes=10)


class LeaseTests(unittest.TestCase):
    def test_acquire_single_holder_conflict_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, log = make_view(tmp)
            lease = view.acquire("alice", ttl_s=30)
            self.assertTrue(view.status()["active"])
            with self.assertRaises(TakeoverConflict):
                view.acquire("bob")
            with self.assertRaises(TakeoverRequired):
                view.release("wrong-id")
            view.release(lease.lease_id)
            self.assertFalse(view.status()["active"])
            bob = view.acquire("bob")
            self.assertTrue(bob.lease_id != lease.lease_id)
            ok, reason = verify(log.path)
            self.assertTrue(ok, reason)

    def test_lease_expires_on_clock_and_fires_release_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            released = []
            view, log = make_view(
                tmp, clock_ms=clock,
                on_release=lambda lease, reason: released.append((lease.operator, reason)))
            lease = view.acquire("alice", ttl_s=5)
            clock.now += 4_999
            self.assertTrue(view.status()["active"])
            clock.now += 1
            self.assertFalse(view.status()["active"])
            self.assertEqual(released, [("alice", "expired")])
            with self.assertRaises(TakeoverRequired):
                view.inject(lease.lease_id, Action(kind="wait"))
            text = log.path.read_text(encoding="utf-8")
            self.assertIn("operator.takeover.expired", text)
            ok, _ = verify(log.path)
            self.assertTrue(ok)

    def test_heartbeat_extends_and_hook_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            view, _ = make_view(tmp, clock_ms=clock)
            lease = view.acquire("alice", ttl_s=5)
            clock.now += 4_000
            extended = view.heartbeat(lease.lease_id, extend_s=10)
            clock.now += 6_000
            self.assertTrue(view.status()["active"])
            self.assertEqual(extended.expires_at_ms, lease.acquired_at_ms + 4_000 + 10_000)
            self.assertEqual(view.heartbeat(lease.lease_id).actions, 0)
            with self.assertRaises(OperatorError):
                view.heartbeat(lease.lease_id, extend_s=0)

        def boom(lease):
            raise RuntimeError("pause failed")

        with tempfile.TemporaryDirectory() as tmp:
            view, _ = make_view(tmp, on_acquire=boom)
            with self.assertRaises(OperatorError):
                view.acquire("alice")
            self.assertFalse(view.status()["active"])

    def test_force_release_and_status_are_hash_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, log = make_view(tmp)
            lease = view.acquire("alice")
            status = view.status()
            self.assertNotIn("alice", json.dumps(status))
            self.assertNotIn(lease.lease_id, json.dumps(status))
            self.assertTrue(view.force_release("task stopped"))
            self.assertFalse(view.force_release())
            self.assertNotIn(lease.lease_id, log.path.read_text(encoding="utf-8"))
            self.assertIn("task stopped", log.path.read_text(encoding="utf-8"))


class InjectTests(unittest.TestCase):
    def test_inject_requires_active_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, _ = make_view(tmp)
            with self.assertRaises(TakeoverRequired):
                view.inject("nope", Action(kind="wait"))
            lease = view.acquire("alice")
            with self.assertRaises(TakeoverRequired):
                view.inject("bad-id", Action(kind="wait"))
            self.assertFalse(lease.actions)

    def test_inject_dry_run_by_default_and_blocked_by_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, log = make_view(tmp)
            lease = view.acquire("alice")
            plan = view.inject(lease.lease_id, {"kind": "click", "target": "element"})
            self.assertEqual(plan.status, "planned")
            self.assertEqual(plan.decision, "allow")
            with self.assertRaises(TakeoverDenied):
                view.inject(lease.lease_id, Action(kind="script", text="rm -rf /"))
            with self.assertRaises(OperatorError):
                view.inject(lease.lease_id, {"kind": "click", "extra": 1})
            with self.assertRaises(OperatorError):
                view.inject(lease.lease_id, {"kind": 5})
            self.assertIn('"status": "blocked"', log.path.read_text(encoding="utf-8"))
            ok, reason = verify(log.path)
            self.assertTrue(ok, reason)

    def test_inject_confirm_needs_approval_and_dispatch_executes(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, _ = make_view(tmp)
            lease = view.acquire("alice")
            confirm = view.inject(lease.lease_id, Action(kind="api", text="send invoice"))
            self.assertEqual(confirm.status, "needs_approval")
            self.assertEqual(confirm.decision, "confirm")
            seen = []
            view.dispatcher = lambda action: (seen.append(action), {"ok": True, "detail": "clicked"})[1]
            done = view.inject(lease.lease_id, Action(kind="click", target="ok"))
            self.assertEqual(done.status, "executed")
            self.assertEqual(seen[0].kind, "click")
            self.assertEqual(view.status()["actions"], 1)

            def boom(action):
                raise OSError("input denied")

            view.dispatcher = boom
            refused = view.inject(lease.lease_id, Action(kind="click", target="ok"))
            self.assertEqual(refused.status, "refused")
            self.assertIn("dispatcher error", refused.reason)

    def test_receipts_never_contain_action_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, log = make_view(tmp, dispatcher=lambda action: True)
            lease = view.acquire("alice")
            view.inject(lease.lease_id, Action(kind="type", text="hello secret world"))
            text = log.path.read_text(encoding="utf-8")
            self.assertNotIn("hello secret world", text)
            self.assertIn("operator.takeover.action", text)
            self.assertIn('"status": "executed"', text)
            ok, _ = verify(log.path)
            self.assertTrue(ok)


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_frames_events_and_lease_are_synchronized(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, _ = make_view(tmp, capture=lambda w, h: b"abcd")
            errors = []
            barrier = threading.Barrier(8, timeout=5)

            def grabber():
                barrier.wait()
                try:
                    for _ in range(40):
                        view.grab(2, 2)
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            def reader():
                barrier.wait()
                try:
                    for _ in range(40):
                        view.status()
                        try:
                            seq = view.latest_seq
                            view.events(after=max(-1, seq - 2), limit=5)
                        except CursorExpired:
                            pass
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            threads = [threading.Thread(target=grabber) for _ in range(4)]
            threads += [threading.Thread(target=reader) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_concurrent_acquire_has_exactly_one_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            view, _ = make_view(tmp)
            barrier = threading.Barrier(8, timeout=5)
            winners = []
            conflicts = []
            lock = threading.Lock()

            def claim(name):
                barrier.wait()
                try:
                    lease = view.acquire(name)
                    with lock:
                        winners.append(lease)
                except TakeoverConflict:
                    with lock:
                        conflicts.append(name)

            threads = [threading.Thread(target=claim, args=(f"op-{i}",))
                       for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(conflicts), 7)
            view.release(winners[0].lease_id)


if __name__ == "__main__":
    unittest.main()
