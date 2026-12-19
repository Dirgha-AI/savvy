"""Demo mockups + live runner: fixtures, offline hygiene, pure helpers."""
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOCKUPS = ROOT / "examples" / "mockups"
for entry in (ROOT / "src", ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import demo_mock_run as runner  # noqa: E402
from savvy.browser_dom import FakeTransport, DomDriver  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

PAGES = ["northwind-mail.html", "harbor-chat.html", "signet-files.html", "index.html"]
SCRIPTS = ["hud.js", "mock-mail.js", "mock-harbor.js", "mock-signet.js",
           "fixtures/mail.js", "fixtures/harbor.js", "fixtures/signet.js"]
REAL_BRANDS = ["gmail", "slack", "openai", "google", "apple", "microsoft", "outlook",
               "whatsapp", "discord", "notion", "figma"]

_NODE_CACHE: dict | None = None
_NODE_CODE = r"""
const fs = require('fs'), vm = require('vm');
const mockDir = JSON.parse(process.argv[1]);
const scripts = ['hud.js', 'mock-mail.js', 'mock-harbor.js', 'mock-signet.js',
  'fixtures/mail.js', 'fixtures/harbor.js', 'fixtures/signet.js'];
const syntaxErrors = {};
for (const rel of scripts) {
  try { new Function(fs.readFileSync(mockDir + '/' + rel, 'utf8')); }
  catch (err) { syntaxErrors[rel] = String(err.message || err); }
}
global.window = {};
const out = { syntaxErrors };
for (const [file, name] of [['fixtures/mail.js', 'MOCK_MAIL'], ['fixtures/harbor.js', 'MOCK_HARBOR'],
                            ['fixtures/signet.js', 'MOCK_SIGNET']]) {
  vm.runInThisContext(fs.readFileSync(mockDir + '/' + file, 'utf8'), { filename: file });
  out[name] = window[name];
}
console.log(JSON.stringify(out));
"""


def _node_dump() -> dict:
    """One node invocation: JS syntax check + fixture data for all tests."""
    global _NODE_CACHE
    if _NODE_CACHE is None:
        proc = subprocess.run([shutil.which("node"), "-e", _NODE_CODE, json.dumps(str(MOCKUPS))],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        _NODE_CACHE = json.loads(proc.stdout)
    return _NODE_CACHE


def _read(rel: str) -> str:
    return (MOCKUPS / rel).read_text(encoding="utf-8")


class MockupFilesTest(unittest.TestCase):
    def test_pages_and_scripts_exist(self):
        for name in PAGES + SCRIPTS + ["mock.css", "README.md"]:
            self.assertTrue((MOCKUPS / name).is_file(), name)

    def test_no_external_urls(self):
        # Offline fixtures: no http(s) fetches, CDN links or protocol-relative URLs.
        files = [MOCKUPS / n for n in PAGES + SCRIPTS + ["mock.css"]]
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"https?://", text), f"external URL in {path.name}")
            self.assertIsNone(re.search(r"""(?:src|href)\s*=\s*["']//""", text),
                              f"protocol-relative URL in {path.name}")

    def test_no_real_brand_names(self):
        for name in PAGES + SCRIPTS + ["mock.css"]:
            # The CSS font stack keyword "-apple-system" is not the brand.
            low = _read(name).lower().replace("-apple-system", "")
            for brand in REAL_BRANDS:
                self.assertNotIn(brand, low, f"{brand} appears in {name}")

    def test_scripts_parse_with_node(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        errors = _node_dump()["syntaxErrors"]
        self.assertEqual(errors, {})

    def test_hud_is_shadow_dom_and_labelled(self):
        text = _read("hud.js")
        self.assertIn("attachShadow", text)
        self.assertIn("Synthetic demo fixture", text)
        for method in ["reset", "listen", "plan", "step", "point", "gate", "resolve",
                       "hideGate", "verify", "receipt", "done"]:
            self.assertRegex(text, rf"\b{method}\s*\(")

    def test_pages_load_hud(self):
        for name in ["northwind-mail.html", "harbor-chat.html", "signet-files.html"]:
            self.assertIn('<script src="hud.js"></script>', _read(name))


@unittest.skipUnless(shutil.which("node"), "node not installed to evaluate fixtures")
class FixtureDataTest(unittest.TestCase):
    @staticmethod
    def _load(_name: str, global_name: str) -> dict:
        return _node_dump()[global_name]

    def test_mail_fixture_is_synthetic_and_consistent(self):
        mail = self._load("mail.js", "MOCK_MAIL")
        self.assertTrue(mail["synthetic"])
        self.assertEqual(len(mail["messages"]), 4)
        self.assertEqual(len({m["id"] for m in mail["messages"]}), 4)
        for message in mail["messages"]:
            self.assertTrue(message["email"].endswith(".example"), message["email"])
        invoice = next(m for m in mail["messages"] if m["id"] == "halcyon")["invoice"]
        cents = [
            int(round(float(amount.replace("$", "").replace(",", "")) * 100))
            for amount in [line["amount"] for line in invoice["lines"]] + [invoice["total"]]
        ]
        self.assertEqual(sum(cents[:-1]), cents[-1], "invoice lines must sum to the total")
        self.assertEqual(invoice["total"], "$4,820.00")

    def test_harbor_fixture_has_blocked_cleanup(self):
        harbor = self._load("harbor.js", "MOCK_HARBOR")
        self.assertTrue(harbor["synthetic"])
        ids = [c["id"] for c in harbor["channels"]]
        self.assertIn("staging", ids)
        self.assertEqual(set(ids), set(harbor["messages"]))
        codes = [m.get("code") for m in harbor["messages"]["staging"] if m.get("code")]
        self.assertIn("rm -rf /srv/staging/cache", codes)

    def test_signet_fixture_has_q4_ledger_and_recipient(self):
        signet = self._load("signet.js", "MOCK_SIGNET")
        self.assertTrue(signet["synthetic"])
        files = {f["id"]: f for f in signet["files"]}
        self.assertIn("q4-ledger", files)
        self.assertEqual(files["q4-ledger"]["name"], "Q4-ledger-2026.pdf")
        self.assertIn("finance@example.com", signet["suggestions"])


class PureHelperTest(unittest.TestCase):
    ELEMENTS = [
        {"ref": 1, "role": "heading", "name": "#general"},
        {"ref": 2, "role": "button", "name": "Open channel #staging"},
        {"ref": 3, "role": "textbox", "name": "Recipient email", "value": ""},
    ]

    def test_find_ref_matches_role_and_case_insensitive_name(self):
        self.assertEqual(runner.find_ref(self.ELEMENTS, roles=("button",), name_contains="staging"), 2)
        self.assertEqual(runner.find_ref(self.ELEMENTS, roles=("textbox",), name_contains="RECIPIENT"), 3)
        with self.assertRaises(LookupError):
            runner.find_ref(self.ELEMENTS, roles=("button",), name_contains="nope")
        with self.assertRaises(LookupError):
            runner.find_ref(self.ELEMENTS, roles=("heading",), name_contains="staging")

    def test_has_element_reads_snapshot(self):
        dom = DomDriver(FakeTransport([{"elements": self.ELEMENTS}]))
        self.assertTrue(runner.has_element(dom, ("button",), "staging"))
        self.assertFalse(runner.has_element(dom, ("status",), "Reminder set"))

    def test_h_escapes_html(self):
        self.assertEqual(runner.h('<b>"x" & y</b>'), "&lt;b&gt;&quot;x&quot; &amp; y&lt;/b&gt;")

    def test_sha256_hex_is_stable(self):
        self.assertEqual(runner.sha256_hex("savvy"), hashlib.sha256(b"savvy").hexdigest())
        self.assertEqual(len(runner.sha256_hex("savvy")), 64)

    def test_chrome_args_headless_vs_headed(self):
        headless = runner.chrome_args("chrome.exe", "http://x/page", 9333, Path("prof"), 1600, 1000, False)
        self.assertIn("--headless=new", headless)
        self.assertIn("--remote-debugging-port=9333", headless)
        self.assertIn("http://x/page", headless)
        headed = runner.chrome_args("chrome.exe", "http://x/page", 9333, Path("prof"), 1600, 1000, True)
        self.assertNotIn("--headless=new", headed)
        self.assertIn("--app=http://x/page", headed)

    def test_free_port_returns_usable_port(self):
        port = runner.free_port()
        self.assertGreater(port, 0)
        self.assertLess(port, 65536)

    def test_encode_screencast_fails_closed_without_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = runner.encode_screencast([], Path(tmp) / "out.mp4")
            self.assertFalse(result["ok"])
            self.assertFalse((Path(tmp) / "out.mp4").exists())

    def test_replay_executor_rejects_unknown_command(self):
        executor = runner.BrowserReplayExecutor(DomDriver(None))
        with self.assertRaises(ValueError):
            executor.run("type hello")
        with self.assertRaises(ValueError):
            executor.run("click")

    def test_run_log_keeps_last_five_rows_and_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            log = ReceiptLog(path)
            run = runner.Run("mail", None, None, None, log, path, Path(tmp), beat=0, take_stills=False)
            for i in range(7):
                run.log("verify", {"i": i}, row_html=f"row {i}")
            self.assertEqual([r["html"] for r in run.rows], [f"row {i}" for i in range(2, 7)])
            ok, message = verify(path)
            self.assertTrue(ok, message)
            self.assertEqual(message, "chain ok (7 records)")

    def test_classify_gate_words_used_by_scenarios(self):
        from savvy.gate import Action, GateDecision, classify
        _risk, decision, _reason = classify(Action(kind="click", text="pay Halcyon invoice $4,820"))
        self.assertIs(decision, GateDecision.CONFIRM)
        _risk, decision, _reason = classify(Action(kind="script", text="rm -rf /srv/staging/cache"))
        self.assertIs(decision, GateDecision.BLOCK)
        _risk, decision, _reason = classify(Action(kind="type", text="finance@example.com"))
        self.assertIs(decision, GateDecision.ALLOW)
        _risk, decision, _reason = classify(Action(kind="click", text="create share link"))
        self.assertIs(decision, GateDecision.ALLOW)


if __name__ == "__main__":
    unittest.main()
