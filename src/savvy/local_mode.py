"""Explicit local/offline profile: decide what runs with no network at all.

Savvy already defaults to ``dry-run`` and ships an offline rules decider, but
nothing in the code base states *which configuration is actually offline*.
That matters because "local mode" is a promise a deployment makes to its
operator: no planner, decider, speech or speech-output call leaves the host.

This module answers that question once, in one place, and fails closed:

* a profile is derived from an injected :class:`SavvyConfig` plus an injected
  environment mapping (nothing reads ``os.environ`` implicitly);
* every hop (planner, decider, STT, TTS) is classified ``local`` or ``cloud``;
* with local-only enforced, any cloud hop raises :class:`CloudRequirementRefused`
  naming each offending hop -- there is no partial, silent downgrade;
* the returned summary is redacted: it never carries an API key, and the key's
  presence is reported as a boolean only.

Local planner vendors are the self-hosted ones Savvy already parses
(``ollama``, ``lmstudio``, ``vllm``). ``openai-compatible`` is deliberately
*not* local-by-name: the base URL is operator-supplied and can point anywhere,
so it is reported as cloud until a loopback URL is proven elsewhere.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .config import SavvyConfig
from .providers import PLANNER_VENDORS, parse_decider, parse_provider

# Self-hosted planner vendors: the model is served on the operator's machine.
LOCAL_PLANNER_VENDORS = frozenset({"ollama", "lmstudio", "vllm"})
# Decider kinds that need no network by construction (``providers.parse_decider``).
LOCAL_DECIDER_KINDS = frozenset({"local"})
LOCAL_STT_BACKENDS = frozenset({"faster-whisper"})
LOCAL_TTS_BACKENDS = frozenset({"phonon-31m-en"})

TRUTHY = frozenset({"1", "true", "yes", "on"})


class LocalModeError(ValueError):
    """Base for local-profile problems; ``code`` is the stable typed name."""

    code = "local_mode_error"


class CloudRequirementRefused(LocalModeError):
    """A local-only profile was requested but a hop needs the network."""

    code = "cloud_required"

    def __init__(self, hops: tuple[str, ...]) -> None:
        self.hops = tuple(hops)
        super().__init__(
            "local-only profile refused; network required by: " + ", ".join(self.hops))


class InvalidProfile(LocalModeError):
    code = "invalid_profile"


@dataclass(frozen=True)
class Hop:
    """One hop in the pipeline and whether it stays on the host."""

    name: str  # planner | decider | stt | tts
    spec: str
    local: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"hop": self.name, "spec": self.spec,
                "local": self.local, "reason": self.reason}


@dataclass(frozen=True)
class LocalProfile:
    """Resolved offline posture for one configuration."""

    local_only: bool
    mode: str
    hops: tuple[Hop, ...] = ()
    api_key_present: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def offline_ready(self) -> bool:
        """True only when every hop is local; no hop is assumed local."""
        return bool(self.hops) and all(hop.local for hop in self.hops)

    @property
    def network_required(self) -> tuple[str, ...]:
        return tuple(hop.name for hop in self.hops if not hop.local)

    def to_dict(self) -> dict[str, Any]:
        """Redacted, JSON-safe view: no key material, only its presence."""
        return {
            "local_only": self.local_only,
            "mode": self.mode,
            "offline_ready": self.offline_ready,
            "network_required": list(self.network_required),
            "api_key_present": self.api_key_present,
            "hops": [hop.to_dict() for hop in self.hops],
            "notes": list(self.notes),
        }


def _planner_hop(planner_spec: str | None) -> Hop:
    if planner_spec is None:
        return Hop("planner", "", False,
                   "no planner configured; set one explicitly")
    if not isinstance(planner_spec, str) or not planner_spec.strip():
        raise InvalidProfile("planner spec must be a non-empty vendor:model string")
    try:
        ref = parse_provider(planner_spec)
    except ValueError as exc:
        raise InvalidProfile(f"unparseable planner spec: {exc}") from exc
    if ref.vendor in LOCAL_PLANNER_VENDORS:
        return Hop("planner", str(ref), True, f"self-hosted vendor {ref.vendor}")
    if ref.vendor not in PLANNER_VENDORS:  # parse_provider already rejects this
        raise InvalidProfile(f"unknown planner vendor {ref.vendor!r}")
    return Hop("planner", str(ref), False, f"vendor {ref.vendor} is a remote API")


def _decider_hop(decider_spec: str) -> Hop:
    if not isinstance(decider_spec, str):
        raise InvalidProfile("decider spec must be a string")
    try:
        ref = parse_decider(decider_spec)
    except ValueError as exc:
        raise InvalidProfile(f"unparseable decider spec: {exc}") from exc
    if ref.kind in LOCAL_DECIDER_KINDS:
        return Hop("decider", decider_spec, True, "offline rules decider")
    provider = ref.provider
    if ref.kind == "structured" and provider is not None \
            and provider.vendor in LOCAL_PLANNER_VENDORS:
        return Hop("decider", decider_spec, True,
                   f"structured judgments served by {provider.vendor}")
    if ref.kind == "nemotron":
        return Hop("decider", decider_spec, True, "self-hosted nemotron decider")
    return Hop("decider", decider_spec, False,
               f"decider kind {ref.kind} calls a remote service")


def _backend_hop(name: str, backend: str, local_set: frozenset[str]) -> Hop:
    spec = backend if isinstance(backend, str) else ""
    if not spec:
        # An unset backend is not silently local: live mode already refuses it.
        return Hop(name, "", False, f"no {name} backend configured")
    if spec in local_set:
        return Hop(name, spec, True, "on-device backend")
    return Hop(name, spec, False, f"{name} backend {spec!r} is not bundled on-device")


def resolve_profile(config: SavvyConfig, *,
                    planner_spec: str | None = None,
                    env: Mapping[str, str] | None = None,
                    local_only: bool | None = None) -> LocalProfile:
    """Classify every hop, then refuse if local-only is enforced and violated.

    ``local_only`` wins when passed; otherwise ``SAVVY_LOCAL_ONLY`` from the
    injected ``env`` decides; otherwise the profile is descriptive only.
    """
    if not isinstance(config, SavvyConfig):
        raise InvalidProfile("config must be a SavvyConfig")
    environment = {} if env is None else env
    if not isinstance(environment, Mapping):
        raise InvalidProfile("env must be a mapping")
    if local_only is None:
        raw = environment.get("SAVVY_LOCAL_ONLY", "")
        local_only = str(raw).strip().lower() in TRUTHY
    if not isinstance(local_only, bool):
        raise InvalidProfile("local_only must be a bool")

    hops = (
        _planner_hop(planner_spec),
        _decider_hop(config.decider),
        _backend_hop("stt", config.stt_backend, LOCAL_STT_BACKENDS),
        _backend_hop("tts", config.tts_backend, LOCAL_TTS_BACKENDS),
    )
    notes: list[str] = []
    if config.mode == "live":
        notes.append("live mode acts on the host; the gate still classifies each action")
    if config.mode == "disabled":
        notes.append("disabled mode performs no capture and no action")
    profile = LocalProfile(
        local_only=local_only,
        mode=config.mode,
        hops=hops,
        api_key_present=bool(config.api_key),
        notes=tuple(notes),
    )
    if local_only and profile.network_required:
        raise CloudRequirementRefused(profile.network_required)
    return profile


def require_offline(profile: LocalProfile, *, receipts: object | None = None) -> dict[str, Any]:
    """Assert an already-resolved profile is fully offline; return its redacted dict."""
    if not isinstance(profile, LocalProfile):
        raise InvalidProfile("profile must be a LocalProfile")
    report = profile.to_dict()
    if not profile.offline_ready:
        raise CloudRequirementRefused(profile.network_required or ("unknown",))
    append = getattr(receipts, "append", None)
    if callable(append):
        report["receipt_hash"] = append("local_profile", {
            "mode": profile.mode,
            "offline_ready": True,
            "hops": len(profile.hops),
        })["hash"]
    return report
