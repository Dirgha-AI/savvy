"""Embeddable library entry point: one ``Savvy`` object, every plug injectable.

This is the facade an embedding product imports (``from savvy.api import
Savvy``) instead of wiring the pieces by hand. It owns nothing it cannot be
given: the config, the receipt log, the decider, the observer, the planner,
the actuator executor, the verifier, memory, skills and the approval
authority are all constructor arguments, and each defaults to the safe
offline choice (rules decider, geometry verifier) or to ``None`` (the plug is
simply absent).

Fail closed, same discipline as the rest of core: a session transition error
in :meth:`Savvy.start` or :meth:`Savvy.stop` is captured into the returned
dict (``{"state", "error"}``) instead of raised, receipts carry redacted text
and counts only -- never raw questions, intents or secrets -- and
:meth:`Savvy.redacted` is the secret-safe string to log.

Imports stay light: no voice, model or driver module is imported here, so
``import savvy.api`` works on a machine with no torch, no microphone and no
screen.
"""
from __future__ import annotations

from .actuator import ActOutcome, Actuator, DeviceExecutor
from .approval import ApprovalAuthority
from .click_verify import CompositeVerifier, GeometryVerifier
from .config import SavvyConfig, redacted_repr
from .decider import Judgment, RulesDecider
from .gate import Action, ActuationMode
from .identity_gate import ContextProvider, IdentityGate, TargetContext
from .judge import InjectionJudge, empty_signals, receipt_fields
from .memory import SessionMemory
from .observe import Observation, Observer
from .planner import LinePlanner
from .privacy import known_secret_values, redact_for_model, redact_for_receipt
from .readback import Clock, ReadBackSpec, WriteReadBack
from .receipts import ReceiptLog
from .session import IllegalTransition, SessionMachine, SessionState
from .skills import SkillRegistry
from .vault import SecretScope, SecretVault


def _as_judgment(raw: object, options: list[str] | None) -> Judgment:
    """Normalize a decider reply: a Judgment, or an OneTokenDecider ``(choice, prob)``."""
    if isinstance(raw, Judgment):
        return raw
    try:
        choice, probability = raw  # type: ignore[misc]
    except (TypeError, ValueError) as exc:
        raise TypeError(
            "decider.decide must return Judgment or (choice, probability)"
        ) from exc
    return Judgment(
        name="judgment",
        value=(choice in options) if options else bool(choice),
        reason=f"chose {choice!r}",
        confidence=float(probability),
    )


def _ask_decider(decider, question: str, options: list[str] | None) -> Judgment:
    """Use the richest bounded-question method the decider plug exposes.

    ``decide`` (OneTokenDecider), then ``judge`` (RemoteDecider), then the
    rules fallback ``speech_for_me`` -- so the default RulesDecider answers
    wake-word questions offline and a richer plug answers the same call.
    """
    decide = getattr(decider, "decide", None)
    if callable(decide):
        return _as_judgment(decide(question, tuple(options or ())), options)
    judge = getattr(decider, "judge", None)
    if callable(judge):
        return judge(question, list(options or ()))
    speech_for_me = getattr(decider, "speech_for_me", None)
    if callable(speech_for_me):
        return speech_for_me(question)
    raise TypeError(
        f"decider {type(decider).__name__} has no decide/judge/speech_for_me method"
    )


