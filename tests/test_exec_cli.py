"""CLI-Hub executor tests: argv building, fail-closed checks, history, discover."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.exec_cli import (  # noqa: E402
    CliHubExecutor, CliResult, SubprocessRunner, discover,
)


class FakeRunner:
    """Scripted runner: records calls and replays (exit_code, stdout, stderr)."""

    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def run(self, argv, timeout_s):
        self.calls.append((list(argv), timeout_s))
        if self.results:
            return self.results.pop(0)
        return 0, "ok", ""


class CliHubExecutorTests(unittest.TestCase):
    def test_install_launch_info_build_exact_argv(self):
        fake = FakeRunner([(0, "installed", ""), (0, "launched", ""), (0, "info", "")])
        executor = CliHubExecutor(runner=fake)

        result = executor.install("gimp")
        self.assertEqual(fake.calls[0][0], ["cli-hub", "install", "gimp"])
        self.assertEqual(result, CliResult(True, "cli-hub install gimp", "installed", "", 0))

        executor.launch("gimp", ["--batch", "open.png"])
        self.assertEqual(fake.calls[1][0], ["cli-hub", "launch", "gimp", "--batch", "open.png"])

        executor.info("gimp")
        self.assertEqual(fake.calls[2][0], ["cli-hub", "info", "gimp"])

    def test_unsafe_names_and_metachar_args_raise(self):
        executor = CliHubExecutor(runner=FakeRunner())
        for name in ("", "gimp; rm -rf /", "two words"):
            with self.assertRaises(ValueError):
                executor.install(name)
        for arg in ("x;y", "a|b", "a&&b", "$(whoami)", "`id`"):
            with self.assertRaises(ValueError):
                executor.launch("gimp", [arg])
        self.assertEqual(executor.history, [])

    def test_history_records_every_result_and_last(self):
        executor = CliHubExecutor(runner=FakeRunner([(0, "a", ""), (2, "", "bad")]))
        self.assertIsNone(executor.last())
        executor.install("gimp")
        executor.launch("gimp", [])
        self.assertEqual([r.exit_code for r in executor.history], [0, 2])
        self.assertFalse(executor.history[1].ok)
        self.assertIs(executor.last(), executor.history[1])

    def test_timeout_tuple_mapping_via_fake(self):
        # Real timeouts are not spawned in tests; map the runner's 124 tuple.
        executor = CliHubExecutor(runner=FakeRunner([(124, "", "timeout")]))
        result = executor.install("gimp")
        self.assertEqual((result.exit_code, result.stdout, result.stderr), (124, "", "timeout"))
        self.assertFalse(result.ok)

    def test_subprocess_runner_runs_without_shell(self):
        code, out, err = SubprocessRunner().run([sys.executable, "-c", "print('hi')"], 60)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "hi")

    def test_subprocess_runner_never_raises_on_missing_executable(self):
        code, out, err = SubprocessRunner().run(["savvy-no-such-executable-xyz"], 10)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertTrue(err)


class DiscoverTests(unittest.TestCase):
    def test_discovers_console_scripts_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gimp = root / "cli_anything_gimp-1.0.dist-info"
            gimp.mkdir()
            (gimp / "entry_points.txt").write_text(
                "[console_scripts]\n"
                "cli-anything-gimp = cli_anything_gimp:main\n"
                "other-tool = other:main\n"
                "[gui_scripts]\n"
                "cli-anything-inkscape = inkscape:gui\n",
                encoding="utf-8",
            )
            nested = root / "lib" / "site-packages" / "cli_anything_blender-2.0.dist-info"
            nested.mkdir(parents=True)
            (nested / "entry_points.txt").write_text(
                "[console_scripts]\ncli-anything-blender = blender:main\n",
                encoding="utf-8",
            )
            broken = root / "broken-1.0.dist-info"
            (broken / "entry_points.txt").mkdir(parents=True)  # unreadable as text
            self.assertEqual(discover(root), ["cli-anything-blender", "cli-anything-gimp"])

    def test_caps_at_500_sorted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "many-1.0.dist-info"
            dist.mkdir()
            lines = ["[console_scripts]"]
            lines += [f"cli-anything-tool{i:03d} = mod:main" for i in range(505)]
            (dist / "entry_points.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
            found = discover(root)
            self.assertEqual(len(found), 500)
            self.assertEqual(found[0], "cli-anything-tool000")
            self.assertEqual(found[-1], "cli-anything-tool499")

    def test_missing_root_is_empty(self):
        self.assertEqual(discover(Path("no-such-root-xyz")), [])


if __name__ == "__main__":
    unittest.main()
