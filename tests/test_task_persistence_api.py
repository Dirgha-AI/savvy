"""Guards for the task-persistence split.

The store was one 1329-line module; ENGINEERING-STANDARDS rule 1 caps source
files at 800 lines. These tests pin the two things the split must not break:
the import-compatible public surface and the module-size budget.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import savvy.task_persistence as shim  # noqa: E402
import savvy.task_store as package  # noqa: E402

LINE_CEILING = 800
SHIM_CEILING = 200
PACKAGE_DIR = ROOT / "src" / "savvy" / "task_store"


class PublicApiCompatibilityTests(unittest.TestCase):
    def test_every_shim_export_is_the_package_object(self):
        for name in shim.__all__:
            with self.subTest(name=name):
                self.assertIs(getattr(shim, name), getattr(package, name))

    def test_private_legacy_names_still_resolve(self):
        # In-tree callers and older receipts reference these; the split kept
        # them as aliases rather than silently dropping them.
        self.assertTrue(shim._SCHEMA)
        self.assertTrue(shim._REQUIRED_TABLES)
        self.assertTrue(callable(shim._chmod_0600))
        self.assertTrue(callable(shim._init_lock))

    def test_error_codes_are_unchanged(self):
        expected = {
            shim.PersistenceError: "task_store_error",
            shim.StoreCorruptError: "task_store_corrupt",
            shim.EventConflictError: "event_conflict",
            shim.TaskAlreadyExistsError: "task_exists",
            shim.ApprovalConflictError: "approval_conflict",
            shim.ApprovalActionMismatchError: "approval_action_mismatch",
        }
        for error_type, code in expected.items():
            with self.subTest(error=error_type.__name__):
                self.assertEqual(error_type.code, code)

    def test_task_persistence_is_one_class_across_mixins(self):
        store = shim.TaskPersistence
        for method in ("create_task", "append_event", "apply_transition",
                       "record_decision", "consume_approval", "prune",
                       "close", "checkpoint"):
            with self.subTest(method=method):
                self.assertTrue(callable(getattr(store, method)))


class ModuleSizeTests(unittest.TestCase):
    def test_store_modules_stay_under_the_line_ceiling(self):
        modules = sorted(PACKAGE_DIR.glob("*.py"))
        self.assertTrue(modules, "task_store package is missing its modules")
        for module in modules:
            with self.subTest(module=module.name):
                lines = len(module.read_text(encoding="utf-8").splitlines())
                self.assertLessEqual(
                    lines, LINE_CEILING,
                    f"{module.name} is {lines} lines (ceiling {LINE_CEILING})",
                )

    def test_compatibility_shim_stays_a_shim(self):
        lines = len(
            (ROOT / "src" / "savvy" / "task_persistence.py")
            .read_text(encoding="utf-8").splitlines()
        )
        self.assertLessEqual(lines, SHIM_CEILING)


if __name__ == "__main__":
    unittest.main()
