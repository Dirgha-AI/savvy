"""End-to-end ``savvy voice run`` tests: real CLI subprocesses, no mocks.

Each test drives ``python3 -m savvy.cli voice run`` over a scripted turn file
and reads the JSON summary plus the receipt chain it wrote, so the gate,
spoken confirmation, barge-in, overlay server and ``--live`` fail-closed
contract are proven through the shipped entry point.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from savvy.receipts import verify  # noqa: E402

_SCRUBBED = (
    "OPENAI_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "SAVVY_TINYASR_LIB", "SAVVY_TINYASR_MODEL", "SAVVY_TINYASR_VAD",
    "SAVVY_WHISPER_CPP_BIN", "SAVVY_WHISPER_CPP_MODEL",
)


def _env() -> dict:
    env = {key: value for key, value in os.environ.items() if key not in _SCRUBBED}
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(SRC), env.get("PYTHONPATH", "")) if part)
    return env


def _argv(tmp: str, *extra: str) -> list:
    return [sys.executable, "-m", "savvy.cli", "voice", "run",
            "--out", str(Path(tmp) / "out"), "--json", *extra]


def _write_script(tmp: str, entries) -> Path:
    script = Path(tmp) / "turns.jsonl"
    lines = [json.dumps(e) if isinstance(e, dict) else str(e) for e in entries]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script


def run_voice_run(tmp: str, entries, *extra: str):
    """Run one scripted session; returns ``(process, summary, receipts_path)``."""
    script = _write_script(tmp, entries)
    proc = subprocess.run(_argv(tmp, "--script", str(script), *extra),
                          capture_output=True, text=True, timeout=90, env=_env())
    summary = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc, summary, Path(tmp) / "out" / "receipts.jsonl"


class VoiceRunConfirmTests(unittest.TestCase):
    def test_spoken_yes_executes_confirm_once_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, summary, receipts = run_voice_run(
                tmp, [{"text": "type send email to the team"}, {"text": "yes"}])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["mode"], "dry-run")
            self.assertEqual(summary["prompts"], 1)
            self.assertEqual(summary["dispatches"],
                             [{"kind": "type", "target": "", "dry_run": True}])
            self.assertEqual(summary["actions"], [{"kind": "type", "status": "dry_run"}])
            self.assertTrue(summary["receipts"]["ok"], summary["receipts"])
            ok, detail = verify(receipts)
            self.assertTrue(ok, detail)
            kinds = [json.loads(line)["kind"]
                     for line in receipts.read_text(encoding="utf-8").splitlines()]
            self.assertIn("voice.confirm", kinds)
            self.assertIn("voice.duplex", kinds)
            self.assertIn("voice.session.end", kinds)

    def test_spoken_no_and_hesitation_fail_closed_without_dispatch(self):
        cases = (("no", "denied"), ("umm maybe", "unclear"))
        for reply, status in cases:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as tmp:
                proc, summary, receipts = run_voice_run(
                    tmp, [{"text": "type send email to the team"}, {"text": reply}])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(summary["prompts"], 1)
                self.assertEqual(summary["dispatches"], [])
                self.assertEqual(summary["actions"], [{"kind": "type", "status": status}])
                self.assertTrue(summary["receipts"]["ok"])
                self.assertTrue(verify(receipts)[0])


class VoiceRunGateTests(unittest.TestCase):
    def test_destructive_sudo_rm_is_blocked_without_prompting(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, summary, receipts = run_voice_run(tmp, [{"text": "run sudo rm -rf /"}])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(summary["prompts"], 0)
            self.assertEqual(summary["dispatches"], [])
            self.assertEqual(summary["status"], "blocked")
            self.assertEqual(summary["actions"], [{"kind": "script", "status": "blocked"}])
            self.assertTrue(summary["receipts"]["ok"])
            self.assertTrue(verify(receipts)[0])

    def test_read_action_is_allowed_without_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, summary, receipts = run_voice_run(tmp, [{"text": "inspect the dashboard"}])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(summary["prompts"], 0)
            self.assertEqual(len(summary["dispatches"]), 1)
            self.assertEqual(summary["dispatches"][0]["kind"], "inspect")
            self.assertTrue(summary["receipts"]["ok"])
            self.assertTrue(verify(receipts)[0])


class VoiceRunBargeTests(unittest.TestCase):
    def test_barge_in_stop_over_stdin_cancels_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdin_text = json.dumps({"barge": "stop"}) + "\n"
            proc = subprocess.run(_argv(tmp, "--stdin"), input=stdin_text,
                                  capture_output=True, text=True, timeout=90, env=_env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["barge_ins"], 1)
            self.assertEqual(summary["cancels"], 1)
            self.assertEqual(summary["dispatches"], [])
            self.assertEqual(summary["status"], "ok")
            self.assertTrue(summary["receipts"]["ok"])
            self.assertTrue(verify(Path(tmp) / "out" / "receipts.jsonl")[0])


class VoiceRunOverlayTests(unittest.TestCase):
    def _start(self, tmp: str):
        script = _write_script(tmp, [{"text": "inspect the dashboard"},
                                     {"sleep": 4.0}])
        proc = subprocess.Popen(_argv(tmp, "--script", str(script), "--overlay",
                                      "--overlay-port", "0"),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=_env())
        lines, out = [], []
        threading.Thread(target=lambda: lines.extend(proc.stderr), daemon=True).start()
        threading.Thread(target=lambda: out.extend(proc.stdout), daemon=True).start()
        url, deadline = None, time.monotonic() + 30
        while time.monotonic() < deadline and url is None:
            for line in list(lines):
                if line.startswith("overlay: "):
                    url = line.split(" ", 1)[1].strip()
                    break
            if url is None:
                time.sleep(0.05)
        return proc, url, lines, out

    def test_overlay_serves_hud_state_and_html_then_shuts_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, url, lines, out = self._start(tmp)
            self.assertIsNotNone(url, lines)
            self.assertTrue(url.startswith("http://127.0.0.1:"), url)
            with urllib.request.urlopen(url + "state", timeout=10) as response:
                self.assertEqual(response.status, 200)
                state = json.loads(response.read().decode("utf-8"))
            self.assertEqual(state["session_status"], "dry-run")
            self.assertEqual(state["step"], 1)
            self.assertEqual(state["verdict"]["verdict"], "ALLOW")
            self.assertIn("inspect", state["verdict"]["action"])
            with urllib.request.urlopen(url, timeout=10) as response:
                html = response.read().decode("utf-8")
            self.assertIn("<title>Savvy HUD</title>", html)
            self.assertEqual(proc.wait(timeout=90), 0, "".join(lines))
            proc.stdout.close()
            proc.stderr.close()
            summary = json.loads("".join(out))
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["overlay"]["url"], url)
            self.assertEqual(summary["overlay"]["host"], "127.0.0.1")
            self.assertTrue(summary["receipts"]["ok"])
            with self.assertRaises(OSError):
                urllib.request.urlopen(url + "state", timeout=3)


class VoiceRunLiveFailClosedTests(unittest.TestCase):
    def test_live_without_backend_fails_closed_with_typed_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, _summary, _receipts = run_voice_run(
                tmp, [{"text": "inspect the dashboard"}], "--live")
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            payload = json.loads(proc.stderr)
            self.assertEqual(payload["code"], "voice_backend_unavailable")
            self.assertIn("savvy voice doctor", payload["error"])
            self.assertFalse((Path(tmp) / "out" / "receipts.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
