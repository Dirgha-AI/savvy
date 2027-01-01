"""Rust MCP ``tools/list`` payload contract (no binary needed).

Reads the ``TOOLS_JSON`` literal out of ``rust/src/mcp_tools.rs`` and parses it
with ``json`` so a stray brace fails in the Ubuntu PR gate instead of breaking
the Python<->Rust MCP contract only when ``SAVVY_BIN`` is set.
"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

EXPECTED_TOOLS = (
    "savvy_observe", "savvy_plan", "savvy_act", "savvy_decide",
    "savvy_stop", "savvy_replay", "savvy_approval", "savvy_screenshot",
    "savvy_read_screen", "savvy_click", "savvy_type", "savvy_policy_check",
)


def tools_json():
    source = (ROOT / "rust" / "src" / "mcp_tools.rs").read_text(encoding="utf-8")
    match = re.search(r'const TOOLS_JSON: &str = r#"(.*?)"#;', source, re.DOTALL)
    if match is None:
        raise AssertionError("TOOLS_JSON literal not found in rust/src/mcp_tools.rs")
    return match.group(1)


class ToolsJsonTests(unittest.TestCase):
    def test_tools_json_parses_as_a_json_array(self):
        tools = json.loads(tools_json())
        self.assertIsInstance(tools, list)
        self.assertEqual([tool["name"] for tool in tools], list(EXPECTED_TOOLS))

    def test_every_tool_has_a_description_and_an_object_schema(self):
        for tool in json.loads(tools_json()):
            with self.subTest(tool=tool.get("name")):
                self.assertTrue(tool.get("description"))
                schema = tool.get("inputSchema")
                self.assertIsInstance(schema, dict)
                self.assertEqual(schema.get("type"), "object")
                self.assertIsInstance(schema.get("properties", {}), dict)

    def test_approval_tool_schema_declares_the_verbs_and_answers(self):
        tools = {tool["name"]: tool for tool in json.loads(tools_json())}
        schema = tools["savvy_approval"]["inputSchema"]
        self.assertEqual(schema["required"], ["verb"])
        self.assertEqual(schema["properties"]["verb"]["enum"],
                         ["request", "decide", "status", "events"])
        self.assertEqual(schema["properties"]["decision"]["enum"], ["approve", "deny"])


if __name__ == "__main__":
    unittest.main()
