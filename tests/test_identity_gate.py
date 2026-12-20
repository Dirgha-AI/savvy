"""Identity gate tests: fresh-evidence matching, fail-closed reason codes,
Observation/Observer metadata, vectors and randomized invariants.

Everything is pure or injected -- no screen, no drivers, no clock wall-time.
"""
import hashlib
import json
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.identity_gate import (  # noqa: E402
    ElementKey, FreshEvidence, IdentityGate, IdentityVerdict,
    ObservationContextProvider, TargetContext, WindowIdentity,
)
from savvy.locate import Element, fuse  # noqa: E402
from savvy.observe import Observation, Observer  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def window(app_id="notepad", pid=42, window_id="win-1", origin="desktop",
           title_sha256="title-hash"):
    return WindowIdentity(app_id=app_id, pid=pid, window_id=window_id,
                          title_sha256=title_sha256, origin=origin)


def element(ref=7, role="Button", name="Save", bounds=(10, 10, 100, 40),
            enabled=True, stable_id="save-btn", value="", source="uia"):
    return Element(ref=ref, source=source, role=role, name=name,
                   bounds=bounds, enabled=enabled, score=1.0,
                   stable_id=stable_id, value=value)


def planned(seq=2, at=1000, bounds=(10, 10, 100, 40), stable_id="save-btn",
            role="Button", name="Save", win=None):
    return TargetContext(
        window=win or window(),
        element=ElementKey(role=role, name=name, stable_id=stable_id,
                           bounds=bounds, source="uia"),
        frame_sha256="frame-a", observation_seq=seq, captured_at_ms=at)


def fresh(elements=None, seq=3, at=1050, win=None, error=None):
    if elements is None:
        elements = (element(),)
    return FreshEvidence(
        window=win if win is not None else window(),
        elements=tuple(elements), frame_sha256="frame-b",
        observation_seq=seq, captured_at_ms=at, error=error)


class FakeClock:
    def __init__(self, now=1000):
        self.now = now

    def now_ms(self):
        return self.now


class StaticProvider:
    def __init__(self, evidence=None, error=None):
        self.evidence = evidence
        self.error = error
        self.calls = 0
        self.timeouts = []

    def snapshot(self, *, timeout_ms=500):
        self.calls += 1
        self.timeouts.append(timeout_ms)
        if self.error is not None:
            raise self.error
        return self.evidence


def from_dict(raw):
    return Element(
        ref=int(raw.get("ref", 0)), source=str(raw.get("source", "")),
        role=str(raw.get("role", "")), name=str(raw.get("name", "")),
        bounds=tuple(raw["bounds"]) if raw.get("bounds") is not None else None,
        enabled=bool(raw.get("enabled", True)),
        score=float(raw.get("score", 1.0)),
        stable_id=str(raw.get("stable_id", "")),
        value=str(raw.get("value", "")),
    )


def window_from(raw):
    if raw is None:
        return None
    return WindowIdentity(
        app_id=str(raw.get("app_id", "")), pid=int(raw.get("pid", 0)),
        window_id=str(raw.get("window_id", "")),
        title_sha256=str(raw.get("title_sha256", "")),
        origin=str(raw.get("origin", "")),
    )


def planned_from(raw):
    return TargetContext(
        window=window_from(raw["window"]),
        element=ElementKey(
            role=str(raw["element"].get("role", "")),
            name=str(raw["element"].get("name", "")),
            stable_id=str(raw["element"].get("stable_id", "")),
            bounds=(tuple(raw["element"]["bounds"])
                    if raw["element"].get("bounds") is not None else None),
            source=str(raw["element"].get("source", "")),
        ),
        frame_sha256=str(raw.get("frame_sha256", "")),
        observation_seq=int(raw.get("observation_seq", 0)),
        captured_at_ms=int(raw.get("captured_at_ms", 0)),
    )


class VectorConformanceTests(unittest.TestCase):
    def test_shared_vectors_match_expected_verdicts(self):
        data = json.loads((FIXTURES / "identity_vectors.json").read_text())
        gate = IdentityGate(None)
        for vector in data["vectors"]:
            raw_fresh = vector["fresh"]
            evidence = FreshEvidence(
                window=window_from(raw_fresh.get("window")),
                elements=tuple(from_dict(row)
                               for row in raw_fresh.get("elements", [])),
                frame_sha256=str(raw_fresh.get("frame_sha256", "")),
                observation_seq=int(raw_fresh.get("observation_seq", 0)),
                captured_at_ms=int(raw_fresh.get("captured_at_ms", 0)),
                error=raw_fresh.get("error"),
            )
            verdict = gate.verify(planned_from(vector["planned"]), evidence)
            expected = vector["expected"]
            self.assertEqual(
                (verdict.ok, verdict.reason_code),
                (expected["ok"], expected["reason_code"]),
                f"{vector['name']}: {verdict.detail}")


