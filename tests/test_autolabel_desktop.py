"""Auto-label desktop grounding tests: pure filtering, normalization, CLI.

Nothing here touches the screen, PowerShell or a real UIA tree: the live path
takes injectable dump/shot/screen callables, and the CLI is driven through
--dump-file. Temporary output goes to tempfile.mkdtemp, never into the repo.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import autolabel_desktop as al  # noqa: E402
from savvy.drivers.uia import parse_dump  # noqa: E402

WIDTH, HEIGHT = 1000, 500
REF = "shot.png"


def element(role="Button", name="Save", bounds=(100, 100, 100, 50),
            enabled=True, offscreen=False, ref=1):
    return {"ref": ref, "role": role, "name": name, "bounds": list(bounds),
            "enabled": enabled, "offscreen": offscreen}


class FakeDump:
    """dump_tree stand-in; records the kwargs the script asked for."""

    def __init__(self, tree):
        self.tree = tree
        self.calls = []

    def __call__(self, max_depth=6, timeout_s=30):
        self.calls.append((max_depth, timeout_s))
        return self.tree


class FakeWindowDump:
    """dump_window_tree stand-in; records the window substring it was given."""

    def __init__(self, tree):
        self.tree = tree
        self.substrs = []

    def __call__(self, substr, max_depth=6, timeout_s=30):
        self.substrs.append(substr)
        return self.tree


class FakeShot:
    """capture_screenshot stand-in: writes nothing, returns known geometry."""

    def __init__(self, left=0, top=0, width=WIDTH, height=HEIGHT):
        self.geometry = {"left": left, "top": top,
                         "width": width, "height": height}
        self.paths = []

    def __call__(self, path):
        self.paths.append(str(path))
        return dict(self.geometry, path=str(path))


class RoleNounTests(unittest.TestCase):
    def test_every_required_role_has_a_noun(self):
        expected = {
            "Button": "button", "Edit": "text field", "MenuItem": "menu item",
            "TabItem": "tab", "CheckBox": "checkbox",
            "RadioButton": "radio button", "ComboBox": "dropdown",
            "ListItem": "list item", "Hyperlink": "link",
            "TreeItem": "tree item",
        }
        for role, noun in expected.items():
            self.assertEqual(al.role_noun(role), noun)
            self.assertEqual(al.ROLE_NOUN[role], noun)

    def test_role_lookup_is_case_and_space_insensitive(self):
        self.assertEqual(al.role_noun(" button "), "button")
        self.assertEqual(al.role_noun("MENUITEM"), "menu item")

    def test_non_interactive_and_junk_roles_are_none(self):
        for role in ("Window", "Pane", "Text", "Image", "ScrollBar", "", None, 7):
            self.assertIsNone(al.role_noun(role))

    def test_phrase_has_no_article_but_describe_does(self):
        self.assertEqual(al.noun_phrase(element()), "Save button")
        self.assertEqual(al.describe(element()), "the Save button")

    def test_phrase_needs_a_name(self):
        self.assertIsNone(al.noun_phrase(element(name="   ")))
        self.assertEqual(al.describe(element(name="")), "")


class FilterTests(unittest.TestCase):
    def test_keeps_the_interactive_control(self):
        rows = al.triples([element()], WIDTH, HEIGHT, REF)
        self.assertEqual(len(rows), 1)

    def test_skips_non_interactive_roles(self):
        tree = [element(role="Window", name="Notepad"),
                element(role="Text", name="status"),
                element(role="Pane", name="pane")]
        self.assertEqual(al.triples(tree, WIDTH, HEIGHT, REF), [])

    def test_skips_disabled(self):
        self.assertEqual(
            al.triples([element(enabled=False)], WIDTH, HEIGHT, REF), [])

    def test_skips_offscreen(self):
        self.assertEqual(
            al.triples([element(offscreen=True)], WIDTH, HEIGHT, REF), [])

    def test_skips_empty_and_whitespace_names(self):
        tree = [element(name=""), element(name="   "), element(name="\n\t")]
        self.assertEqual(al.triples(tree, WIDTH, HEIGHT, REF), [])

    def test_skips_zero_and_tiny_bounds(self):
        tree = [element(bounds=(10, 10, 0, 0)), element(bounds=(10, 10, 4, 4)),
                element(bounds=(10, 10, 5, 4))]
        self.assertEqual(al.triples(tree, WIDTH, HEIGHT, REF), [])

    def test_skips_centre_outside_the_frame(self):
        tree = [element(bounds=(-400, 100, 100, 50)),      # centre x < 0
                element(bounds=(990, 100, 100, 50)),       # centre x > 1
                element(bounds=(100, 490, 100, 50)),       # centre y > 1
                element(bounds=(100, -100, 100, 50))]      # centre y < 0
        self.assertEqual(al.triples(tree, WIDTH, HEIGHT, REF), [])

    def test_skips_non_dict_and_non_list_input(self):
        self.assertEqual(al.triples(None, WIDTH, HEIGHT, REF), [])
        self.assertEqual(al.triples("nope", WIDTH, HEIGHT, REF), [])
        self.assertEqual(al.triples([None, "x", 3], WIDTH, HEIGHT, REF), [])

    def test_missing_enabled_key_is_treated_as_enabled(self):
        el = element()
        del el["enabled"]
        self.assertEqual(len(al.triples([el], WIDTH, HEIGHT, REF)), 1)

    def test_rejects_bad_frame_and_ref(self):
        with self.assertRaises(ValueError):
            al.triples([element()], 0, HEIGHT, REF)
        with self.assertRaises(ValueError):
            al.triples([element()], WIDTH, HEIGHT, "  ")

    def test_window_rect_keeps_only_its_own_controls(self):
        inside = element(name="OK", bounds=(200, 200, 80, 30))
        outside = element(name="Desktop icon", bounds=(800, 400, 80, 30))
        rows = al.triples([inside, outside], WIDTH, HEIGHT, REF,
                          window=(150, 150, 300, 200))
        self.assertEqual(len(rows), 1)
        self.assertIn("Click on the OK button", rows[0]["messages"][0]["content"])

    def test_window_accepts_an_element_dict(self):
        win = element(role="Window", name="Notepad", bounds=(0, 0, 400, 300))
        rows = al.triples([win, element(name="Save")], WIDTH, HEIGHT, REF,
                          window=win)
        self.assertEqual(len(rows), 1)


class NormalizationTests(unittest.TestCase):
    def test_centre_is_normalized_and_three_decimals(self):
        rows = al.triples([element(bounds=(100, 100, 200, 100))], WIDTH, HEIGHT, REF)
        # centre (200, 150) of 1000x500 -> (0.200, 0.300)
        self.assertEqual(rows[0]["messages"][1]["content"], "0.200,0.300")

    def test_half_frame_centre(self):
        rows = al.triples([element(bounds=(0, 0, WIDTH, HEIGHT))], WIDTH, HEIGHT, REF)
        self.assertEqual(rows[0]["messages"][1]["content"], "0.500,0.500")

    def test_odd_pixel_centre_rounds(self):
        rows = al.triples([element(bounds=(0, 0, 101, 33))], 1000, 500, REF)
        # (50.5, 16.5) -> 0.051, 0.033
        self.assertEqual(rows[0]["messages"][1]["content"], "0.051,0.033")

    def test_dict_bounds_are_accepted(self):
        el = element()
        el["bounds"] = {"x": 0, "y": 0, "width": 1000, "height": 500}
        rows = al.triples([el], WIDTH, HEIGHT, REF)
        self.assertEqual(rows[0]["messages"][1]["content"], "0.500,0.500")


class RecordShapeTests(unittest.TestCase):
    def test_exact_record_keys_and_text(self):
        rows = al.triples([element()], WIDTH, HEIGHT, REF)
        self.assertEqual(sorted(rows[0]), ["images", "messages"])
        self.assertEqual(rows[0]["images"], [REF])
        self.assertEqual([m["role"] for m in rows[0]["messages"]],
                         ["user", "assistant"])
        self.assertEqual(
            rows[0]["messages"][0]["content"],
            "<image>Click on the Save button. Answer with the click point.")
        self.assertEqual(rows[0]["messages"][1]["content"], "0.150,0.250")

    def test_edit_renders_as_text_field(self):
        rows = al.triples([element(role="Edit", name="Text Editor",
                                   bounds=(10, 40, 780, 400))], WIDTH, HEIGHT, REF)
        self.assertEqual(rows[0]["messages"][0]["content"],
                         "<image>Click on the Text Editor text field. "
                         "Answer with the click point.")

    def test_row_matches_train_grounder_template(self):
        rows = al.triples([element()], WIDTH, HEIGHT, REF)
        cx, cy = (0.15, 0.25)
        self.assertEqual(rows[0]["messages"][0]["content"],
                         al.USER_TEMPLATE.format(instruction="Save button"))
        self.assertEqual(rows[0]["messages"][1]["content"], f"{cx:.3f},{cy:.3f}")

    def test_rows_are_json_round_trippable(self):
        rows = al.triples([element(name="Café")], WIDTH, HEIGHT, REF)
        again = json.loads(json.dumps(rows[0], ensure_ascii=False))
        self.assertEqual(again, rows[0])


class DeterminismAndDedupeTests(unittest.TestCase):
    def test_duplicate_name_and_centre_collapse(self):
        tree = [element(ref=1), element(ref=2), element(ref=3)]
        self.assertEqual(len(al.triples(tree, WIDTH, HEIGHT, REF)), 1)

    def test_same_name_different_place_is_kept(self):
        tree = [element(name="OK", bounds=(100, 100, 50, 20)),
                element(name="OK", bounds=(500, 100, 50, 20))]
        self.assertEqual(len(al.triples(tree, WIDTH, HEIGHT, REF)), 2)

    def test_order_is_independent_of_input_order(self):
        tree = [element(name="Zulu", bounds=(10, 10, 50, 20)),
                element(name="Alpha", bounds=(300, 10, 50, 20)),
                element(name="Mike", bounds=(10, 200, 50, 20))]
        forward = al.triples(tree, WIDTH, HEIGHT, REF)
        backward = al.triples(list(reversed(tree)), WIDTH, HEIGHT, REF)
        self.assertEqual(forward, backward)
        names = [r["messages"][0]["content"] for r in forward]
        self.assertEqual(names, sorted(names, key=str.casefold))

    def test_max_rows_caps_after_filtering(self):
        tree = [element(name=f"B{i}", bounds=(10 + i * 10, 10, 20, 20))
                for i in range(10)]
        self.assertEqual(len(al.triples(tree, WIDTH, HEIGHT, REF, max_rows=3)), 3)
        self.assertEqual(len(al.triples(tree, WIDTH, HEIGHT, REF, max_rows=0)), 0)
        self.assertEqual(len(al.triples(tree, WIDTH, HEIGHT, REF, max_rows=None)), 10)


class ManifestTests(unittest.TestCase):
    def test_manifest_fields(self):
        rows = al.triples([element()], WIDTH, HEIGHT, REF)
        manifest = al.build_manifest(rows, "Notepad", "a.txt - Notepad",
                                     "/tmp/shot.png", WIDTH, HEIGHT)
        self.assertEqual(manifest["schema"], al.SCHEMA)
        self.assertEqual(manifest["generator"], "scripts/autolabel_desktop.py")
        self.assertEqual(manifest["app"], "Notepad")
        self.assertEqual(manifest["window_title"], "a.txt - Notepad")
        self.assertEqual(manifest["screenshot"], "/tmp/shot.png")
        self.assertEqual((manifest["width"], manifest["height"]), (WIDTH, HEIGHT))
        self.assertEqual(manifest["rows"], len(rows))
        self.assertIn("T", manifest["created_utc"])
        self.assertIn("local only", manifest["privacy"])

    def test_manifest_is_json_serialisable_and_empty_safe(self):
        manifest = al.build_manifest([], "", "", "", 0, 0)
        self.assertEqual(manifest["rows"], 0)
        json.dumps(manifest)

    def test_app_hint(self):
        self.assertEqual(al.app_hint("notes.txt - Notepad"), "Notepad")
        self.assertEqual(al.app_hint("Notepad"), "")
        self.assertEqual(al.app_hint(""), "")


class WindowMatchTests(unittest.TestCase):
    def test_find_window_matches_substring_case_insensitively(self):
        tree = [element(role="Window", name="other.txt - Notepad",
                        bounds=(0, 0, 400, 300)),
                element(role="Window", name="savvy-probe-9.txt - Notepad",
                        bounds=(0, 0, 400, 300))]
        found, observed = al.find_window(tree, "SAVVY-PROBE-9")
        self.assertIsNotNone(found)
        self.assertIn("savvy-probe-9.txt - Notepad", found["name"])
        self.assertEqual(len(observed), 2)

    def test_find_window_reports_observed_names_on_miss(self):
        tree = [element(role="Window", name="Calculator")]
        found, observed = al.find_window(tree, "Notepad")
        self.assertIsNone(found)
        self.assertEqual(observed, ["Calculator"])

    def test_top_level_windows_falls_back_to_panes(self):
        tree = [element(role="Pane", name="Desktop"),
                element(role="Pane", name="app.exe")]
        self.assertEqual([e["name"] for e in al.top_level_windows(tree)], ["app.exe"])


class RepoGuardTests(unittest.TestCase):
    def test_refuses_a_path_inside_the_repo(self):
        with self.assertRaises(al.RepoWriteRefused):
            al.refuse_repo_path(ROOT / "datasets" / "autolabel-smoke")
        with self.assertRaises(al.RepoWriteRefused):
            al.refuse_repo_path(ROOT)

    def test_allows_a_path_outside_the_repo(self):
        outside = Path(tempfile.mkdtemp()) / "out"
        self.assertEqual(al.refuse_repo_path(outside), outside)

    def test_capture_checks_the_path_before_any_dump(self):
        dump = FakeDump([element()])
        with self.assertRaises(al.RepoWriteRefused):
            al.capture(ROOT / "tmp-out", dump=dump, shot=FakeShot(),
                       screen=al.screen_bounds)
        self.assertEqual(dump.calls, [])


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp()) / "run"

    def test_dry_run_writes_nothing(self):
        dump, shot = FakeDump([element()]), FakeShot()
        summary = al.capture(self.out, dump=dump, shot=shot,
                             screen=lambda: dict(shot.geometry), dry_run=True)
        self.assertEqual(summary["rows"], 1)
        self.assertFalse(summary["written"])
        self.assertFalse(self.out.exists())
        self.assertEqual(shot.paths, [])
        self.assertEqual(dump.calls, [(6, 30)])

    def test_live_pass_writes_rows_and_manifest(self):
        shot = FakeShot()
        scoped = FakeWindowDump([element(role="Window", name="probe.txt - Notepad",
                                   bounds=(0, 0, 500, 400)),
                           element(bounds=(100, 100, 100, 50))])
        summary = al.capture(self.out, dump=FakeDump(
            [element(role="Window", name="probe.txt - Notepad",
                     bounds=(0, 0, 500, 400))]),
            window_dump=scoped, shot=shot,
            screen=lambda: dict(shot.geometry), window="probe.txt")
        self.assertEqual(summary["rows"], 1)
        rows = [json.loads(line) for line in
                (self.out / "rows.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["images"], [str(self.out / "screenshot.png")])
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["rows"], 1)
        self.assertEqual(manifest["app"], "Notepad")
        self.assertEqual(shot.paths, [str(self.out / "screenshot.png")])

    def test_window_scope_excludes_overlapping_background_windows(self):
        """A browser control inside the window's rect must not become a label."""
        desktop = [element(role="Window", name="target.txt - Notepad",
                           bounds=(0, 0, 500, 400)),
                   element(name="Address and search bar", bounds=(100, 20, 300, 30))]
        scoped = FakeWindowDump([element(role="Window", name="target.txt - Notepad",
                                   bounds=(0, 0, 500, 400)),
                           element(role="Edit", name="Text Editor",
                                   bounds=(10, 40, 480, 340))])
        shot = FakeShot()
        summary = al.capture(self.out, dump=FakeDump(desktop), window_dump=scoped,
                             shot=shot, screen=lambda: dict(shot.geometry),
                             window="target.txt")
        self.assertEqual(summary["rows"], 1)
        text = (self.out / "rows.jsonl").read_text(encoding="utf-8")
        self.assertIn("Text Editor text field", text)
        self.assertNotIn("Address and search bar", text)

    def test_window_filter_drops_other_windows(self):
        tree = [element(role="Window", name="target.txt - Notepad",
                        bounds=(0, 0, 500, 400)),
                element(name="Inside", bounds=(100, 100, 60, 20)),
                element(name="Elsewhere", bounds=(700, 100, 60, 20))]
        shot = FakeShot()
        summary = al.capture(self.out, dump=FakeDump(tree),
                             window_dump=FakeWindowDump(tree),
                             shot=shot, screen=lambda: dict(shot.geometry),
                             window="target.txt")
        self.assertEqual(summary["rows"], 1)
        self.assertEqual(summary["window_title"], "target.txt - Notepad")

    def test_empty_window_scoped_walk_fails_without_writing(self):
        flat = [element(role="Window", name="target.txt - Notepad",
                        bounds=(0, 0, 500, 400))]
        with self.assertRaises(al.AutolabelError):
            al.capture(self.out, dump=FakeDump(flat), window_dump=FakeWindowDump([]),
                       shot=FakeShot(), screen=al.screen_bounds, window="target.txt")
        self.assertFalse(self.out.exists())

    def test_virtual_screen_origin_is_translated(self):
        shot = FakeShot(left=-1920, top=0, width=3840, height=1080)
        tree = [element(bounds=(-1920 + 100, 100, 100, 50))]
        summary = al.capture(self.out, dump=FakeDump(tree), shot=shot,
                             screen=lambda: dict(shot.geometry))
        self.assertEqual(summary["rows"], 1)
        row = json.loads((self.out / "rows.jsonl").read_text(encoding="utf-8"))
        # centre (100+50, 125) in virtual coords -> (150/3840, 125/1080)
        self.assertEqual(row["messages"][1]["content"], "0.039,0.116")

    def test_empty_dump_fails_without_writing(self):
        with self.assertRaises(al.AutolabelError):
            al.capture(self.out, dump=FakeDump([]), shot=FakeShot(),
                       screen=al.screen_bounds)
        self.assertFalse(self.out.exists())

    def test_missing_window_fails_and_names_the_observed(self):
        tree = [element(role="Window", name="Calculator")]
        with self.assertRaises(al.AutolabelError) as caught:
            al.capture(self.out, dump=FakeDump(tree), shot=FakeShot(),
                       screen=al.screen_bounds, window="Notepad")
        self.assertIn("Calculator", str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_missing_screen_geometry_fails_in_dry_run(self):
        with self.assertRaises(al.AutolabelError):
            al.capture(self.out, dump=FakeDump([element()]), shot=FakeShot(),
                       screen=lambda: None, dry_run=True)


class DumpFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "out"
        self.dump = self.tmp / "dump.json"
        self.tree = [
            {"ref": 1, "role": "Window", "name": "notes.txt - Notepad",
             "bounds": [0, 0, 800, 600], "enabled": True, "offscreen": False},
            {"ref": 2, "role": "Edit", "name": "Text Editor",
             "bounds": [10, 40, 780, 500], "enabled": True, "offscreen": False},
            {"ref": 3, "role": "Button", "name": "Save",
             "bounds": [700, 10, 60, 24], "enabled": True, "offscreen": False},
            {"ref": 4, "role": "Button", "name": "Disabled",
             "bounds": [10, 10, 60, 24], "enabled": False, "offscreen": False},
        ]
        self.dump.write_text(json.dumps(self.tree), encoding="utf-8")

    def run_cli(self, *extra):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "autolabel_desktop.py"), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, cwd=str(self.tmp))

    def test_dump_file_mode_exits_zero_and_writes_rows(self):
        proc = self.run_cli("--out-dir", str(self.out), "--dump-file", str(self.dump),
                            "--width", "800", "--height", "600",
                            "--screenshot-ref", "notes.png")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = [json.loads(line) for line in
                (self.out / "rows.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["images"], ["notes.png"])
        self.assertTrue((self.out / "manifest.json").is_file())
        self.assertIn("2 rows", proc.stdout)

    def test_dump_file_dry_run_writes_nothing(self):
        proc = self.run_cli("--out-dir", str(self.out), "--dump-file", str(self.dump),
                            "--width", "800", "--height", "600", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.out.exists())
        self.assertIn("would write", proc.stdout)

    def test_dump_file_window_filter(self):
        proc = self.run_cli("--out-dir", str(self.out), "--dump-file", str(self.dump),
                            "--width", "800", "--height", "600",
                            "--window", "notes.txt", "--max-rows", "1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = (self.out / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 1)

    def test_dump_file_needs_width_and_height(self):
        proc = self.run_cli("--out-dir", str(self.out), "--dump-file", str(self.dump))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--width", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_dump_file_missing_is_a_runtime_error(self):
        proc = self.run_cli("--out-dir", str(self.out), "--dump-file",
                            str(self.tmp / "nope.json"), "--width", "10",
                            "--height", "10")
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(self.out.exists())

    def test_out_dir_inside_repo_is_refused_by_the_cli(self):
        target = ROOT / "datasets" / "autolabel-should-not-exist"
        proc = self.run_cli("--out-dir", str(target), "--dump-file", str(self.dump),
                            "--width", "800", "--height", "600")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("refusing", proc.stderr)
        self.assertFalse(target.exists())

    def test_parse_dump_compatibility(self):
        """The dump the CLI labels is the same shape parse_dump() produces."""
        tree = parse_dump(self.dump.read_text(encoding="utf-8"))
        rows = al.triples(tree, 800, 600, "notes.png")
        self.assertEqual(len(rows), 2)
        contents = [r["messages"][0]["content"] for r in rows]
        self.assertIn("<image>Click on the Save button. Answer with the click point.",
                      contents)
        self.assertIn("<image>Click on the Text Editor text field. "
                      "Answer with the click point.", contents)


if __name__ == "__main__":
    unittest.main()
