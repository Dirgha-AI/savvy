"""Observer tests: frame diffing, channel fusion, fail-closed, summary, reset.

Everything is injected -- no PowerShell, no screen, no browser.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.locate import Element  # noqa: E402
from savvy.observe import Observation, Observer  # noqa: E402

W = H = 128  # 2x2 grid of 64px blocks


def frame(fill=0, changes=None):
    data = bytearray([fill]) * (W * H)
    for x, y, value in changes or ():
        data[y * W + x] = value
    return bytes(data)


def uia(role, name, bounds=None, enabled=True, offscreen=False, ref=1):
    return {"ref": ref, "role": role, "name": name, "bounds": bounds,
            "enabled": enabled, "offscreen": offscreen}


def dom(role, name, enabled=True, ref=1):
    return {"ref": ref, "role": role, "name": name, "value": "", "enabled": enabled}


class FakeDom:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        return list(self.rows)


class FrameDiffTests(unittest.TestCase):
    def test_first_pass_is_baseline_and_second_reports_changed_block(self):
        frames = [frame(), frame(changes=[(0, 0, 255)])]
        observer = Observer(capture=lambda w, h: frames.pop(0),
                            uia=lambda: [], width=W, height=H)
        first = observer.observe()
        self.assertEqual(first.changed, [])
        self.assertEqual(first.frame, frame())
        self.assertIsNone(first.error)
        second = observer.observe()
        self.assertEqual(second.changed, [(0, 0)])
        self.assertEqual(observer.last_frame, second.frame)

    def test_exclude_hides_blocks(self):
        frames = [frame(), frame(changes=[(0, 0, 255), (100, 100, 255)])]
        observer = Observer(capture=lambda w, h: frames.pop(0), uia=lambda: [],
                            width=W, height=H, exclude=[(0, 0, 64, 64)])
        observer.observe()
        self.assertEqual(observer.observe().changed, [(64, 64)])


class FusionTests(unittest.TestCase):
    def test_uia_and_dom_dedupe_with_agreement_boost(self):
        observer = Observer(
            capture=lambda w, h: frame(),
            uia=lambda: [uia("Button", "Save", [0, 0, 100, 40])],
            dom=FakeDom([dom("button", " Save ")]),
            width=W, height=H,
        )
        observation = observer.observe(use_dom=True)
        self.assertIsNone(observation.error)
        self.assertEqual(len(observation.elements), 1)
        element = observation.elements[0]
        self.assertEqual((element.ref, element.source), (1, "uia"))
        self.assertAlmostEqual(element.score, 1.1)

    def test_disabled_and_offscreen_are_dropped(self):
        observer = Observer(
            capture=lambda w, h: frame(),
            uia=lambda: [uia("Button", "Disabled", [0, 0, 10, 10], enabled=False),
                         uia("Button", "Hidden", [0, 0, 10, 10], offscreen=True),
                         uia("Button", "Live", [0, 0, 10, 10])],
            width=W, height=H,
        )
        self.assertEqual([e.name for e in observer.observe().elements], ["Live"])

    def test_dom_not_consulted_unless_enabled(self):
        browser = FakeDom([dom("Link", "Docs")])
        observer = Observer(capture=lambda w, h: frame(), uia=lambda: [],
                            dom=browser, width=W, height=H)
        self.assertEqual(observer.observe().elements, [])
        self.assertEqual(browser.calls, 0)
        observer.observe(use_dom=True)
        self.assertEqual(browser.calls, 1)

    def test_pixel_skipped_without_a_point(self):
        observer = Observer(capture=lambda w, h: frame(), uia=lambda: [],
                            width=W, height=H)
        self.assertEqual(observer.observe(use_pixel=True).elements, [])

    def test_pixel_point_becomes_a_candidate(self):
        observer = Observer(capture=lambda w, h: frame(), uia=lambda: [],
                            width=W, height=H)
        observation = observer.observe(use_pixel=True, point=(10, 20))
        self.assertEqual(len(observation.elements), 1)
        element = observation.elements[0]
        self.assertEqual((element.source, element.bounds), ("pixel", (10, 20, 1, 1)))


class FailClosedTests(unittest.TestCase):
    def test_uia_failure_is_recorded_and_dom_still_contributes(self):
        def boom():
            raise RuntimeError("uia exploded")

        observer = Observer(capture=lambda w, h: frame(), uia=boom,
                            dom=FakeDom([dom("Link", "Docs")]), width=W, height=H)
        observation = observer.observe(use_dom=True)
        self.assertIn("uia", observation.error)
        self.assertIn("uia exploded", observation.error)
        self.assertEqual([e.name for e in observation.elements], ["Docs"])
        self.assertIsNotNone(observation.frame)

    def test_dom_failure_is_recorded_and_uia_still_contributes(self):
        class BrokenDom:
            def snapshot(self):
                raise ValueError("no page")

        observer = Observer(capture=lambda w, h: frame(),
                            uia=lambda: [uia("Button", "Save")], dom=BrokenDom(),
                            width=W, height=H)
        observation = observer.observe(use_dom=True)
        self.assertIn("dom", observation.error)
        self.assertIn("no page", observation.error)
        self.assertEqual([e.name for e in observation.elements], ["Save"])

    def test_capture_failure_leaves_frame_none_and_elements_kept(self):
        def boom(w, h):
            raise OSError("no screen")

        observer = Observer(capture=boom, uia=lambda: [uia("Button", "Save")],
                            width=W, height=H)
        observation = observer.observe()
        self.assertIsNone(observation.frame)
        self.assertEqual(observation.changed, [])
        self.assertIn("no screen", observation.error)
        self.assertEqual([e.name for e in observation.elements], ["Save"])
        self.assertIsNone(observer.last_frame)

    def test_wrong_length_frame_is_a_capture_error(self):
        observer = Observer(capture=lambda w, h: b"short", uia=lambda: [],
                            width=W, height=H)
        observation = observer.observe()
        self.assertIsNone(observation.frame)
        self.assertIn("capture", observation.error)
        self.assertIsNone(observer.last_frame)


class ElementTableTests(unittest.TestCase):
    def test_element_table_matches_fused_refs(self):
        observer = Observer(
            capture=lambda w, h: frame(),
            uia=lambda: [uia("Button", "Save", [0, 0, 100, 40]),
                         uia("Edit", "Search", [0, 60, 200, 30])],
            width=W, height=H,
        )
        self.assertEqual(observer.element_table(), set())
        observation = observer.observe()
        self.assertEqual(observer.element_table(), {e.ref for e in observation.elements})
        self.assertEqual(observer.element_table(), {1, 2})


class SummaryTests(unittest.TestCase):
    @staticmethod
    def element(ref, role, name, source="uia", score=1.0):
        return Element(ref=ref, source=source, role=role, name=name,
                       bounds=(0, 0, 10, 10), enabled=True, score=score)

    def test_one_compact_line_with_size_changed_and_elements(self):
        observation = Observation(
            frame=None, width=960, height=540, changed=[(0, 0), (64, 0)],
            elements=[self.element(1, "Button", "Save"),
                      self.element(2, "Link", "Docs", source="dom")])
        self.assertEqual(
            observation.summary(),
            "960x540 | 2 changed | #1 Button Save (uia), #2 Link Docs (dom)")

    def test_max_elements_truncates_and_counts_the_rest(self):
        observation = Observation(
            frame=None, width=10, height=20, changed=[],
            elements=[self.element(i, "Button", f"B{i}") for i in range(1, 4)])
        self.assertIn("#1 Button B1 (uia), #2 Button B2 (uia), +1 more",
                      observation.summary(max_elements=2))

    def test_error_is_appended_and_kept_on_one_line(self):
        observation = Observation(
            frame=None, width=10, height=20, changed=[], elements=[],
            error="uia: RuntimeError: boom\nbang")
        line = observation.summary()
        self.assertEqual(
            line, "10x20 | 0 changed | no elements | error: uia: RuntimeError: boom bang")
        self.assertNotIn("\n", line)

    def test_no_error_no_suffix(self):
        observation = Observation(frame=None, width=10, height=20,
                                  changed=[], elements=[])
        self.assertEqual(observation.summary(), "10x20 | 0 changed | no elements")


class ResetTests(unittest.TestCase):
    def test_reset_clears_frame_and_observation(self):
        frames = [frame(), frame(changes=[(0, 0, 255)])]
        observer = Observer(capture=lambda w, h: frames.pop(0), uia=lambda: [],
                            width=W, height=H)
        observer.observe()
        observer.observe()
        self.assertIsNotNone(observer.last_frame)
        observer.reset()
        self.assertIsNone(observer.last_frame)
        self.assertIsNone(observer.last_observation)
        self.assertEqual(observer.element_table(), set())

    def test_after_reset_the_next_frame_is_a_new_baseline(self):
        frames = [frame(), frame(changes=[(0, 0, 255)]),
                  frame(changes=[(0, 0, 255)])]
        observer = Observer(capture=lambda w, h: frames.pop(0), uia=lambda: [],
                            width=W, height=H)
        observer.observe()
        self.assertEqual(observer.observe().changed, [(0, 0)])
        observer.reset()
        self.assertEqual(observer.observe().changed, [])


if __name__ == "__main__":
    unittest.main()
