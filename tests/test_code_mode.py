"""Code-mode runtime tests: bounded scripted tool calls, no shell escape,
injected gate and deterministic refusals."""
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.code_mode import run_script  # noqa: E402


def make_tools():
    calls = []

    def call_tool(name, args):
        calls.append((name, args))
        if name == "add":
            return args["a"] + args["b"]
        if name == "echo":
            return args.get("text", "")
        if name == "boom":
            raise RuntimeError("backend failed")
        return None

    return calls, call_tool


class CodeModeTests(unittest.TestCase):
    def test_sequential_calls_assignments_and_loop(self):
        calls, call_tool = make_tools()
        script = (
            "x = add(a=2, b=3)\n"
            "echo(text=x)\n"
            "total = 0\n"
            "for i in range(3):\n"
            "    total = add(a=total, b=i)\n"
            "echo(text=total)\n"
        )
        result = run_script(script, call_tool, ["add", "echo"])
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.outputs, [5, 3])
        self.assertEqual(result.calls, ["add", "echo", "add", "add", "add", "echo"])
        self.assertEqual(calls[0], ("add", {"a": 2, "b": 3}))

    def test_gate_hook_blocks_before_call(self):
        calls, call_tool = make_tools()
        seen = []

        def check(name, args):
            seen.append((name, dict(args)))
            return (name != "add", "destructive tool blocked")

        result = run_script("add(a=1, b=2)", call_tool, ["add"], check=check)
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason_code, "gate_blocked")
        self.assertEqual(result.calls, [])
        self.assertEqual(calls, [])
        self.assertEqual(seen[0][0], "add")

    def test_imports_attribute_access_and_builtins_blocked(self):
        _, call_tool = make_tools()
        bad_scripts = [
            "import os",
            "from os import system",
            "os.system('echo hi')",
            "open('/etc/passwd')",
            "eval('1+1')",
            "x = ().__class__",
            "x = [1, 2][0]",
            "while True:\n    echo(text='x')",
            "def f():\n    return 1",
            "echo(**{'text': 'x'})",
            "echo('positional')",
            "lambda: 1",
            "for x in [1, 2]:\n    echo(text=x)",
        ]
        for script in bad_scripts:
            result = run_script(script, call_tool, ["echo", "add"])
            self.assertNotEqual(result.status, "ok", script)
            self.assertEqual(result.status, "blocked", (script, result))
            self.assertEqual(result.calls, [], script)

    def test_tool_not_allowlisted_is_blocked(self):
        calls, call_tool = make_tools()
        result = run_script("add(a=1, b=2)", call_tool, ["echo"])
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason_code, "tool_not_allowed")
        self.assertEqual(calls, [])

    def test_budgets_bound_steps_calls_and_loops(self):
        _, call_tool = make_tools()
        loop = run_script("for i in range(200):\n    echo(text=i)\n",
                          call_tool, ["echo"], max_loop=10)
        self.assertEqual(loop.reason_code, "loop_budget")
        calls = run_script("for i in range(5):\n    echo(text=i)\n",
                           call_tool, ["echo"], max_calls=2)
        self.assertEqual(calls.reason_code, "call_budget")
        steps = run_script("echo(text=1)\necho(text=2)\necho(text=3)\n",
                           call_tool, ["echo"], max_steps=4)
        self.assertEqual(steps.reason_code, "step_budget")
        size = run_script("echo(text='x')\n" * 50, call_tool, ["echo"],
                          max_script_bytes=100)
        self.assertEqual(size.reason_code, "script_size")

    def test_arithmetic_and_runtime_errors(self):
        _, call_tool = make_tools()
        result = run_script("echo(text=1 + 2 * 3)", call_tool, ["echo"])
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.outputs, [7])
        undefined = run_script("echo(text=missing)", call_tool, ["echo"])
        self.assertEqual(undefined.status, "error")
        self.assertIn("undefined name", undefined.reason)
        zero = run_script("x = 1 // 0", call_tool, ["echo"])
        self.assertEqual(zero.status, "error")
        failure = run_script("boom()", call_tool, ["boom"])
        self.assertEqual(failure.status, "error")
        self.assertIn("RuntimeError", failure.reason)
        syntax = run_script("def (:", call_tool, ["echo"])
        self.assertEqual(syntax.status, "error")
        self.assertEqual(syntax.reason_code, "syntax_error")

    def test_script_type_and_bad_budgets(self):
        _, call_tool = make_tools()
        with self.assertRaises(TypeError):
            run_script(123, call_tool, ["echo"])
        with self.assertRaises(TypeError):
            run_script("echo()", "not-callable", ["echo"])
        with self.assertRaises(ValueError):
            run_script("echo()", call_tool, ["echo"], max_calls=0)


if __name__ == "__main__":
    unittest.main()
