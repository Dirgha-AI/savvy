"""Structural tests for notebooks/savvy_decider_kaggle.ipynb (stdlib only, no nbformat dependency)."""
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOTEBOOK_PATH = ROOT / "notebooks" / "savvy_decider_kaggle.ipynb"


def cell_source(cell):
    source = cell["source"]
    return "".join(source) if isinstance(source, list) else source


class SavvyDeciderNotebookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))

    def test_nbformat_is_4(self):
        self.assertEqual(self.nb["nbformat"], 4)
        self.assertIsInstance(self.nb["nbformat_minor"], int)
        self.assertIsInstance(self.nb["cells"], list)
        self.assertTrue(self.nb["cells"])

    def test_every_cell_has_type_source_and_metadata(self):
        for i, cell in enumerate(self.nb["cells"]):
            with self.subTest(cell=i):
                self.assertIn(cell.get("cell_type"), {"code", "markdown"})
                self.assertIn("metadata", cell)
                source = cell.get("source")
                self.assertTrue(
                    isinstance(source, str)
                    or (isinstance(source, list) and all(isinstance(line, str) for line in source))
                )
                self.assertTrue(cell_source(cell).strip())

    def test_code_cells_compile_and_have_no_outputs(self):
        code_cells = [c for c in self.nb["cells"] if c["cell_type"] == "code"]
        self.assertTrue(code_cells)
        for i, cell in enumerate(code_cells):
            with self.subTest(cell=i):
                compile(cell_source(cell), f"<notebook code cell {i}>", "exec")
                self.assertEqual(cell.get("outputs", []), [])
                self.assertIsNone(cell.get("execution_count"))

    def test_markdown_cells_are_non_empty(self):
        markdown_cells = [c for c in self.nb["cells"] if c["cell_type"] == "markdown"]
        self.assertTrue(markdown_cells)
        for i, cell in enumerate(markdown_cells):
            with self.subTest(cell=i):
                self.assertTrue(cell_source(cell).strip())

    def test_contains_dataset_glob_and_train_decider_invocation(self):
        text = "\n".join(cell_source(c) for c in self.nb["cells"])
        self.assertIn("/kaggle/input/**/train.jsonl", text)
        self.assertIn("train_decider.py", text)
        self.assertIn("--metrics-out", text)
        self.assertIn("/kaggle/working/metrics.json", text)

    def test_markdown_states_the_human_labels_rule(self):
        text = " ".join(cell_source(c) for c in self.nb["cells"] if c["cell_type"] == "markdown")
        self.assertIn("risk-v1 human labels", text)


if __name__ == "__main__":
    unittest.main()
