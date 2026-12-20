"""Cross-platform a11y adapter tests: shared conformance + edge cases.

Every adapter runs the same canonical conformance suite against its
platform-shaped fixture over an injected JSON/text transport. No platform
library, D-Bus bus, PowerShell, osascript or screen is touched.
"""
import copy
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.a11y import (  # noqa: E402
    ADAPTER_BACKENDS,
    A11yAdapter,
    AccessKitAdapter,
    AtspiAdapter,
    AxAdapter,
    CanonicalTree,
    JsonTextTransport,
    ObserveOnlySession,
    UiaAdapter,
)
from savvy.a11y_conformance import run_conformance  # noqa: E402
from savvy.gate import GateDecision, Risk  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "a11y"
SRC = ROOT / "src"

CASES = (
    ("atspi", AtspiAdapter, "atspi.json"),
    ("uia", UiaAdapter, "uia.json"),
    ("ax", AxAdapter, "ax.json"),
    ("accesskit", AccessKitAdapter, "accesskit.json"),
)


def _fixture_text(filename: str) -> str:
    return (FIXTURES / filename).read_text(encoding="utf-8")


def _oversized(filename: str, adapter_name: str) -> str:
    data = json.loads(_fixture_text(filename))
    if adapter_name == "ax":
        data["AXChildren"] = copy.deepcopy(data["AXChildren"]) * 20
    else:
        data["root"]["children"] = copy.deepcopy(data["root"]["children"]) * 20
    return json.dumps(data)


class ConformanceSuiteTests(unittest.TestCase):
    def test_conformance_suite_passes_for_each_adapter(self):
        for name, factory, filename in CASES:
            with self.subTest(adapter=name):
                report = run_conformance(
                    factory,
                    _fixture_text(filename),
                    _oversized(filename, name),
                    expected_source=name,
                )
                self.assertTrue(report.ok, report.summary())
                self.assertEqual(report.adapter, name)
                self.assertEqual(
                    [check.name for check in report.checks],
                    [
                        "normalization",
                        "role_name_lookup",
                        "stable_refs_ids",
                        "absent_backend_unavailable",
                        "bounded_tree_size",
                        "observe_only_gate_first",
                    ],
                )
                self.assertEqual(report.failures, ())

    def test_dict_and_text_payloads_produce_same_canonical_tree(self):
        for name, factory, filename in CASES:
            with self.subTest(adapter=name):
                text = _fixture_text(filename)
                data = json.loads(text)
                from_text = factory(JsonTextTransport(text)).snapshot()
                from_dict = factory(JsonTextTransport(data)).snapshot()
                sig_text = [
                    (node.ref, node.id, node.role, node.name, node.states,
                     node.actions, node.bounds)
                    for node in from_text.nodes()
                ]
                sig_dict = [
                    (node.ref, node.id, node.role, node.name, node.states,
                     node.actions, node.bounds)
                    for node in from_dict.nodes()
                ]
                self.assertTrue(from_text.available, from_text.reason)
                self.assertTrue(from_dict.available, from_dict.reason)
                self.assertEqual(sig_text, sig_dict)

    def test_banner_prefixed_json_text_is_tolerated(self):
        for name, factory, filename in CASES:
            with self.subTest(adapter=name):
                payload = "D-Bus reply header\nCopyright\n" + _fixture_text(filename)
                tree = factory(JsonTextTransport(payload)).snapshot()
                self.assertTrue(tree.available, tree.reason)
                self.assertEqual(tree.node_count, 8)

    def test_malformed_scalar_payload_is_unavailable_for_every_adapter(self):
        for name, factory, _ in CASES:
            with self.subTest(adapter=name):
                tree = factory(JsonTextTransport("42")).snapshot()
                self.assertFalse(tree.available)
                self.assertIsNone(tree.root)
                self.assertIn("malformed", tree.reason)
                self.assertEqual(tree.warnings, ())


