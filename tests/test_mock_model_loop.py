"""Scripted-model deterministic loop e2e: a mock VLM drives the real loop.

No provider, no external network, no real desktop. A loopback scripted VLM
(``tests/fixtures/mock_vlm_server.py``) answers the OpenAI-compatible requests
that ``OpenAICompatibleTransport`` sends; the observed screen and the actuation
run against the deterministic state model of the four GUI fixture apps
(``benchmarks/gui_tasks/apps/state.py``: mail, files, chat, settings). The
full path is exercised on every step: perceive -> plan -> gate -> verify -> act
-> receipt -> re-run.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from mock_vlm_server import ScriptedVLM  # noqa: E402
from savvy.actuator import ActOutcome  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    NativeLoop, OpenAICompatibleTransport, RunStatus, sdk_status,
)
from savvy.observe import Observation  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


def _load_fixture_state():
    path = ROOT / "benchmarks" / "gui_tasks" / "apps" / "state.py"
    spec = importlib.util.spec_from_file_location("savvy_gui_fixture_state", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


gui_state = _load_fixture_state()

PNG = b"\x89PNG\r\n\x1a\n"
MODEL = "ui-tars-1.5-7b"

#: One scripted journey per fixture app: the affordance the model must click
#: and the state check that proves the task landed.
SCENARIOS = {
    "mail": {
        "instruction": "Open the message with subject 'Invoice INV-2041'.",
        "affordance": "Open message: Invoice INV-2041",
        "check": lambda s: s["open_id"] == "m1" and s["messages"][0]["read"] is True
        and s["messages"][0]["folder"] == "inbox",
    },
    "files": {
        "instruction": "Star the file 'q4-report.pdf'.",
        "affordance": "Star file: q4-report.pdf",
        "check": lambda s: next(f for f in s["files"] if f["id"] == "f1")["starred"] is True,
    },
    "chat": {
        "instruction": "Set your status to Away.",
        "affordance": "Set status away",
        "check": lambda s: s["status"] == "away",
    },
    "settings": {
        "instruction": "Change the theme to Dark and save.",
        "affordance": "Theme Dark",
        "follow_up": "Save settings",
        "check": lambda s: s["settings"]["theme"] == "dark" and s["saved"] is True,
    },
}


def affordances(app: str, state: dict) -> list[tuple[str, dict]]:
    """The clickable affordances of one fixture app screen, from its state."""
    if app == "mail":
        return [(f"Open message: {m['subject']}", {"type": "open_message", "id": m["id"]})
                for m in state["messages"] if m["folder"] == state["folder"]]
    if app == "files":
        return [(f"Star file: {f['name']}", {"type": "toggle_star", "id": f["id"]})
                for f in state["files"] if f["folder"] == state["folder"]]
    if app == "chat":
        return [(f"Set status {status}", {"type": "set_status", "status": status})
                for status in ("online", "away", "dnd")]
    if app == "settings":
        return [("Theme Dark", {"type": "set_draft", "key": "theme", "value": "dark"}),
                ("Save settings", {"type": "save"})]
    raise ValueError(f"unknown fixture app {app!r}")


class FixtureDesktop:
    """Observer over the deterministic fixture app state (no real screen)."""

    WIDTH, HEIGHT = 1280, 800

    def __init__(self, app: str) -> None:
        self.app = app
        self.state = gui_state.default_state(app)

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(self.state, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def frame(self) -> bytes:
        # PNG-magic frame whose bytes carry the state digest, so the scripted
        # model's observation key is exactly the screen's state digest.
        return PNG + self.digest().encode("ascii")

    def observation_key(self) -> str:
        return hashlib.sha256(self.frame()).hexdigest()

    def elements(self) -> list[Element]:
        return [Element(ref=index + 1, source="uia", role="button", name=name,
                        bounds=(0, index * 40, 400, 40), enabled=True, score=1.0)
                for index, (name, _action) in enumerate(
                    affordances(self.app, self.state))]

    def observe(self) -> Observation:
        return Observation(frame=self.frame(), width=self.WIDTH, height=self.HEIGHT,
                           changed=[], elements=self.elements(),
                           frame_sha256=hashlib.sha256(self.frame()).hexdigest())

    def click_reply(self, affordance: str) -> str:
        names = [name for name, _action in affordances(self.app, self.state)]
        index = names.index(affordance)
        # Element bounds are (0, 40*index, 400, 40) on a 1280x800 screen.
        x = round(200 * 1000 / self.WIDTH)
        y = round((index * 40 + 20) * 1000 / self.HEIGHT)
        return (f"Thought: click {affordance}.\n"
                f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


class FixtureAppActuator:
    """Actuator boundary pinned to the fixture app's real state model."""

    def __init__(self, desktop: FixtureDesktop) -> None:
        self.desktop = desktop
        self.calls: list[dict] = []

    def act(self, action, element, point, width=1280, height=800, approved=False, **kwargs):
        self.calls.append({"kind": action.kind,
                           "element": element.name if element is not None else None})
        if action.kind != "click" or element is None:
            return ActOutcome(status="blocked", action=action,
                              reason="no affordance at the point")
        target = next((app_action for name, app_action
                       in affordances(self.desktop.app, self.desktop.state)
                       if name == element.name), None)
        if target is None:
            return ActOutcome(status="blocked", action=action, reason="unknown affordance")
        self.desktop.state = gui_state.apply_action(self.desktop.app, self.desktop.state,
                                                    target)
        return ActOutcome(status="executed", action=action, command=element.name,
                          receipt_hash="e" * 64, reason="executed on fixture app")


