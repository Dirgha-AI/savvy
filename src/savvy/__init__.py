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
    Action, ActuationMode, DomainGuard, GateDecision, Risk, classify, classify_json,
    is_credential_text, mode_allows,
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
from .perception import Rect, changed_regions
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

__version__ = "0.2.0"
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
    "Ed25519Signer",
    "Ed25519Verifier",
    "ElementKey",
    "EncryptedFileVault",
    "FakeClock",
    "FakeSleeper",
    "FileAnchor",
    "FreshEvidence",
    "GateDecision",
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
    "NullAnchor",
    "NullVoice",
    "ObservationContextProvider",
    "OneTokenDecider",
    "ParsedCommand",
    "PhoneAction",
    "PolicyDenied",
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
    "SavvyConfig",
    "SecretScope",
    "SecretScopeError",
    "SecretVault",
    "SecretVaultError",
    "SeededRng",
    "SessionMachine",
    "SessionState",
    "SystemClock",
    "SystemRng",
    "SystemSleeper",
    "TIMING_PHASES",
    "TargetContext",
    "UnknownSecretError",
    "VaultDecryptionError",
    "WindowIdentity",
    "Worker",
    "WriteReadBack",
    "__version__",
    "calibrate",
    "canonical_jcs",
    "changed_regions",
    "classify",
    "classify_json",
    "cli_hub_command",
    "collect_text",
    "compile_workflow",
    "empty_signals",
    "has_placeholder",
    "is_credential_text",
    "judge",
    "judged",
    "key_id_for",
    "mode_allows",
    "parse_decider",
    "parse_line",
    "parse_provider",
    "receipt_fields",
    "redacted_repr",
    "resolve_text",
    "route_macro",
    "timing_payload",
    "verify",
    "verify_anchor",
    "verify_v1",
]