class AdapterEdgeTests(unittest.TestCase):
    def test_uia_flat_driver_rows_become_canonical_tree(self):
        rows = [
            {"ref": 1, "role": "Window", "name": "Notepad",
             "bounds": [0, 0, 800, 600], "enabled": True, "offscreen": False},
            {"ref": 2, "role": "Button", "name": "Save",
             "bounds": [10, 10, 80, 24], "enabled": True, "offscreen": False,
             "actions": ["Invoke"]},
            {"ref": 3, "role": "Button", "name": "Hidden",
             "bounds": [10, 40, 80, 24], "enabled": True, "offscreen": True},
        ]
        tree = UiaAdapter(JsonTextTransport(rows)).snapshot()
        self.assertTrue(tree.available, tree.reason)
        self.assertEqual(tree.root.role, "application")
        save = tree.find("Save", role="button")
        self.assertIsNotNone(save)
        self.assertEqual(save.actions, ("click",))
        self.assertIsNone(tree.find("Hidden"))
        self.assertIsNotNone(tree.find("Hidden", include_hidden=True))

    def test_ax_malformed_children_fail_closed(self):
        payload = {"AXRole": "AXWindow", "AXTitle": "Bad", "AXChildren": "nope"}
        tree = AxAdapter(JsonTextTransport(payload)).snapshot()
        self.assertFalse(tree.available)
        self.assertIn("AXChildren", tree.reason)

    def test_missing_geometry_keeps_node_with_warning(self):
        payload = {
            "role": "window",
            "label": "Win",
            "bounds": {"x": 0, "y": 0, "width": 100, "height": 100},
            "children": [{"role": "button", "label": "NoBox"}],
        }
        tree = AccessKitAdapter(JsonTextTransport(payload)).snapshot()
        self.assertTrue(tree.available, tree.reason)
        node = tree.find("NoBox")
        self.assertIsNotNone(node)
        self.assertIsNone(node.bounds)
        self.assertTrue(any("missing geometry" in w for w in tree.warnings))

    def test_unknown_role_and_action_are_normalized_not_dropped(self):
        payload = {
            "role": "custom_widget",
            "label": "Widget",
            "bounds": [0, 0, 10, 10],
            "actions": ["DoCustom"],
        }
        tree = AccessKitAdapter(JsonTextTransport(payload)).snapshot()
        self.assertTrue(tree.available, tree.reason)
        node = tree.root
        self.assertEqual(node.role, "custom_widget")
        self.assertEqual(node.actions, ("docustom",))

    def test_invalid_bounds_values_are_not_invented(self):
        payload = {
            "role": "button",
            "label": "Odd",
            "bounds": ["x", 2, None, "bad"],
        }
        tree = AccessKitAdapter(JsonTextTransport(payload)).snapshot()
        self.assertTrue(tree.available, tree.reason)
        self.assertIsNone(tree.root.bounds)
        self.assertTrue(any("missing geometry" in w for w in tree.warnings))

    def test_constructor_validates_bounds_limits(self):
        for kwargs in (
            {"max_nodes": 0}, {"max_nodes": -1}, {"max_nodes": True},
            {"max_depth": -1}, {"max_depth": False},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    AccessKitAdapter(None, **kwargs)

    def test_transport_calls_and_error_are_recorded(self):
        transport = JsonTextTransport({"role": "button", "label": "B"})
        adapter = AccessKitAdapter(transport)
        adapter.snapshot()
        adapter.snapshot()
        self.assertEqual(transport.calls, 2)
        self.assertEqual(adapter.reads, 2)
        failing = JsonTextTransport(error=RuntimeError("bus down"))
        tree = AccessKitAdapter(failing).snapshot()
        self.assertFalse(tree.available)
        self.assertIn("transport error", tree.reason)
        self.assertIn("bus down", tree.reason)
        self.assertEqual(failing.calls, 1)

    def test_backend_metadata_is_recorded_not_bundled(self):
        expected = {
            "atspi": "LGPL-2.1-only",
            "uia": "Proprietary-OS-API",
            "ax": "Proprietary-OS-API",
            "accesskit": "BSD-3-Clause",
        }
        self.assertEqual(set(ADAPTER_BACKENDS), set(expected))
        for name, factory, _ in CASES:
            with self.subTest(adapter=name):
                adapter = factory()
                meta = adapter.backend
                self.assertEqual(meta["adapter"], name)
                self.assertEqual(meta["spdx"], expected[name])
                self.assertIs(meta["bundled"], False)
                self.assertEqual(tuple(meta["python_imports"]), ())
                self.assertTrue(meta["notes"])

    def test_importing_a11y_loads_no_platform_library(self):
        code = (
            "import sys\n"
            "import savvy.a11y\n"
            "banned = ['gi', 'pyatspi', 'pyatom', 'atomac', 'objc',\n"
            "          'AppKit', 'Quartz', 'dbus', 'uiautomation']\n"
            "print(','.join(name for name in banned if name in sys.modules))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=env, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_observe_only_session_proposals_are_gate_first(self):
        text = _fixture_text("accesskit.json")
        transport = JsonTextTransport(text)
        session = ObserveOnlySession(AccessKitAdapter(transport))
        tree = session.observe()
        self.assertIsInstance(tree, CanonicalTree)
        self.assertTrue(tree.available)
        self.assertEqual(session.find("Save").role, "button")
        click = session.propose("click", ref=2)
        self.assertEqual(click.risk, Risk.WRITE)
        self.assertEqual(click.decision, GateDecision.ALLOW)
        self.assertFalse(click.executed)
        self.assertEqual(click.target_ref, 2)
        typed = session.propose("type", text="hello")
        self.assertEqual(typed.risk, Risk.WRITE)
        self.assertEqual(typed.decision, GateDecision.ALLOW)
        self.assertFalse(typed.executed)
        blocked = session.propose("type", text="password: hunter2")
        self.assertEqual(blocked.decision, GateDecision.BLOCK)
        self.assertFalse(blocked.executed)
        confirm = session.propose("click", text="delete file")
        self.assertEqual(confirm.decision, GateDecision.CONFIRM)
        self.assertFalse(confirm.executed)
        self.assertEqual(transport.calls, 1)

    def test_adapter_base_is_observe_only(self):
        adapter = A11yAdapter(None)
        self.assertFalse(adapter.snapshot().available)
        for method in ("click", "type", "press", "invoke", "perform", "act"):
            self.assertFalse(hasattr(adapter, method))


if __name__ == "__main__":
    unittest.main()
