"""Savvy — pluggable voice-first computer-use toolkit.

Talk to any software. Savvy sees (screen/DOM/a11y/code), decides (planner +
bounded decider), acts (script -> DOM/a11y -> verified pixel -> API), and
verifies (asserts + receipts) — on screen or via code, by voice or text.

Core imports are stdlib-only and perform no network/media I/O. Voice, UI and
model backends are plugs injected by the embedding product.
"""
from .config import ConfigError, SavvyConfig, redacted_repr
from .devices import DeviceKind, DeviceOutcome, MacroStep, PhoneAction, cli_hub_command, route_macro
from .decider import Judgment, ModelCalibration, OneTokenDecider, RulesDecider, calibrate, judged
from .gate import Action, ActuationMode, GateDecision, Risk, classify, is_credential_text, mode_allows
from .grammar import LineParser, ParsedCommand, parse_line
from .perception import Rect, changed_regions
from .providers import DeciderRef, ProviderRef, parse_decider, parse_provider
from .receipts import TIMING_PHASES, ReceiptLog, compile_workflow, timing_payload, verify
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
    "Action", "ActuationMode", "Admission", "BackendInfo", "ConfigError", "DEFAULT_TTS",
    "DeciderRef", "DeviceKind", "DeviceOutcome", "EncryptedFileVault", "GateDecision",
    "IllegalTransition", "InMemoryVault", "Judgment", "LineParser", "MacroStep",
    "PhoneAction", "ModelCalibration", "NullVoice", "OneTokenDecider", "ParsedCommand",
    "PolicyDenied", "ProviderRef", "REGISTRY", "ReceiptLog", "Rect", "Risk",
    "RulesDecider", "SavvyConfig", "SecretScope", "SecretScopeError", "SecretVault",
    "SecretVaultError", "SessionMachine", "SessionState", "TIMING_PHASES",
    "UnknownSecretError", "VaultDecryptionError", "Worker",
    "__version__", "calibrate", "changed_regions", "classify", "compile_workflow",
    "has_placeholder", "is_credential_text", "judged", "mode_allows",
    "parse_decider", "parse_line", "cli_hub_command", "parse_provider",
    "redacted_repr", "resolve_text", "route_macro", "timing_payload", "verify",
]
