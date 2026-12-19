"""Embed Savvy in a product: one facade object, every plug injectable.

Run standalone (no install needed): ``python examples\\embed_savvy.py``
All plugs but the facade are fakes -- scripted planner transport, lambda
capture, recording executor -- yet the loop and its hash-chained receipts run
for real, and dry-run touches neither the screen nor the network.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.api import Savvy
from savvy.click_verify import GeometryVerifier
from savvy.config import SavvyConfig
from savvy.decider import RulesDecider
from savvy.locate import Element
from savvy.observe import Observer
from savvy.planner import LinePlanner
from savvy.receipts import ReceiptLog, verify


class ScriptedTransport:
    """Planner Transport protocol: yields scripted lines instead of a model."""

    def __init__(self, lines):
        self.lines = list(lines)

    def stream(self, messages, model):
        for line in self.lines:
            yield line + "\n"


class FakeExecutor:
    """DeviceExecutor stand-in: records commands; dry-run never calls it."""

    def __init__(self):
        self.commands = []

    def run(self, command):
        self.commands.append(command)
        return "ok"


def command_line(c):
    """ParsedCommand -> the planner's own line syntax, for display."""
    if c.element_id is not None:
        return f"{c.verb} #{c.element_id}"
    return " ".join(str(p) for p in (c.verb, *c.args, *c.coords))


def main():
    receipt_path = Path(tempfile.mkdtemp(prefix="savvy-receipts-")) / "session.jsonl"
    savvy = Savvy(
        SavvyConfig(mode="dry-run"),
        ReceiptLog(receipt_path),
        decider=RulesDecider(),
        observer=Observer(capture=lambda w, h: bytes(w * h), width=32, height=24),
        planner=LinePlanner(
            ScriptedTransport(["click 10 20", "press #1", 'done "summary"']),
            model="fake:scripted",
            system_prompt="You are Savvy's planner.",
            element_ids={1},  # press #1 is only valid for an id that was shown
        ),
        actuator_executor=FakeExecutor(),
        verifier=GeometryVerifier(),
    )
    grounded = Element(ref=1, source="uia", role="button", name="Clean up",
                       bounds=(10, 10, 80, 30), enabled=True, score=1.0)

    def show(label, value):
        print(f"{label:<8} {value}")

    print("== Savvy embed example (dry-run) ==")
    show("config", savvy.redacted())
    show("start", savvy.start())
    show("observe", savvy.observe().summary())
    # RulesDecider answers offline through speech_for_me; a richer decider
    # (see README) answers the same call through decide() or judge().
    judgment = savvy.decide("is this risky? clean up downloads", ["yes", "no"])
    show("decide", f"{judgment.name} -> {judgment.value} ({judgment.reason})")
    commands = savvy.plan("clean downloads")
    show("plan", [command_line(c) for c in commands])
    outcome = savvy.act(commands[0].to_action(), element=grounded, point=(20, 15))
    verdict = outcome.verdict
    show("act", f"{outcome.status} command={outcome.command!r} "
                f"verified={verdict.ok if verdict else None} "
                f"confidence={verdict.confidence if verdict else None}")
    show("status", savvy.status())
    show("stop", savvy.stop())
    show("receipts", receipt_path)
    show("verify", verify(receipt_path))


if __name__ == "__main__":
    main()
