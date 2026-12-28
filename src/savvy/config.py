"""Fail-closed configuration for Savvy sessions.

Media is disabled by default, secrets never represented in repr, malformed or
incomplete configuration stops construction instead of degrading silently.
Importing this module performs no network or media I/O.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .model_profiles import DEFAULT_PROFILE_ID, GROUNDER_MODEL_ENV, resolve_grounder_model


class ConfigError(ValueError):
    """Raised when Savvy configuration is unsafe or incomplete."""


_MODES = ("disabled", "dry-run", "live")


@dataclass(frozen=True)
class SavvyConfig:
    mode: str = "dry-run"  # disabled | dry-run | live ; default never clicks
    stt_backend: str = "faster-whisper"
    tts_backend: str = "phonon-31m-en"  # gradium/phonon-31m-en, Apache-2.0, on-device
    decider: str = "rules"  # rules (offline) | structured:<provider:model> | remote
    max_concurrent_sessions: int = 8
    exclude_apps: tuple[str, ...] = ()
    grounder_model: str = DEFAULT_PROFILE_ID
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.mode not in _MODES:
            raise ConfigError(f"mode must be one of {_MODES}, got {self.mode!r}")
        if self.max_concurrent_sessions < 1:
            raise ConfigError("max_concurrent_sessions must be >= 1")
        if self.mode == "live" and not self.stt_backend:
            raise ConfigError("live mode requires an STT backend")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "SavvyConfig":
        e = os.environ if env is None else env
        raw_exclude = e.get("SAVVY_EXCLUDE_APPS", "")
        return cls(
            mode=e.get("SAVVY_MODE", "dry-run"),
            stt_backend=e.get("SAVVY_STT_BACKEND", "faster-whisper"),
            tts_backend=e.get("SAVVY_TTS_BACKEND", "phonon-31m-en"),
            decider=e.get("SAVVY_DECIDER", "rules"),
            max_concurrent_sessions=_positive_int(e.get("SAVVY_MAX_SESSIONS", "8")),
            exclude_apps=tuple(x.strip() for x in raw_exclude.split(",") if x.strip()),
            grounder_model=resolve_grounder_model(e.get(GROUNDER_MODEL_ENV), env=e),
            api_key=e.get("SAVVY_API_KEY") or None,
        )


def _positive_int(value: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"expected integer, got {value!r}") from exc
    if n < 1:
        raise ConfigError("value must be >= 1")
    return n


def redacted_repr(config: SavvyConfig) -> str:
    """Secret-safe representation (api_key always masked)."""
    key = "***" if config.api_key else "unset"
    return (
        f"SavvyConfig(mode={config.mode!r}, stt={config.stt_backend!r}, "
        f"tts={config.tts_backend!r}, decider={config.decider!r}, "
        f"max_sessions={config.max_concurrent_sessions}, "
        f"grounder={config.grounder_model!r}, api_key={key})"
    )
