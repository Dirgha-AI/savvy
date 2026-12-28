"""Named plug registry: swap voice, decider, driver, executor and model
implementations behind their protocols without forking Savvy.

An embedding product registers its own implementation under a ``kind/name``
slug (``register``) and the rest of Savvy asks for it by name (``get`` /
``create``). Built-ins are registered lazily by :func:`default_registry`:
importing this module never imports a voice, model or driver runtime, and
each heavy factory raises ``RuntimeError`` with the pip extra to install when
its optional dependency is missing.

Fail closed: ``create`` resolves exactly one factory or raises ``KeyError``
listing what is available; it never falls back to another plug. Reads copy
under the lock so callers can iterate without holding it; writes take the
lock.
"""
from __future__ import annotations

import importlib
import importlib.metadata
import re
import threading
from typing import Callable

#: Lowercase slug accepted for kinds and names.
_SLUG = re.compile(r"[a-z0-9_-]+")


def _validate_slug(value: object, what: str) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise ValueError(
            f"{what} must be a non-empty lowercase slug matching [a-z0-9_-]+, got {value!r}"
        )
    return value


class PlugRegistry:
    """Thread-safe ``kind/name -> factory`` registry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._plugs: dict[str, dict[str, Callable]] = {}

    # -- writes -----------------------------------------------------------
    def register(self, kind: str, name: str, factory: Callable,
                 replace: bool = False) -> None:
        """Register ``factory`` under ``kind/name``.

        Slugs are validated, duplicates raise ``ValueError`` unless
        ``replace`` is set, and a non-callable factory is a ``TypeError``.
        """
        kind = _validate_slug(kind, "kind")
        name = _validate_slug(name, "name")
        if not callable(factory):
            raise TypeError(
                f"factory for {kind}/{name} must be callable, got {type(factory).__name__}"
            )
        with self._lock:
            entries = self._plugs.setdefault(kind, {})
            if name in entries and not replace:
                raise ValueError(
                    f"plug {kind}/{name} is already registered; pass replace=True to override"
                )
            entries[name] = factory

    def unregister(self, kind: str, name: str) -> bool:
        """Remove one plug; True if it existed. Empty kinds are dropped."""
        with self._lock:
            entries = self._plugs.get(kind)
            if not entries or name not in entries:
                return False
            del entries[name]
            if not entries:
                del self._plugs[kind]
            return True

    # -- reads (copy under the lock, then work outside it) -----------------
    def _kind_snapshot(self, kind: str) -> dict[str, Callable]:
        with self._lock:
            return dict(self._plugs.get(kind, {}))

    def get(self, kind: str, name: str) -> Callable:
        """Return the factory for ``kind/name``; KeyError lists available names."""
        entries = self._kind_snapshot(kind)
        if name not in entries:
            available = ", ".join(sorted(entries)) or "(none)"
            raise KeyError(f"no plug {name!r} for kind {kind!r}; available: {available}")
        return entries[name]

    def create(self, kind: str, name: str, *args, **kwargs):
        """Call the one factory for ``kind/name`` with ``args``/``kwargs`` (no fallback)."""
        return self.get(kind, name)(*args, **kwargs)

    def names(self, kind: str) -> list[str]:
        """Sorted plug names registered for ``kind`` ([] when unknown)."""
        return sorted(self._kind_snapshot(kind))

    def kinds(self) -> list[str]:
        """Sorted kinds that currently have at least one plug."""
        with self._lock:
            return sorted(self._plugs)

    def describe(self) -> dict[str, list[str]]:
        """Every kind with its sorted plug names."""
        with self._lock:
            snapshot = {kind: sorted(entries) for kind, entries in self._plugs.items()}
        return {kind: snapshot[kind] for kind in sorted(snapshot)}


# -- lazy built-in factories ------------------------------------------------
# Each factory imports inside the call: importing savvy.plugs stays cheap and
# a missing optional runtime becomes a RuntimeError with the extra to install.

def _require(module: str, hint: str) -> None:
    try:
        importlib.import_module(module)
    except ImportError as exc:
        raise RuntimeError(hint) from exc


def _rules_decider(*args, **kwargs):
    from .decider import RulesDecider

    return RulesDecider(*args, **kwargs)


def _faster_whisper_stt(*args, **kwargs):
    _require(
        "faster_whisper",
        "plug stt/faster-whisper needs faster-whisper; install it with: "
        "pip install dirgha-savvy[voice-local]",
    )
    from .voice_local import FasterWhisperSTT

    return FasterWhisperSTT(*args, **kwargs)


def _phonon_tts(*args, **kwargs):
    _require(
        "transformers",
        "plug tts/phonon-31m needs the phonon runtime (transformers plus the "
        "gradium/phonon-31m-en weights); see the voice-phonon extra",
    )
    from .voice_local import PhononTTS

    return PhononTTS(*args, **kwargs)


def _deterministic_judge(*args, **kwargs):
    from .judge import InjectionJudge

    return InjectionJudge(*args, **kwargs)


def _uia_driver(*args, **kwargs):
    from .drivers.uia import UiaDriver

    return UiaDriver(*args, **kwargs)


def _cli_hub_executor(*args, **kwargs):
    from .exec_cli import CliHubExecutor

    return CliHubExecutor(*args, **kwargs)


def _a11y_atspi(*args, **kwargs):
    from .a11y import AtspiAdapter

    return AtspiAdapter(*args, **kwargs)


def _a11y_uia(*args, **kwargs):
    from .a11y import UiaAdapter

    return UiaAdapter(*args, **kwargs)


def _a11y_ax(*args, **kwargs):
    from .a11y import AxAdapter

    return AxAdapter(*args, **kwargs)


def _a11y_accesskit(*args, **kwargs):
    from .a11y import AccessKitAdapter

    return AccessKitAdapter(*args, **kwargs)


def _vault_memory(*args, **kwargs):
    from .vault import InMemoryVault

    return InMemoryVault(*args, **kwargs)


def _vault_file_encrypted(*args, **kwargs):
    from .vault import EncryptedFileVault

    return EncryptedFileVault(*args, **kwargs)


def _desktop_fake(*args, **kwargs):
    from .desktop import FakeDesktopExecutor

    return FakeDesktopExecutor(*args, **kwargs)


def _desktop_auto(*args, **kwargs):
    from .desktop import AutoDesktopExecutor

    return AutoDesktopExecutor(*args, **kwargs)


def _desktop_windows_uia(*args, **kwargs):
    from .desktop import WindowsUiaExecutor

    return WindowsUiaExecutor(*args, **kwargs)


def _desktop_macos_ax(*args, **kwargs):
    from .desktop import MacosAxExecutor

    return MacosAxExecutor(*args, **kwargs)


def _desktop_linux_atspi(*args, **kwargs):
    from .desktop import LinuxAtspiExecutor

    return LinuxAtspiExecutor(*args, **kwargs)


def _desktop_pyautogui(*args, **kwargs):
    from .desktop import PyAutoGuiExecutor

    return PyAutoGuiExecutor(*args, **kwargs)


def _browser_cdp_executor(*args, **kwargs):
    from .browser_cdp import CdpTransport
    from .browser_executor import BrowserExecutor

    if not args and "transport" not in kwargs:
        kwargs["transport"] = CdpTransport(
            host=kwargs.pop("host", "127.0.0.1"),
            port=kwargs.pop("port", 9222),
            target_url=kwargs.pop("target_url", None),
            timeout=kwargs.pop("timeout", 10.0),
        )
    return BrowserExecutor(*args, **kwargs)


def _phone_adb(*args, **kwargs):
    from .phone_executor import AndroidPhoneExecutor

    return AndroidPhoneExecutor(*args, **kwargs)


def _phone_wda(*args, **kwargs):
    from .phone_executor import WdaPhoneExecutor

    return WdaPhoneExecutor(*args, **kwargs)


def _noca_plug(service: str):
    """One NOCA controller plug; the module is imported only when created."""
    def factory(*args, **kwargs):
        from .noca_plug import NocaPlug

        return NocaPlug(service, *args, **kwargs)

    return factory


def _instabox_sandbox(*args, **kwargs):
    """InstaBox offload plug; the module is imported only when created."""
    from .instabox_plug import InstaboxPlug

    return InstaboxPlug(*args, **kwargs)


#: ``(kind, name, lazy factory)`` for the built-ins that exist today.
_BUILTINS = (
    ("a11y", "accesskit", _a11y_accesskit),
    ("a11y", "atspi", _a11y_atspi),
    ("a11y", "ax", _a11y_ax),
    ("a11y", "uia", _a11y_uia),
    ("browser-executor", "cdp", _browser_cdp_executor),
    ("decider", "rules", _rules_decider),
    ("desktop", "auto", _desktop_auto),
    ("desktop", "fake", _desktop_fake),
    ("desktop", "linux-atspi", _desktop_linux_atspi),
    ("desktop", "macos-ax", _desktop_macos_ax),
    ("desktop", "pyautogui", _desktop_pyautogui),
    ("desktop", "windows-uia", _desktop_windows_uia),
    ("driver", "uia", _uia_driver),
    ("exec", "cli-hub", _cli_hub_executor),
    ("judge", "deterministic", _deterministic_judge),
    ("noca", "browser", _noca_plug("browser")),
    ("noca", "computer", _noca_plug("computer")),
    ("noca", "terminal", _noca_plug("terminal")),
    ("phone", "android-adb", _phone_adb),
    ("phone", "ios-wda", _phone_wda),
    ("sandbox", "instabox", _instabox_sandbox),
    ("stt", "faster-whisper", _faster_whisper_stt),
    ("tts", "phonon-31m", _phonon_tts),
    ("vault", "file-encrypted", _vault_file_encrypted),
    ("vault", "memory", _vault_memory),
)


def default_registry() -> PlugRegistry:
    """A fresh registry with today's built-ins, all registered lazily."""
    registry = PlugRegistry()
    for kind, name, factory in _BUILTINS:
        registry.register(kind, name, factory)
    return registry


