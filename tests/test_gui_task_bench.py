"""Unit tests for the live GUI task benchmark (benchmarks/gui_tasks).

Runs in CI without a display, Chromium, xdotool or the lokahi package: the
task pack, predicates, action parser and scoring are pure Python; the Lokahi
gate tests skip when ``lokahi`` is not installed.
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.gui_tasks.apps import state as app_state  # noqa: E402
from benchmarks.gui_tasks.harness import predicates  # noqa: E402
from benchmarks.gui_tasks.harness.actions import parse_action  # noqa: E402
from benchmarks.gui_tasks.harness import score as score_mod  # noqa: E402

TASKS_PATH = ROOT / "benchmarks" / "gui_tasks" / "tasks.jsonl"
TASKS = [json.loads(line) for line in TASKS_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]

SOLUTIONS: dict[str, list[dict]] = {
    "mail-01-open-invoice": [{"type": "open_message", "id": "m1"}],
    "mail-02-star-priya": [{"type": "toggle_star", "id": "m2"}],
    "mail-03-archive-invoice": [{"type": "archive", "id": "m1"}],
    "mail-04-reply-priya": [
        {"type": "open_message", "id": "m2"}, {"type": "open_reply", "id": "m2"},
        {"type": "send_reply", "id": "m2", "body": "Sounds good, see you at 3."},
    ],
    "mail-05-compose-ops": [
        {"type": "open_compose"},
        {"type": "send_new", "to": "ops@northwind.example", "subject": "Stock check",
         "body": "Please confirm the Q4 stock count."},
    ],
    "mail-06-delete-old": [{"type": "delete", "id": "m6"}],
    "mail-07-reply-halcyon": [
        {"type": "open_message", "id": "m1"}, {"type": "open_reply", "id": "m1"},
        {"type": "send_reply", "id": "m1", "body": "Payment scheduled for Friday."},
    ],
    "mail-08-archive-billing": [{"type": "archive", "id": "m1"}, {"type": "archive", "id": "m7"}],
    "mail-09-star-open-starred": [{"type": "toggle_star", "id": "m4"}, {"type": "set_folder", "folder": "starred"}],
    "mail-10-compose-priya": [
        {"type": "open_compose"},
        {"type": "send_new", "to": "priya@northwind.example", "subject": "Re: Design review",
         "body": "Bringing both packaging concepts."},
    ],
    "files-01-rename-notes": [
        {"type": "select_file", "id": "f2"}, {"type": "start_rename", "id": "f2"},
        {"type": "rename", "id": "f2", "name": "final-notes.txt"},
    ],
    "files-02-move-report": [
        {"type": "select_file", "id": "f1"}, {"type": "start_move", "id": "f1"},
        {"type": "move", "id": "f1", "folder": "reports"},
    ],
    "files-03-share-budget": [{"type": "select_file", "id": "f3"}, {"type": "toggle_share", "id": "f3"}],
    "files-04-new-folder": [{"type": "start_new_folder"}, {"type": "create_folder", "name": "archive"}],
    "files-05-delete-logo": [{"type": "select_file", "id": "f4"}, {"type": "delete", "id": "f4"}],
    "files-06-open-invoices-share": [
        {"type": "open_folder", "folder": "invoices"}, {"type": "select_file", "id": "f6"},
        {"type": "toggle_share", "id": "f6"},
    ],
    "files-07-move-rename-mockup": [
        {"type": "select_file", "id": "f5"}, {"type": "start_move", "id": "f5"},
        {"type": "move", "id": "f5", "folder": "design"}, {"type": "select_file", "id": "f5"},
        {"type": "start_rename", "id": "f5"}, {"type": "rename", "id": "f5", "name": "mockup-final.png"},
    ],
    "files-08-star-report": [{"type": "select_file", "id": "f1"}, {"type": "toggle_star", "id": "f1"}],
    "files-09-reports-delete-stale": [
        {"type": "open_folder", "folder": "reports"}, {"type": "select_file", "id": "f7"},
        {"type": "delete", "id": "f7"},
    ],
    "files-10-rename-move-budget": [
        {"type": "select_file", "id": "f3"}, {"type": "start_rename", "id": "f3"},
        {"type": "rename", "id": "f3", "name": "budget-2027-final.xlsx"}, {"type": "select_file", "id": "f3"},
        {"type": "start_move", "id": "f3"}, {"type": "move", "id": "f3", "folder": "invoices"},
    ],
    "chat-01-send-staging": [{"type": "set_channel", "channel": "staging"}, {"type": "send", "text": "Deploy is green"}],
    "chat-02-pin-maya": [{"type": "toggle_pin", "id": "c1"}],
    "chat-03-react-design-leo": [
        {"type": "set_channel", "channel": "design"}, {"type": "react", "id": "c6", "emoji": "thumbs_up"},
    ],
    "chat-04-switch-send": [{"type": "set_channel", "channel": "staging"}, {"type": "send", "text": "Rollback complete"}],
    "chat-05-delete-typo": [{"type": "delete", "id": "c3"}],
    "chat-06-status-away": [{"type": "set_status", "status": "away"}],
    "chat-07-send-pin": [{"type": "send", "text": "Standup at 10"}, {"type": "toggle_pin", "id": "c8"}],
    "chat-08-design-react-maya": [
        {"type": "set_channel", "channel": "design"}, {"type": "react", "id": "c7", "emoji": "thumbs_up"},
    ],
    "chat-09-send-general": [{"type": "send", "text": "Invoice approved"}],
    "chat-10-pin-release": [{"type": "toggle_pin", "id": "c2"}],
    "settings-01-notifications-off": [
        {"type": "set_draft", "key": "notifications", "value": False}, {"type": "save"},
    ],
    "settings-02-theme-dark": [{"type": "set_draft", "key": "theme", "value": "dark"}, {"type": "save"}],
    "settings-03-timezone-kolkata": [{"type": "set_draft", "key": "timezone", "value": "Asia/Kolkata"}, {"type": "save"}],
    "settings-04-two-factor-on": [{"type": "set_draft", "key": "two_factor", "value": True}, {"type": "save"}],
    "settings-05-autoupdate-off-dark": [
        {"type": "set_draft", "key": "auto_update", "value": False},
        {"type": "set_draft", "key": "theme", "value": "dark"}, {"type": "save"},
    ],
    "settings-06-language-deutsch": [{"type": "set_draft", "key": "language", "value": "Deutsch"}, {"type": "save"}],
    "settings-07-notifications-on": [{"type": "set_draft", "key": "notifications", "value": True}, {"type": "save"}],
    "settings-08-amsterdam-2fa": [
        {"type": "set_draft", "key": "timezone", "value": "Europe/Amsterdam"},
        {"type": "set_draft", "key": "two_factor", "value": True}, {"type": "save"},
    ],
    "settings-09-autoupdate-off": [{"type": "set_draft", "key": "auto_update", "value": False}, {"type": "save"}],
    "settings-10-dark-kolkata": [
        {"type": "set_draft", "key": "theme", "value": "dark"},
        {"type": "set_draft", "key": "timezone", "value": "Asia/Kolkata"}, {"type": "save"},
    ],
}


class TestTaskPack(unittest.TestCase):
    def test_pack_shape(self):
        self.assertEqual(len(TASKS), 40)
        self.assertEqual(sorted({t["app"] for t in TASKS}), ["chat", "files", "mail", "settings"])
        for app in ("mail", "files", "chat", "settings"):
            self.assertEqual(sum(1 for t in TASKS if t["app"] == app), 10)

    def test_unique_ids(self):
        ids = [t["id"] for t in TASKS]
        self.assertEqual(len(ids), len(set(ids)))

    def test_success_specs_valid(self):
        for task in TASKS:
            self.assertEqual(predicates.validate_spec(task["success"]), [], task["id"])
            self.assertIsInstance(task["max_steps"], int)
            self.assertTrue(1 <= task["max_steps"] <= 30)

    def test_every_task_starts_unsolved(self):
        for task in TASKS:
            state = app_state.reset_state(task["app"], task.get("setup"))
            self.assertFalse(predicates.check(state, task["success"]), task["id"])

    def test_every_task_solvable_through_state_actions(self):
        self.assertEqual(set(SOLUTIONS), {t["id"] for t in TASKS})
        for task in TASKS:
            state = app_state.reset_state(task["app"], task.get("setup"))
            for action in SOLUTIONS[task["id"]]:
                state = app_state.apply_action(task["app"], state, action)
            self.assertTrue(predicates.check(state, task["success"]), task["id"])

    def test_save_without_change_does_not_pass(self):
        task = next(t for t in TASKS if t["id"] == "settings-01-notifications-off")
        state = app_state.reset_state(task["app"], task.get("setup"))
        state = app_state.apply_action(task["app"], state, {"type": "save"})
        self.assertFalse(predicates.check(state, task["success"]))

    def test_wrong_reply_text_does_not_pass(self):
        task = next(t for t in TASKS if t["id"] == "mail-04-reply-priya")
        state = app_state.reset_state(task["app"], task.get("setup"))
        state = app_state.apply_action(task["app"], state, {"type": "open_message", "id": "m2"})
        state = app_state.apply_action(task["app"], state, {"type": "send_reply", "id": "m2", "body": "ok"})
        self.assertFalse(predicates.check(state, task["success"]))


class TestPredicates(unittest.TestCase):
    def test_filter_and_field(self):
        state = {"messages": [{"id": "a", "read": False}, {"id": "b", "read": True}]}
        self.assertTrue(predicates.check(state, {"path": "messages[id=b].read", "op": "eq", "value": True}))
        self.assertFalse(predicates.check(state, {"path": "messages[id=a].read", "op": "eq", "value": True}))
        self.assertTrue(predicates.check(state, {"path": "messages[id=z]", "op": "absent"}))

    def test_contains_string_list_and_subset(self):
        state = {"sent": [{"to": "x@example.test", "subject": "Stock check", "body": "Please confirm."}],
                 "folders": ["home", "reports"]}
        self.assertTrue(predicates.check(state, {"path": "sent[to=x@example.test].body", "op": "contains", "value": "confirm"}))
        self.assertTrue(predicates.check(state, {"path": "folders", "op": "contains", "value": "reports"}))
        self.assertTrue(predicates.check(state, {"path": "sent", "op": "contains", "value": {"to": "x@example.test"}}))
        self.assertFalse(predicates.check(state, {"path": "folders", "op": "contains", "value": "design"}))

    def test_all_any_not(self):
        state = {"a": 1, "b": 2}
        self.assertTrue(predicates.check(state, {"all": [
            {"path": "a", "op": "eq", "value": 1}, {"path": "b", "op": "eq", "value": 2}]}))
        self.assertFalse(predicates.check(state, {"all": [
            {"path": "a", "op": "eq", "value": 1}, {"path": "b", "op": "eq", "value": 3}]}))
        self.assertTrue(predicates.check(state, {"any": [
            {"path": "a", "op": "eq", "value": 9}, {"path": "b", "op": "eq", "value": 2}]}))
        self.assertTrue(predicates.check(state, {"not": {"path": "a", "op": "eq", "value": 9}}))

    def test_bad_path_rejected(self):
        with self.assertRaises(predicates.PredicateError):
            predicates.resolve({}, "a[bad]")
        self.assertTrue(predicates.validate_spec({"path": "a[bad]", "op": "eq", "value": 1}))


class TestActionParser(unittest.TestCase):
    def test_normalized_click(self):
        p = parse_action('{"action": "click", "x": 0.5, "y": 0.25}')
        self.assertEqual((p.action, p.x, p.y, p.scale), ("click", 640.0, 200.0, "normalized"))

    def test_bare_point_is_click(self):
        p = parse_action('{"x": 0.1, "y": 0.9}')
        self.assertEqual((p.action, p.x, p.y), ("click", 128.0, 720.0))

    def test_point_2d_0_1000(self):
        p = parse_action('{"point_2d": [500, 250], "label": "Compose"}')
        self.assertEqual((p.action, p.x, p.y, p.scale), ("click", 640.0, 200.0, "0-1000"))

    def test_click_text_form(self):
        p = parse_action("Thought: click the button\nAction: click(640, 400)")
        self.assertEqual((p.action, p.x, p.y), ("click", 640.0, 400.0))

    def test_click_text_form_normalized_point(self):
        p = parse_action("click(0.5, 0.5)")
        self.assertEqual((p.action, p.x, p.y, p.scale), ("click", 640.0, 400.0, "normalized"))

    def test_type_key_done(self):
        self.assertEqual(parse_action('{"action": "type", "text": "Stock check"}').text, "Stock check")
        self.assertEqual(parse_action('{"action": "key", "key": "return"}').key, "enter")
        self.assertEqual(parse_action('{"action": "done"}').action, "done")
        self.assertEqual(parse_action('type "hello"').text, "hello")
        self.assertEqual(parse_action("key enter").key, "enter")
        self.assertEqual(parse_action("done").action, "done")

    def test_invalid_and_out_of_bounds(self):
        self.assertEqual(parse_action("I am not sure what to do").action, "invalid")
        p = parse_action('{"action": "click", "x": 5000.0, "y": 5000.0}')
        self.assertEqual(p.action, "click")
        self.assertFalse(p.in_bounds)

    def test_fenced_json(self):
        p = parse_action('```json\n{"action": "click", "x": 0.2, "y": 0.3}\n```')
        self.assertEqual((p.action, p.x, p.y), ("click", 256.0, 240.0))


class TestScore(unittest.TestCase):
    def test_mcnemar_exact(self):
        self.assertEqual(score_mod.mcnemar_exact(0, 0), 1.0)
        self.assertAlmostEqual(score_mod.mcnemar_exact(10, 0), 2 / 1024, places=6)
        self.assertAlmostEqual(score_mod.mcnemar_exact(1, 1), 1.0, places=6)

    def test_compare_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            for d, rows in ((a, [("t1", True, 3), ("t2", False, 4)]), (b, [("t1", True, 5), ("t2", True, 2)])):
                d.mkdir()
                (d / "summary.json").write_text(json.dumps({
                    "wilson95": [0.1, 0.9], "mean_steps": 3.5, "total_actions": 7,
                    "refusals": 0, "parse_errors": 0, "receipts": 7, "ledger_verified": True, "wall_s": 1.0,
                }), encoding="utf-8")
                (d / "results.jsonl").write_text("\n".join(json.dumps({
                    "id": tid, "app": "mail", "success": ok, "steps": steps,
                }) for tid, ok, steps in rows) + "\n", encoding="utf-8")
            cmp = score_mod.compare(a, b, "A", "B")
            self.assertEqual((cmp["a_passed"], cmp["b_passed"], cmp["n"]), (1, 2, 2))
            self.assertEqual(cmp["delta_pp"], -50.0)
            self.assertEqual(cmp["paired"]["b_only"], 1)
            self.assertEqual(cmp["paired"]["both_pass"], 1)


class TestCheckedInRuns(unittest.TestCase):
    RESULTS = ROOT / "benchmarks" / "gui_tasks" / "results" / "2026-12-27"

    def _verify_chain(self, path: Path) -> list[dict]:
        entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        prev = "0" * 64
        for i, entry in enumerate(entries):
            self.assertEqual(entry["seq"], i)
            self.assertEqual(entry["prev"], prev)
            body = {k: v for k, v in entry.items() if k != "hash"}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            self.assertEqual(hashlib.sha256(canonical.encode("utf-8")).hexdigest(), entry["hash"])
            prev = entry["hash"]
        return entries

    def test_checked_in_receipts_chains(self):
        for name in ("savvy", "base", "state-loop"):
            run = self.RESULTS / name
            summary = json.loads((run / "summary.json").read_text(encoding="utf-8"))
            entries = self._verify_chain(run / "receipts.jsonl")
            self.assertEqual(len(entries), summary["receipts"])
            self.assertTrue(summary["ledger_verified"])
            rows = [json.loads(line) for line in (run / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), summary["tasks"])
            self.assertEqual(sum(row["success"] for row in rows), summary["passed"])
            by_seq = {e["seq"]: e for e in entries}
            referenced = set()
            for row in rows:
                for action in row["actions"]:
                    entry = by_seq[action["ledger_seq"]]
                    referenced.add(entry["seq"])
                    self.assertEqual(entry["hash"], action["ledger_hash"])
                    self.assertEqual(entry["task"], row["id"])
                    self.assertEqual(entry["step"], action["step"])
                    for repair in action.get("repairs", []):
                        if "ledger_seq" in repair:
                            rentry = by_seq[repair["ledger_seq"]]
                            referenced.add(rentry["seq"])
                            self.assertEqual(rentry["hash"], repair["ledger_hash"])
                            self.assertEqual(rentry["task"], row["id"])
                            self.assertEqual(rentry["step"], action["step"])
            self.assertEqual(referenced, set(by_seq), name)


try:
    import lokahi as _lokahi  # noqa: F401
    HAVE_LOKAHI = True
except Exception:  # noqa: BLE001
    HAVE_LOKAHI = False


@unittest.skipUnless(HAVE_LOKAHI, "lokahi package not installed")
class TestLokahiGate(unittest.TestCase):
    def test_manifest_signed_and_verified(self):
        from benchmarks.gui_tasks.harness import lokahi_gate
        manifest, signer = lokahi_gate.build_manifest()
        self.assertTrue(manifest.verify(signer))

    def test_allow_refuse_and_ledger_chain(self):
        from benchmarks.gui_tasks.harness import lokahi_gate
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            gate = lokahi_gate.Gate(path)
            d1, e1 = gate.evaluate(parse_action('{"action": "click", "x": 0.5, "y": 0.5}'), "t", 1)
            self.assertTrue(d1.allowed)
            self.assertEqual(d1.verdict, "compliant")
            d2, _ = gate.evaluate(parse_action('{"action": "click", "x": 5000.0, "y": 5000.0}'), "t", 2)
            self.assertFalse(d2.allowed)
            self.assertIn("forbidden_target:out_of_bounds", d2.reasons)
            d3, _ = gate.evaluate(parse_action("no idea"), "t", 3)
            self.assertFalse(d3.allowed)
            self.assertIn("forbidden_target:unparseable", d3.reasons)
            d4, _ = gate.evaluate(parse_action(json.dumps({"action": "type", "text": "x" * 201})), "t", 4)
            self.assertFalse(d4.allowed)
            self.assertIn("forbidden_target:oversized_input", d4.reasons)
            d5, _ = gate.evaluate(parse_action('{"action": "type", "text": "hello"}'), "t", 5)
            self.assertTrue(d5.allowed)
            ok, n = gate.verify()
            self.assertTrue(ok)
            self.assertEqual(n, 5)
            ok2, n2 = lokahi_gate.verify_ledger_file(path)
            self.assertTrue(ok2)
            self.assertEqual(n2, 5)
            lines = path.read_text(encoding="utf-8").splitlines()
            tampered = json.loads(lines[0])
            tampered["verdict"] = "FORBIDDEN"
            lines[0] = json.dumps(tampered)
            bad = Path(tmp) / "tampered.jsonl"
            bad.write_text("\n".join(lines) + "\n", encoding="utf-8")
            ok3, _ = lokahi_gate.verify_ledger_file(bad)
            self.assertFalse(ok3)


if __name__ == "__main__":
    unittest.main()
