"""Savvy — pluggable voice-first computer-use toolkit.

Talk to any software. Savvy sees (screen/DOM/a11y/code), decides (planner +
bounded decider), acts (script -> DOM/a11y -> verified pixel -> API), and
verifies (asserts + receipts) — on screen or via code, by voice or text.

Core imports are stdlib-only and perform no network/media I/O. Voice, UI and
model backends are plugs injected by the embedding product.
"""
from .anchor import AnchorError, AnchorHead, AnchorHook, AnchorProof, CallbackAnchor, FileAnchor, NullAnchor, verify_anchor
from .clock import Clock, ClockError, FakeClock, FakeSleeper, SeededRng, SystemClock, SystemRng, SystemSleeper
from .config import ConfigError, SavvyConfig, redacted_repr
from .devices import DeviceKind, DeviceOutcome, MacroStep, PhoneAction, cli_hub_command, route_macro
from .decider import Judgment, ModelCalibration, OneTokenDecider, RulesDecider, calibrate, judged
from .gate import (
    EMBODIED_KINDS, EMBODIED_PREFIX, Action, ActuationMode, DomainGuard, GateDecision,
    Risk, classify, classify_json, is_credential_text, mode_allows,
)
from .egress import (
    EgressApprovalRequired, EgressBlockedError, EgressDecision, EgressError,
    EgressGuard, EgressResolutionError, EgressVerdict, InvalidAllowlistEntry,
    SessionAllowlist, address_class, redact_host, registrable_domain,
)
from .grammar import LineParser, ParsedCommand, parse_line
from .identity_gate import (
    ElementKey, FreshEvidence, IdentityGate, IdentityVerdict,
    ObservationContextProvider, TargetContext, WindowIdentity,
)
from .judge import InjectionJudge, JudgeSignals, collect_text, empty_signals, judge, receipt_fields
from .failure_classifier import (
    FAILURE_CLASSES,
    classify_local_record,
    classify_osworld_results,
    classify_osworld_task,
    summarize as summarize_failures,
)
from .model_profiles import (
    DEFAULT_PROFILE_ID,
    GROUNDER_MODEL_ENV,
    LAPTOP_FALLBACK_PROFILE_ID,
    ModelProfile,
    default_profile,
    get_profile,
    grounder_model_source,
    laptop_fallback_profile,
    list_profiles,
    profile_ids,
    resolve_grounder_model,
)
from .native_actions import NativeAction, parse_native_action, split_thought_action
from .native_loop import (
    ModelTransportError,
    NativeLoop,
    OpenAICompatibleTransport,
    RunResult,
    ScriptedTransport,
    StaticObserver,
    StepRecord,
    build_native_messages,
    resolve_element,
    write_trace,
)
from .perception import Rect, changed_regions
from .preconditions import PreconditionChecker, PreconditionResult
from .providers import DeciderRef, ProviderRef, parse_decider, parse_provider
from .readback import (
    ReadBackProbe, ReadBackResult, ReadBackSnapshot, ReadBackSpec, SystemClock,
    SystemSleeper, WriteReadBack,
)
from .jcs import canonical_jcs
from .receipt_v1 import Ed25519Signer, Ed25519Verifier, ReceiptLogV1, key_id_for, verify_v1
from .receipts import TIMING_PHASES, ReceiptLog, compile_workflow, timing_payload, verify
from .replay import ReplayEngine, ReplayResult
from .session import Admission, IllegalTransition, PolicyDenied, SessionMachine, SessionState, Worker
from .vault import (
    EncryptedFileVault,
    InMemoryVault,
    SecretScope,
    SecretScopeError,
    SecretVault,
    SecretVaultError,
    UnknownSecretError,
    VaultDecryptionError,
    has_placeholder,
    resolve_text,
)
from .voice import DEFAULT_TTS, REGISTRY, BackendInfo, NullVoice
from .vision_observer import VisionObserver

__version__ = "0.2.1"
__all__ = [
    "Action",
    "ActuationMode",
    "Admission",
    "AnchorError",
    "AnchorHead",
    "AnchorHook",
    "AnchorProof",
    "BackendInfo",
    "CallbackAnchor",
    "Clock",
    "ClockError",
    "ConfigError",
    "DEFAULT_TTS",
    "DeciderRef",
    "DeviceKind",
    "DeviceOutcome",
    "DomainGuard",
    "EMBODIED_KINDS",
    "EMBODIED_PREFIX",
    "Ed25519Signer",
    "Ed25519Verifier",
    "ElementKey",
    "EncryptedFileVault",
    "FAILURE_CLASSES",
    "FakeClock",
    "FakeSleeper",
    "FileAnchor",
    "FreshEvidence",
    "GateDecision",
    "GROUNDER_MODEL_ENV",
    "IdentityGate",
    "IdentityVerdict",
    "IllegalTransition",
    "InMemoryVault",
    "InjectionJudge",
    "JudgeSignals",
    "Judgment",
    "LineParser",
    "MacroStep",
    "ModelCalibration",
    "DEFAULT_PROFILE_ID",
    "LAPTOP_FALLBACK_PROFILE_ID",
    "ModelProfile",
    "ModelTransportError",
    "NativeAction",
    "NativeLoop",
    "NullAnchor",
    "NullVoice",
    "ObservationContextProvider",
    "OneTokenDecider",
    "OpenAICompatibleTransport",
    "ParsedCommand",
    "PhoneAction",
    "PolicyDenied",
    "PreconditionChecker",
    "PreconditionResult",
    "ProviderRef",
    "REGISTRY",
    "ReadBackProbe",
    "ReadBackResult",
    "ReadBackSnapshot",
    "ReadBackSpec",
    "ReceiptLog",
    "ReceiptLogV1",
    "Rect",
    "ReplayEngine",
    "ReplayResult",
    "Risk",
    "RulesDecider",
    "RunResult",
    "SavvyConfig",
    "ScriptedTransport",
    "SecretScope",
    "SecretScopeError",
    "SecretVault",
    "SecretVaultError",
    "SeededRng",
    "SessionMachine",
    "SessionState",
    "StaticObserver",
    "StepRecord",
    "SystemClock",
    "SystemRng",
    "SystemSleeper",
    "VisionObserver",
    "TIMING_PHASES",
    "TargetContext",
    "UnknownSecretError",
    "VaultDecryptionError",
    "WindowIdentity",
    "Worker",
    "WriteReadBack",
    "__version__",
    "build_native_messages",
    "calibrate",
    "canonical_jcs",
    "changed_regions",
    "classify",
    "classify_json",
    "classify_local_record",
    "classify_osworld_results",
    "classify_osworld_task",
    "cli_hub_command",
    "collect_text",
    "compile_workflow",
    "default_profile",
    "empty_signals",
    "get_profile",
    "grounder_model_source",
    "has_placeholder",
    "is_credential_text",
    "judge",
    "judged",
    "laptop_fallback_profile",
    "key_id_for",
    "list_profiles",
    "mode_allows",
    "parse_decider",
    "parse_line",
    "parse_native_action",
    "parse_provider",
    "profile_ids",
    "receipt_fields",
    "redacted_repr",
    "resolve_element",
    "resolve_grounder_model",
    "resolve_text",
    "route_macro",
    "split_thought_action",
    "summarize_failures",
    "timing_payload",
    "verify",
    "verify_anchor",
    "verify_v1",
    "write_trace",
]
