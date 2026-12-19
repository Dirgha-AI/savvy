"""Write a third-party plug: a custom STT backend and a custom decider.

Run standalone (no install, stdlib only): ``python examples\\custom_plug.py``

Both plugs satisfy Savvy's structural Protocols -- no base class, no fork.
Each is registered under ``kind/name`` and created by name, which is exactly
how a product swaps a backend without touching core.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.decider import Judgment, ModelCalibration, judged
from savvy.voice import STTBackend  # the contract WordCountSTT satisfies

# PlugRegistry lives in src/savvy/plugs.py. If that module is absent (older
# checkout), the mini registry below mirrors the same surface: register a
# factory under kind/name, create instances lazily by name, fail closed when
# the name is unknown.
try:
    from savvy.plugs import PlugRegistry

    REGISTRY_SOURCE = "savvy.plugs"
except ImportError:  # plugs.py not available
    REGISTRY_SOURCE = "fallback"

    class PlugRegistry:
        """kind/name -> factory; lazy and fail-closed (mirrors savvy.plugs)."""

        def __init__(self):
            self._plugs = {}

        def register(self, kind, name, factory, replace=False):
            entries = self._plugs.setdefault(kind, {})
            if name in entries and not replace:
                raise ValueError(f"plug {kind}/{name} is already registered; pass replace=True to override")
            entries[name] = factory

        def get(self, kind, name):
            entries = self._plugs.get(kind, {})
            if name not in entries:
                available = ", ".join(sorted(entries)) or "(none)"
                raise KeyError(f"no plug {name!r} for kind {kind!r}; available: {available}")
            return entries[name]

        def create(self, kind, name, *args, **kwargs):
            return self.get(kind, name)(*args, **kwargs)

        def names(self, kind):
            return sorted(self._plugs.get(kind, {}))


class WordCountSTT:
    """STTBackend: fake audio bytes in, a transcript out -- no model, no device.

    Satisfies ``savvy.voice.STTBackend`` (``transcribe``) and the loop's
    ``savvy.voice_loop.STT`` (``transcribe_partial``), so it drops into either.
    """

    def __init__(self, encoding="utf-8"):
        self.encoding = encoding

    def transcribe(self, audio):
        text = audio.decode(self.encoding, errors="replace")
        return f"{len(text.split())} words"

    def transcribe_partial(self, audio):
        return self.transcribe(audio)


class AlwaysUncertainDecider:
    """OneTokenDecider whose probability sits in the calibration abstain band.

    ``judged`` applies temperature scaling and the accept/reject band; between
    ``reject`` (0.4) and ``accept`` (0.6) it abstains -- False with a reason
    that says to fall back to rules or a human, never a guess.
    """

    def __init__(self, probability=0.5, calibration=None):
        self.probability = probability
        self.calibration = calibration or ModelCalibration()

    def decide(self, question, options):
        return (options[0] if options else "", self.probability)

    def _abstain(self, name):
        return judged(self.probability, self.calibration, name)

    def speech_for_me(self, partial_transcript, addressed=False):
        return self._abstain("speech_for_me")

    def is_risky(self, action):
        return self._abstain("is_risky")

    def step_done(self, before_hash, after_hash, expected_change=True):
        return self._abstain("step_done")

    def plan_stale(self, planned_target, current_frame_hash, frames_since_plan):
        return self._abstain("plan_stale")


def main():
    registry = PlugRegistry()
    registry.register("stt", "word-count", WordCountSTT)
    registry.register("decider", "always-uncertain", AlwaysUncertainDecider)

    stt = registry.create("stt", "word-count")
    decider = registry.create("decider", "always-uncertain")

    print("== custom plugs ==")
    print("registry ", REGISTRY_SOURCE, {kind: registry.names(kind) for kind in ("stt", "decider")})

    audio = b"hello there from fake audio bytes"
    print("stt      ", type(stt).__name__, "->", stt.transcribe(audio))
    print("stt part ", stt.transcribe_partial(audio))

    print("decide   ", decider.decide("is this risky?", ("yes", "no")))
    for judgment in (
        decider.speech_for_me("hey savvy, open settings"),
        decider.is_risky(None),
        decider.step_done("before", "after"),
        decider.plan_stale("settings", "frame-hash", 99),
    ):
        print(f"judgment  {judgment.name:<14} {judgment.value!s:<5} {judgment.reason}")

    try:
        registry.create("stt", "missing")
    except LookupError as exc:
        print("fail     ", exc)


if __name__ == "__main__":
    main()