class IdentityGateTests(unittest.TestCase):
    def test_accepts_same_window_and_stable_id(self):
        gate = IdentityGate(None)
        verdict = gate.verify(planned(), fresh())
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.reason_code, "ok")
        self.assertEqual(verdict.element_ref, 7)
        self.assertEqual(verdict.confidence, 1.0)

    def test_accepts_role_name_when_no_stable_id(self):
        gate = IdentityGate(None)
        p = planned(stable_id="", name="save")
        e = element(stable_id="", name=" Save ", role="button",
                    bounds=(12, 12, 100, 40))
        verdict = gate.verify(p, fresh([e]))
        self.assertTrue(verdict.ok)
        self.assertGreater(verdict.confidence, 0.85)

    def test_provider_is_used_when_fresh_not_passed(self):
        provider = StaticProvider(fresh())
        gate = IdentityGate(provider)
        verdict = gate.verify(planned())
        self.assertTrue(verdict.ok)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(provider.timeouts, [500])

    def test_provider_none_none_result_and_raise_fail_closed(self):
        self.assertEqual(IdentityGate(None).verify(planned()).reason_code,
                         "identity_unavailable")
        self.assertEqual(
            IdentityGate(StaticProvider(None)).verify(planned()).reason_code,
            "identity_unavailable")
        raised = IdentityGate(StaticProvider(error=RuntimeError("down")))
        verdict = raised.verify(planned())
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason_code, "identity_unavailable")

    def test_fresh_error_fails_closed(self):
        verdict = IdentityGate(None).verify(
            planned(), fresh(error="uia: RuntimeError: boom"))
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason_code, "identity_unavailable")

    def test_stale_age_sequence_backwards_and_negative(self):
        gate = IdentityGate(None, max_age_ms=750)
        self.assertEqual(gate.verify(planned(), fresh(at=1751)).reason_code,
                         "stale_evidence")
        self.assertTrue(gate.verify(planned(), fresh(at=1750)).ok)
        self.assertEqual(gate.verify(planned(seq=5), fresh(seq=4)).reason_code,
                         "stale_evidence")
        self.assertEqual(gate.verify(planned(at=1000), fresh(at=999)).reason_code,
                         "stale_evidence")
        self.assertEqual(gate.verify(planned(at=-1), fresh(at=10)).reason_code,
                         "stale_evidence")
        self.assertEqual(gate.verify(planned(), fresh(at=-5)).reason_code,
                         "stale_evidence")

    def test_wrong_window_variants(self):
        gate = IdentityGate(None)
        cases = [
            fresh(win=window(pid=43)),
            fresh(win=window(app_id="other")),
            fresh(win=window(window_id="win-2")),
            fresh(win=window(origin="https://evil.example")),
            FreshEvidence(window=None, elements=(element(),),
                          frame_sha256="f", observation_seq=3,
                          captured_at_ms=1050),
        ]
        for evidence in cases:
            verdict = gate.verify(planned(), evidence)
            self.assertFalse(verdict.ok)
            self.assertEqual(verdict.reason_code, "wrong_window")

    def test_incomplete_planned_or_fresh_window_is_wrong_window(self):
        gate = IdentityGate(None)
        bad = TargetContext(
            window=WindowIdentity(app_id="", pid=0, window_id=""),
            element=planned().element, frame_sha256="f",
            observation_seq=1, captured_at_ms=1000)
        self.assertEqual(gate.verify(bad, fresh()).reason_code, "wrong_window")

    def test_missing_disabled_and_changed_target(self):
        gate = IdentityGate(None)
        self.assertEqual(gate.verify(planned(), fresh([])).reason_code,
                         "target_missing")
        disabled = element(enabled=False)
        self.assertEqual(gate.verify(planned(), fresh([disabled])).reason_code,
                         "target_disabled")
        renamed = element(name="Cancel", stable_id="save-btn")
        # stable id matches first, so identity is accepted; use no stable id
        self.assertTrue(gate.verify(planned(), fresh([renamed])).ok)
        changed = element(name="Save", stable_id="other-btn")
        self.assertEqual(gate.verify(planned(), fresh([changed])).reason_code,
                         "target_changed")
        swapped = element(name="Delete", stable_id="del-btn")
        self.assertEqual(gate.verify(planned(), fresh([swapped])).reason_code,
                         "target_changed")

    def test_renamed_role_name_without_stable_id_is_changed(self):
        gate = IdentityGate(None)
        p = planned(stable_id="")
        swapped = element(name="Delete", stable_id="")
        self.assertEqual(gate.verify(p, fresh([swapped])).reason_code,
                         "target_changed")

    def test_moved_thresholds(self):
        gate = IdentityGate(None, min_iou=0.85, max_move_px=8)
        drifted = element(stable_id="", bounds=(10, 20, 100, 40))
        self.assertEqual(
            gate.verify(planned(stable_id=""), fresh([drifted])).reason_code,
            "target_moved")
        far = element(bounds=(500, 500, 100, 40))
        self.assertEqual(gate.verify(planned(), fresh([far])).reason_code,
                         "target_moved")
        # 4 px move: IoU high and centre move under limit
        ok_move = element(bounds=(14, 10, 100, 40))
        self.assertTrue(gate.verify(planned(), fresh([ok_move])).ok)

    def test_duplicate_matching_elements_are_ambiguous(self):
        gate = IdentityGate(None)
        dup = [element(ref=1, bounds=(10, 10, 100, 40)),
               element(ref=2, bounds=(11, 11, 100, 40))]
        verdict = gate.verify(planned(), fresh(dup))
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason_code, "ambiguous_target")

    def test_two_same_name_one_in_place_is_not_ambiguous(self):
        gate = IdentityGate(None)
        p = planned(stable_id="")
        els = [element(ref=1, name="Save", stable_id="", bounds=(10, 10, 100, 40)),
               element(ref=2, name="Save", stable_id="", bounds=(500, 500, 100, 40))]
        verdict = gate.verify(p, fresh(els))
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.element_ref, 1)

    def test_disabled_overlay_matching_bounds_fails(self):
        gate = IdentityGate(None)
        overlay = element(name="Save", enabled=False)
        verdict = gate.verify(planned(), fresh([overlay]))
        self.assertEqual(verdict.reason_code, "target_disabled")

    def test_lying_probe_returning_stale_evidence_fails(self):
        old = fresh(seq=2, at=1000)
        provider = StaticProvider(old)
        gate = IdentityGate(provider)
        # fresh sequence equal and timestamp equal is not a regression; make
        # the replay older than the plan to prove stale rejection.
        self.assertTrue(gate.verify(planned(seq=2, at=1000)).ok)
        provider.evidence = fresh(seq=1, at=900)
        self.assertEqual(gate.verify(planned(seq=2, at=1000)).reason_code,
                         "stale_evidence")

    def test_capture_planned_uses_observation_metadata(self):
        obs = Observation(
            frame=b"\x01\x02", width=2, height=1, changed=[],
            elements=[element()], window=window(), seq=9,
            frame_sha256="", captured_at_ms=1234)
        gate = IdentityGate(None)
        context = gate.capture_planned(obs, element())
        self.assertEqual(context.window, window())
        self.assertEqual(context.element.stable_id, "save-btn")
        self.assertEqual(context.element.bounds, (10, 10, 100, 40))
        self.assertEqual(context.observation_seq, 9)
        self.assertEqual(context.captured_at_ms, 1234)
        self.assertEqual(context.frame_sha256,
                         hashlib.sha256(b"\x01\x02").hexdigest())

    def test_capture_planned_requires_window(self):
        obs = Observation(frame=None, width=1, height=1, changed=[],
                          elements=[element()])
        with self.assertRaises(ValueError):
            IdentityGate(None).capture_planned(obs, element())