# -- installed entry points ---------------------------------------------------

def _entry_point_groups(all_eps) -> list[str]:
    """Group names from either the iterable (new) or dict (old) API."""
    groups: set[str] = set()
    keys = getattr(all_eps, "keys", None)
    if callable(keys):
        groups.update(group for group in keys() if isinstance(group, str))
    try:
        for ep in all_eps:
            group = getattr(ep, "group", None)
            if isinstance(group, str):
                groups.add(group)
    except TypeError:  # not iterable; the keys() branch already covered it
        pass
    return sorted(groups)


def _entry_points_in(all_eps, group: str) -> list:
    """Entry points in one group, via select() (new) or mapping access (old)."""
    select = getattr(all_eps, "select", None)
    if callable(select):
        return list(select(group=group))
    try:
        return list(all_eps.get(group, []))
    except AttributeError:
        return [ep for ep in all_eps if getattr(ep, "group", None) == group]


def register_entry_points(registry: PlugRegistry, group_prefix: str = "savvy.plug") -> int:
    """Register installed entry points from ``<group_prefix>.<kind>`` groups.

    Each entry point's ``name`` becomes the plug name and ``ep.load()`` the
    factory. Returns how many were registered.
    """
    all_eps = importlib.metadata.entry_points()
    prefix = group_prefix.rstrip(".") + "."
    count = 0
    for group in _entry_point_groups(all_eps):
        if not group.startswith(prefix):
            continue
        kind = group[len(prefix):]
        for ep in _entry_points_in(all_eps, group):
            registry.register(kind, ep.name, ep.load())
            count += 1
    return count