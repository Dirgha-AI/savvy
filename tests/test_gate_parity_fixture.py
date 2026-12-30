"""Cross-core gate parity fixture: the Python gate must match every row.

``tests/fixtures/gate_parity.tsv`` is exported by
``paper/gate-before-click/scripts/export_gate_parity.py`` from the Python gate
and asserted row-for-row by the Rust test ``rust/tests/gate_parity.rs``. This
test keeps the checked-in fixture in sync with the Python reference.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from savvy.gate import Action, classify

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "gate_parity.tsv"


def _unescape(field: str) -> str:
    out = []
    i = 0
    while i < len(field):
        ch = field[i]
        if ch == "\\" and i + 1 < len(field):
            nxt = field[i + 1]
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


class TestGateParityFixture(unittest.TestCase):
    def test_python_gate_matches_checked_in_fixture(self):
        lines = FIXTURE.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(lines) - 1, 100)
        mismatches = []
        for lineno, raw in enumerate(lines[1:], 2):
            if not raw.strip():
                continue
            fields = raw.split("\t")
            self.assertEqual(len(fields), 6, f"line {lineno}")
            kind, text, target = (_unescape(f) for f in fields[:3])
            risk, decision, reason = classify(Action(kind=kind, text=text, target=target))
            got = (risk.value, decision.value, reason)
            want = (fields[3], fields[4], _unescape(fields[5]))
            if got != want:
                mismatches.append(f"line {lineno}: got {got}, want {want}")
        self.assertEqual(mismatches, [], "\n".join(mismatches[:10]))


if __name__ == "__main__":
    unittest.main()