class ObservationProviderTests(unittest.TestCase):
    def test_provider_builds_fresh_evidence_from_observer_and_probe(self):
        obs = Observation(
            frame=None, width=1, height=1, changed=[], elements=[element()],
            window=window(), seq=4, frame_sha256="frame-x",
            captured_at_ms=5000)
        class FakeObserver:
            def observe(self):
                return obs

        provider = ObservationContextProvider(
            FakeObserver(), window_probe=lambda: window())
        evidence = provider.snapshot(timeout_ms=250)
        self.assertIsNone(evidence.error)
        self.assertEqual(evidence.window, window())
        self.assertEqual(evidence.observation_seq, 4)
        self.assertEqual(evidence.captured_at_ms, 5000)
        self.assertEqual(evidence.elements, (element(),))
        self.assertTrue(IdentityGate(provider).verify(
            planned(seq=4, at=5000)).ok)

    def test_provider_probe_and_observer_errors_fail_closed(self):
        obs = Observation(frame=None, width=1, height=1, changed=[],
                          elements=[element()], window=window(), seq=4,
                          frame_sha256="f", captured_at_ms=5000)
        class FakeObserver:
            def observe(self):
                return obs

        def boom():
            raise RuntimeError("no window")

        evidence = ObservationContextProvider(
            FakeObserver(), window_probe=boom).snapshot()
        self.assertIn("window", evidence.error)
        self.assertIsNone(evidence.window)
        self.assertEqual(IdentityGate(None).verify(
            planned(seq=4, at=5000), evidence).reason_code,
            "identity_unavailable")

        class BrokenObserver:
            def observe(self):
                raise RuntimeError("capture down")

        evidence = ObservationContextProvider(BrokenObserver()).snapshot()
        self.assertIn("observe failed", evidence.error)
        self.assertEqual(IdentityGate(None).verify(
            planned(seq=4, at=5000), evidence).reason_code,
            "identity_unavailable")

    def test_provider_accepts_dict_window_probe_and_object(self):
        obs = Observation(frame=None, width=1, height=1, changed=[],
                          elements=[], window=window(), seq=1,
                          frame_sha256="f", captured_at_ms=100)
        class FakeObserver:
            def observe(self):
                return obs

        raw = {"app_id": "notepad", "pid": 42, "window_id": "win-1",
               "origin": "desktop"}
        evidence = ObservationContextProvider(
            FakeObserver(), window_probe=lambda: raw).snapshot()
        self.assertEqual(evidence.window, window(title_sha256=""))

        class ProbeObject:
            def snapshot(self):
                return window()

        evidence = ObservationContextProvider(
            FakeObserver(), window_probe=ProbeObject()).snapshot()
        self.assertEqual(evidence.window, window())

    def test_observer_records_window_seq_hash_clock_and_fields(self):
        clock = FakeClock(777)
        frames = [bytes([1]) * 16, bytes([2]) * 16]
        observer = Observer(
            capture=lambda w, h: frames.pop(0),
            uia=lambda: [{"ref": 1, "role": "Button", "name": "Save",
                          "bounds": [0, 0, 10, 10], "stable_id": "save-btn",
                          "value": "v1"}],
            width=4, height=4, clock=clock, window_probe=lambda: window())
        first = observer.observe()
        self.assertEqual(first.seq, 1)
        self.assertEqual(first.captured_at_ms, 777)
        self.assertEqual(first.window, window())
        self.assertEqual(first.frame_sha256,
                         hashlib.sha256(bytes([1]) * 16).hexdigest())
        self.assertEqual(first.elements[0].stable_id, "save-btn")
        self.assertEqual(first.elements[0].value, "v1")
        second = observer.observe()
        self.assertEqual(second.seq, 2)
        self.assertNotEqual(second.frame_sha256, first.frame_sha256)

    def test_fuse_copies_stable_id_and_value_from_rows(self):
        table = fuse([{"role": "Edit", "name": "Name", "bounds": [0, 0, 50, 20],
                       "stable_id": "name-field", "value": "Ada"}])
        self.assertEqual(table[0].stable_id, "name-field")
        self.assertEqual(table[0].value, "Ada")