class Savvy:
    """One embeddable session: start, observe, decide, plan, act, stop.

    Only ``config`` and ``receipts`` are required. Every other argument is a
    plug; passing ``None`` means "not wired", and the methods that need an
    absent plug fail closed (None, RuntimeError) instead of guessing.
    """

    def __init__(
        self,
        config: SavvyConfig,
        receipts: ReceiptLog,
        decider=None,
        observer: Observer | None = None,
        planner: LinePlanner | None = None,
        actuator_executor: DeviceExecutor | None = None,
        verifier: CompositeVerifier | None = None,
        memory: SessionMemory | None = None,
        skills: SkillRegistry | None = None,
        approval: ApprovalAuthority | None = None,
        vault: SecretVault | None = None,
        identity_gate: IdentityGate | None = None,
        context_provider: ContextProvider | None = None,
        readback: WriteReadBack | None = None,
        clock: Clock | None = None,
        sleeper=None,
        judge=None,
    ) -> None:
        if not isinstance(config, SavvyConfig):
            raise TypeError("config must be a SavvyConfig")
        if not isinstance(receipts, ReceiptLog):
            raise TypeError("receipts must be a ReceiptLog")
        if judge is not None and not callable(getattr(judge, "judge", None)):
            raise TypeError("judge must expose a judge(...) method")
        self.config = config
        self.receipts = receipts
        self.decider = decider if decider is not None else RulesDecider()
        self.observer = observer
        self.planner = planner
        self.actuator_executor = actuator_executor
        self.verifier = verifier
        self.memory = memory
        self.skills = skills
        self.approval = approval
        self.vault = vault
        if vault is not None and hasattr(receipts, "bind_secrets"):
            receipts.bind_secrets(vault)
        self.identity_gate = identity_gate
        self.context_provider = context_provider
        self.readback = readback
        self.clock = clock
        self.sleeper = sleeper
        self.judge_engine = judge if judge is not None else InjectionJudge()
        self.last_judge: dict = empty_signals()
        self.session = SessionMachine()
        self._actuator: Actuator | None = None

    # -- introspection ------------------------------------------------------

    def component_names(self) -> list[str]:
        """Sorted names of the plugs that are actually wired in."""
        plugs = {
            "decider": self.decider,
            "judge": self.judge_engine,
            "observer": self.observer,
            "planner": self.planner,
            "actuator_executor": self.actuator_executor,
            "verifier": self.verifier,
            "memory": self.memory,
            "skills": self.skills,
            "approval": self.approval,
            "vault": self.vault,
            "identity_gate": self.identity_gate,
            "context_provider": self.context_provider,
            "readback": self.readback,
        }
        return sorted(name for name, plug in plugs.items() if plug is not None)

    def redacted(self) -> str:
        """Secret-safe one-liner: config is masked, never raw."""
        approval = ""
        if self.approval is not None and hasattr(self.approval, "redacted"):
            approval = f", approval={self.approval.redacted()}"
        return (
            f"Savvy({redacted_repr(self.config)}, state={self.session.state.value!r}, "
            f"components={self.component_names()}{approval})"
        )

    def status(self) -> dict:
        return {
            "state": self.session.state.value,
            "mode": self.config.mode,
            "receipt_seq": int(getattr(self.receipts, "_seq", 0)),
            "components": self.component_names(),
            "judge": dict(self.last_judge),
        }

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> dict:
        """Run the consent sequence (start -> notice -> consent) and receipt it.

        Never raises: a broken transition (for example calling start twice)
        comes back as ``{"state": ..., "error": ...}``.
        """
        try:
            self.session.transition("session.start")
            self.session.transition("notice.ack")
            self.session.transition("consent.granted")
            self.receipts.append("session.start", {
                "mode": self.config.mode,
                "components": self.component_names(),
            })
            return {"state": self.session.state.value, "mode": self.config.mode}
        except Exception as exc:  # fail closed: the caller gets a dict, not a crash
            return {"state": self.session.state.value,
                    "error": f"{type(exc).__name__}: {exc}"}

    def stop(self) -> dict:
        """Stop the session (forcing STOPPED when the transition is undefined)."""
        try:
            forced = False
            try:
                self.session.transition("session.stop")
            except IllegalTransition:
                self.session.state = SessionState.STOPPED
                forced = True
            self.receipts.append("session.stop", {
                "state": self.session.state.value,
                "forced": forced,
            })
            return {"state": "stopped"}
        except Exception as exc:
            return {"state": self.session.state.value,
                    "error": f"{type(exc).__name__}: {exc}"}

    # -- loop ---------------------------------------------------------------

    def judge(self, text: str = "", *, page_text: str = "", ocr_text: str = "",
              tool_outputs=(), observation=None) -> dict:
        """Scan untrusted text and receipt the flags (redacted excerpt only)."""
        signals = receipt_fields(self.judge_engine.judge(
            text=text, page_text=page_text, ocr_text=ocr_text,
            tool_outputs=tool_outputs, observation=observation,
        ))
        self.last_judge = signals
        self.receipts.append("judge", dict(signals))
        return signals

    def observe(self, **kwargs) -> Observation | None:
        """One observation pass through the observer plug (None when unwired)."""
        if self.observer is None:
            return None
        observation = self.observer.observe(**kwargs)
        raw_signals = getattr(observation, "judge", None)
        if isinstance(raw_signals, dict):
            signals = receipt_fields(raw_signals)
        else:
            signals = receipt_fields(self.judge_engine.judge(
                observation=observation,
                page_text=kwargs.get("page_text", ""),
                ocr_text=kwargs.get("ocr_text", ""),
                tool_outputs=kwargs.get("tool_outputs", ()),
            ))
            try:
                observation.judge = signals
            except Exception:
                pass
        self.last_judge = signals
        self.receipts.append("observe", {
            "changed": len(observation.changed),
            "elements": len(observation.elements),
            **signals,
        })
        return observation

    def _secret_values(self) -> tuple[str, ...]:
        return known_secret_values(self.vault)

    def decide(self, question: str, options: list[str] | None = None) -> Judgment:
        """Ask the decider one bounded question; model input and receipt are redacted."""
        values = self._secret_values()
        safe_question = redact_for_model(question, secrets=values)
        judgment = _ask_decider(self.decider, safe_question, options)
        self.receipts.append("judgment", {
            "question": redact_for_receipt(safe_question, secrets=values),
            "value": bool(judgment.value),
        })
        return judgment

    def plan(self, intent: str) -> list:
        """Plan an intent through the planner plug; raises when none is wired."""
        if self.planner is None:
            raise RuntimeError("no planner configured")
        values = self._secret_values()
        safe_intent = redact_for_model(intent, secrets=values)
        commands = list(self.planner.plan(safe_intent))
        self.receipts.append("plan", {
            "intent": redact_for_receipt(safe_intent, secrets=values),
            "commands": len(commands),
        })
        return commands

    def act(self, action: Action, element=None, point=None,
            approved: bool = False,
            scope: SecretScope | dict[str, str] | None = None,
            planned_context: TargetContext | None = None,
            readback_spec: ReadBackSpec | None = None,
            judge: dict | None = None) -> ActOutcome:
        """Run one step through the actuator (which writes its own receipts)."""
        if self._actuator is None:
            kwargs = {}
            if self.sleeper is not None:
                kwargs["sleeper"] = self.sleeper
            self._actuator = Actuator(
                self.receipts,
                mode=self._actuation_mode(),
                executor=self.actuator_executor,
                verifier=self.verifier,
                vault=self.vault,
                identity_gate=self.identity_gate,
                context_provider=self.context_provider,
                readback=self.readback,
                clock=self.clock,
                **kwargs,
            )
        signals = judge if judge is not None else self.last_judge
        return self._actuator.act(
            action, element, point, approved=approved,
            scope=scope, planned_context=planned_context,
            readback_spec=readback_spec, judge=signals)

    # -- internals ----------------------------------------------------------

    def _actuation_mode(self) -> ActuationMode:
        """Config mode -> actuation mode: only live may dispatch; disabled never does."""
        return ActuationMode.DRIVE if self.config.mode == "live" else ActuationMode.DRY_RUN
