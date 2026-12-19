"""Cross-core parity: one TSV fixture, parsed by the Python and Rust grammars.

The Rust side reads the same file in rust/tests/parity.rs. Run from the
repo root:

    python -m unittest tests.test_parity
"""
from __future__ import annotations

import unittest
from pathlib import Path

from savvy.grammar import parse_line

FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "parity.tsv"
HEADER = ["line", "element_ids", "verb", "coords", "element_id"]


def _unescape(field: str) -> str:
    """Single-pass \\t / \\n unescape (the fixture escapes tabs and newlines)."""
    out: list[str] = []
    i = 0
    while i < len(field):
        ch = field[i]
        if ch == "\\" and i + 1 < len(field) and field[i + 1] in "tn":
            out.append("\t" if field[i + 1] == "t" else "\n")
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _element_ids(field: str) -> set[int] | None:
    if field == "-":
        return None
    return {int(part) for part in field.split(",") if part.strip()}


def _coords(field: str) -> tuple[int, ...]:
    if field == "-":
        return ()
    return tuple(int(part) for part in field.split(","))


def load_fixture() -> list[tuple[str, str, str, str, str]]:
    rows: list[tuple[str, str, str, str, str]] = []
    for raw in FIXTURE.read_text(encoding="utf-8").splitlines():
        if not raw:
            continue
        fields = raw.split("\t")  # tiny TSV splitter: no csv module needed
        if fields == HEADER:
            continue
        if len(fields) != 5:
            raise AssertionError(f"bad fixture row ({len(fields)} fields): {raw!r}")
        rows.append((fields[0], fields[1], fields[2], fields[3], fields[4]))
    return rows


class GrammarParityTest(unittest.TestCase):
    def test_fixture_has_rows(self):
        self.assertGreaterEqual(len(load_fixture()), 40)

    def test_python_matches_fixture(self):
        for line, ids, verb, coords, element_id in load_fixture():
            with self.subTest(line=line):
                parsed = parse_line(_unescape(line), _element_ids(ids))
                if verb == "-":
                    self.assertIsNone(parsed)
                    continue
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed.verb, verb)
                self.assertEqual(parsed.coords, _coords(coords))
                self.assertEqual(
                    parsed.element_id, None if element_id == "-" else int(element_id)
                )


if __name__ == "__main__":
    unittest.main()