class PropertyTests(unittest.TestCase):
    def test_random_mutations_accept_only_valid_identity_and_geometry(self):
        rng = random.Random(1234)
        gate = IdentityGate(None, max_age_ms=750, min_iou=0.85, max_move_px=8)
        for _ in range(250):
            seq = rng.randint(1, 20)
            at = rng.randint(1000, 2000)
            bounds = (rng.randint(0, 500), rng.randint(0, 500), 100, 40)
            base_sid = rng.choice(["", "save-btn", "ok-btn"])
            p = planned(seq=seq, at=at, bounds=bounds, stable_id=base_sid)
            same_window = rng.random() > 0.2
            win = window() if same_window else window(pid=99)
            dx = rng.choice([0, 1, 2, 4, 12, 40])
            dy = rng.choice([0, 0, 1, 3, 20])
            el_bounds = (bounds[0] + dx, bounds[1] + dy, 100, 40)
            sid = base_sid if rng.random() > 0.2 else (
                "different" if base_sid else "")
            el = element(ref=rng.randint(1, 9), bounds=el_bounds,
                         stable_id=sid, enabled=rng.random() > 0.1)
            dseq = rng.choice([0, 1, 5, -1])
            dtime = rng.choice([0, 10, 700, 1000, -10])
            evidence = FreshEvidence(
                window=win, elements=(el,), frame_sha256="f",
                observation_seq=seq + dseq, captured_at_ms=at + dtime)
            verdict = gate.verify(p, evidence)
            from savvy.locate import iou
            move = ((el_bounds[0] + 50) - (bounds[0] + 50)) ** 2 + (
                (el_bounds[1] + 20) - (bounds[1] + 20)) ** 2
            move = move ** 0.5
            identity_ok = (same_window and el.enabled
                           and dseq >= 0 and 0 <= dtime <= 750
                           and (sid == base_sid or (base_sid == ""
                               and el.role == "Button" and el.name == "Save"))
                           and iou(bounds, el_bounds) >= 0.85 and move <= 8)
            self.assertEqual(verdict.ok, identity_ok,
                             (p, evidence, verdict))
            if verdict.ok:
                self.assertEqual(verdict.reason_code, "ok")


if __name__ == "__main__":
    unittest.main()