def run_loop(desktop: FixtureDesktop, transport, receipts: ReceiptLog, **kwargs):
    actuator = FixtureAppActuator(desktop)
    loop = NativeLoop(receipts=receipts, transport=transport, model=MODEL,
                      observer=desktop, mode="live", actuator=actuator, **kwargs)
    return loop, actuator


def scripted_replies(app: str, scenario: dict) -> list[str]:
    """The recorded reply list: click the affordance(s), then finish()."""
    desktop = FixtureDesktop(app)
    replies = [desktop.click_reply(scenario["affordance"])]
    if scenario.get("follow_up"):
        after = FixtureDesktop(app)
        after.state = gui_state.apply_action(
            app, after.state, dict(affordances(app, desktop.state)[0][1]))
        replies.append(after.click_reply(scenario["follow_up"]))
    replies.append("Thought: done.\nAction: finished(content='done')")
    return replies


class ScriptedLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_scripted_model_drives_the_real_loop_for_every_fixture_app(self):
        for app, scenario in SCENARIOS.items():
            with self.subTest(app=app):
                desktop = FixtureDesktop(app)
                replies = scripted_replies(app, scenario)
                with ScriptedVLM(replies) as server:
                    receipts = ReceiptLog(self.tmp / f"{app}-receipts.jsonl")
                    transport = OpenAICompatibleTransport(base_url=server.base_url,
                                                          model=MODEL, timeout=10)
                    loop, actuator = run_loop(desktop, transport, receipts)
                    result = loop.run(scenario["instruction"])

                    self.assertEqual(result.status, "done", result.steps)
                    self.assertTrue(scenario["check"](desktop.state), desktop.state)
                    self.assertTrue(result.receipts_verified)
                    self.assertTrue(verify(receipts.path)[0])
                    self.assertEqual(len(actuator.calls), len(replies) - 1)
                    self.assertEqual(len(server.requests), len(replies))
                    self.assertTrue(server.base_url.startswith("http://127.0.0.1:"))

    def test_observation_keyed_script_replays_the_same_state_digest(self):
        digests = []
        for attempt in range(2):
            desktop = FixtureDesktop("mail")
            first_key = desktop.observation_key()
            finished = FixtureDesktop("mail")
            finished.state = gui_state.apply_action(
                "mail", desktop.state, {"type": "open_message", "id": "m1"})
            second_key = finished.observation_key()
            script = {
                first_key: desktop.click_reply(SCENARIOS["mail"]["affordance"]),
                second_key: "Thought: done.\nAction: finished(content='done')",
            }
            with ScriptedVLM(script) as server:
                receipts = ReceiptLog(self.tmp / f"replay-{attempt}.jsonl")
                transport = OpenAICompatibleTransport(base_url=server.base_url,
                                                      model=MODEL, timeout=10)
                loop, _actuator = run_loop(desktop, transport, receipts)
                result = loop.run(SCENARIOS["mail"]["instruction"])
                self.assertEqual(result.status, "done", result.steps)
                self.assertEqual([r["observation_sha256"] for r in server.requests],
                                 [first_key, second_key])
                digests.append(desktop.digest())
        self.assertEqual(digests[0], digests[1])
        self.assertEqual(digests[0], finished.digest())

    def test_unsafe_scripted_response_is_blocked_by_the_gate(self):
        desktop = FixtureDesktop("mail")
        before = desktop.digest()
        with ScriptedVLM(["Action: run(command='sudo rm -rf /')"]) as server:
            receipts = ReceiptLog(self.tmp / "blocked-receipts.jsonl")
            transport = OpenAICompatibleTransport(base_url=server.base_url,
                                                  model=MODEL, timeout=10)
            loop, actuator = run_loop(desktop, transport, receipts, max_reflections=0)
            result = loop.run("wipe the disk")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.steps[0].status, "blocked")
        self.assertEqual(actuator.calls, [])
        self.assertEqual(desktop.digest(), before)
        self.assertEqual(len(server.requests), 1)

    def test_unreachable_model_server_fails_closed_never_skips(self):
        desktop = FixtureDesktop("mail")
        server = ScriptedVLM(["Action: finished()"])
        base_url = server.base_url
        server._server.server_close()  # bound address known, never served
        before = desktop.digest()
        receipts = ReceiptLog(self.tmp / "down-receipts.jsonl")
        transport = OpenAICompatibleTransport(base_url=base_url, model=MODEL, timeout=2)
        loop, actuator = run_loop(desktop, transport, receipts)
        result = loop.run("open the message")
        self.assertEqual(result.status, "model_error")
        self.assertEqual(sdk_status(result.status), RunStatus.ERROR)
        self.assertEqual(actuator.calls, [])
        self.assertEqual(desktop.digest(), before)


if __name__ == "__main__":
    unittest.main()
