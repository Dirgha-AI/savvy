"""Conformance-gated skill registry tests: temp skills, synthetic tasks."""
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.skill_conformance import (  # noqa: E402
    ERROR,
    FAIL,
    PASS,
    ConformantSkillRegistry,
    SkillGate,
    cli_gate,
)

# Tiny evaluator: run the program's own main.py, propagating its output and
# exit code so a broken control can fail the way a real one would.
EVALUATE = """\
import runpy
import sys
from pathlib import Path

runpy.run_path(str(Path(sys.argv[1]) / "main.py"), run_name="__main__")
"""

BASELINE = "print('{\"score\": 1, \"passed\": true}')\n"
# A proper negative control: scores worse and exits nonzero -> conformant.
BROKEN = "print('{\"score\": 0.1}')\nraise SystemExit(1)\n"
# A broken control that still passes -> nonconformant.
BROKEN_PASSES = "print('{\"score\": 2, \"passed\": true}')\n"

SKILL = """\
---
name: {name}
description: {name} helper
keywords: screen
---

# {name}
"""


def write_skill(root, name):
    directory = Path(root) / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(SKILL.format(name=name), encoding="utf-8")
    return directory


def make_task(root, name="task-a", baseline=BASELINE, broken=BROKEN, evaluate=EVALUATE):
    task = Path(root) / name
    (task / "program_0").mkdir(parents=True)
    (task / "broken_program").mkdir()
    (task / "task.md").write_text("# Task\n", encoding="utf-8")
    (task / "spec.json").write_text(
        json.dumps({"metric": "score", "direction": "maximize"}), encoding="utf-8")
    (task / "evaluate.py").write_text(evaluate, encoding="utf-8")
    (task / "program_0" / "main.py").write_text(baseline, encoding="utf-8")
    (task / "broken_program" / "main.py").write_text(broken, encoding="utf-8")
    return task


class SkillConformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-skill-gate-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.skills_root = self.root / "skills"
        self.tasks_root = self.root / "tasks"
        self.skills_root.mkdir()
        self.tasks_root.mkdir()

    def registry(self, *names, conformance_root=None):
        for name in names:
            write_skill(self.skills_root, name)
        return ConformantSkillRegistry(self.skills_root, conformance_root)

    # -- gate verdicts -----------------------------------------------------

    def test_gate_pass_enables(self):
        registry = self.registry("alpha")
        gate = registry.gate("alpha", make_task(self.tasks_root))
        self.assertIsInstance(gate, SkillGate)
        self.assertEqual(gate.status, PASS, gate.detail)
        self.assertTrue(gate.checked_at)
        self.assertTrue(registry.enabled("alpha"))
        self.assertEqual(registry.require("alpha").name, "alpha")

    def test_broken_task_disables(self):
        registry = self.registry("alpha")
        gate = registry.gate("alpha", make_task(self.tasks_root, broken=BROKEN_PASSES))
        self.assertEqual(gate.status, FAIL, gate.detail)
        self.assertFalse(registry.enabled("alpha"))
        with self.assertRaises(PermissionError) as ctx:
            registry.require("alpha")
        self.assertEqual(str(ctx.exception),
                         "skill alpha has no passing conformance gate")

    def test_score_only_broken_disables(self):
        # Prints {"score": 0.1} with exit 0: the runner counts it as passing.
        registry = self.registry("alpha")
        gate = registry.gate("alpha", make_task(
            self.tasks_root, broken="print('{\"score\": 0.1}')\n"))
        self.assertEqual(gate.status, FAIL, gate.detail)
        self.assertFalse(registry.enabled("alpha"))

    def test_missing_task_dir_is_error(self):
        registry = self.registry("alpha")
        gate = registry.gate("alpha", self.tasks_root / "does-not-exist")
        self.assertEqual(gate.status, ERROR)
        self.assertIn("not found", gate.detail)
        self.assertFalse(registry.enabled("alpha"))

    def test_error_task_disables(self):
        registry = self.registry("alpha")
        gate = registry.gate("alpha", make_task(self.tasks_root, evaluate="print('banana')\n"))
        self.assertEqual(gate.status, ERROR, gate.detail)
        self.assertFalse(registry.enabled("alpha"))

    # -- registry surface --------------------------------------------------

    def test_expose_filters_to_enabled(self):
        registry = self.registry("alpha", "beta")
        registry.gate("alpha", make_task(self.tasks_root))
        self.assertEqual([skill.name for skill in registry.expose("screen")], ["alpha"])
        registry.gate("beta", make_task(self.tasks_root, name="task-b",
                                        broken=BROKEN_PASSES))
        self.assertEqual([skill.name for skill in registry.expose("screen")], ["alpha"])

    def test_require_without_gate_raises(self):
        registry = self.registry("alpha")
        with self.assertRaises(PermissionError):
            registry.require("alpha")
        with self.assertRaises(PermissionError):
            registry.require("unknown")

    def test_gates_map_is_sorted_copy(self):
        registry = self.registry("alpha", "beta")
        task = make_task(self.tasks_root)
        registry.gate("beta", task)
        registry.gate("alpha", task)
        gates = registry.gates()
        self.assertEqual(list(gates), ["alpha", "beta"])
        gates.pop("alpha")
        self.assertIn("alpha", registry.gates())

    def test_conformance_root_resolves_relative_task(self):
        registry = self.registry("alpha", conformance_root=self.tasks_root)
        make_task(self.tasks_root, name="rel-task")
        gate = registry.gate("alpha", "rel-task")
        self.assertEqual(gate.status, PASS, gate.detail)
        self.assertEqual(gate.task_dir, self.tasks_root / "rel-task")

    def test_determinism(self):
        registry = self.registry("beta", "alpha")
        task = make_task(self.tasks_root)
        first = registry.gate("alpha", task)
        second = registry.gate("alpha", task)
        self.assertEqual(first.status, second.status)
        fresh = ConformantSkillRegistry(self.skills_root)
        fresh.gate("alpha", task)
        self.assertEqual(fresh.gates()["alpha"].status, first.status)
        self.assertEqual([skill.name for skill in fresh.expose("screen")], ["alpha"])

    # -- CLI ---------------------------------------------------------------

    def test_cli_gate_exit_codes(self):
        write_skill(self.skills_root, "alpha")
        good = make_task(self.tasks_root)
        bad = make_task(self.tasks_root, name="task-b", broken=BROKEN_PASSES)
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_gate(self.skills_root, good, "alpha"), 0)
        self.assertIn("alpha", out.getvalue())
        self.assertIn(PASS, out.getvalue())
        with redirect_stdout(StringIO()):
            self.assertEqual(cli_gate(self.skills_root, bad, "alpha"), 1)


if __name__ == "__main__":
    unittest.main()
