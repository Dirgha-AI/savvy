"""Task-pack benchmark harness: JSONL/JSON packs, fixture executors, scoring.

A pack is a list of tasks, one JSON object per line (``.jsonl``) or a JSON
array / ``{"version": 1, "tasks": [...]}`` object (``.json``). Each task names
an environment (``browser``, ``phone`` or ``desktop``), an instruction, the
initial state overrides (``setup``), a recorded selector-free action plan and
the expected outcome (``success.expect``). The harness replays the plan twice
against a fresh injected executor, requires both replays to agree and the
final state to match the expected outcome, and scores pass/fail per task.

The default executors are deterministic in-memory fixtures: a small scene
graph per environment with fields, links, buttons and toggles. No screen, no
network, no device and no model is touched. Every task can append one
hash-chained receipt (task id, status, step count, state digest, reason code)
so a run is auditable without storing any raw text.

The regression gate compares a run against a baseline file: the harness exits
non-zero when the score drops below the baseline or a baseline-passing task
regresses. Stdlib only.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Protocol

from .receipts import ReceiptLog, verify as verify_receipts

PACK_VERSION = 1
REPORT_VERSION = 1
BASELINE_VERSION = 1
ENVIRONMENTS = ("browser", "desktop", "phone")
ACTION_KINDS = ("click", "key", "open", "read", "swipe", "type")
TASK_KEYS = frozenset(
    {"id", "environment", "instruction", "setup", "actions", "success", "tags", "description"}
)
ACTION_KEYS = frozenset({"kind", "target", "text"})
#: Element-addressing keys a recorded plan may never carry: replay resolves
#: targets by their visible label, so packs stay selector-free.
SELECTOR_KEYS = frozenset(
    {"selector", "xpath", "css", "point", "points", "coords", "coordinates", "bbox",
     "element_id", "ref"}
)
SETUP_KEYS = frozenset({"scene", "fields", "flags"})
MAX_ACTIONS = 50
#: Float slack when comparing a report score against a baseline score
#: (baseline scores are stored rounded to six decimals).
SCORE_EPSILON = 1e-6
_ID = re.compile(r"[a-z0-9][a-z0-9._-]*")


class BenchError(ValueError):
    """A pack or baseline is malformed."""


class PackError(BenchError):
    """A task pack is malformed."""


class BaselineError(BenchError):
    """A baseline file is malformed."""


class ActionError(RuntimeError):
    """A recorded action cannot be applied in the fixture environment."""


# -- fixture world -----------------------------------------------------------

@dataclass(frozen=True)
class Element:
    """One labelled control in a fixture scene.

    ``kind`` is ``field``, ``link``, ``button`` or ``toggle``. A ``link`` and
    an optional ``button`` navigate to ``go``; a ``button`` may require fields
    to be non-empty and may set flags; a ``toggle`` flips one flag.
    """

    kind: str
    go: str | None = None
    require: tuple[str, ...] = ()
    set_flags: Mapping[str, object] = field(default_factory=dict)
    toggle: str | None = None
    text: str = ""


@dataclass(frozen=True)
class Scene:
    """One screen: a URL/key, its labelled elements and optional static text."""

    url: str = ""
    elements: Mapping[str, Element] = field(default_factory=dict)


@dataclass(frozen=True)
class World:
    """A fixture environment: named scenes plus the starting scene."""

    name: str
    start: str
    scenes: Mapping[str, Scene]


def _field() -> Element:
    return Element("field")


def _link(go: str) -> Element:
    return Element("link", go=go)


def _button(require: tuple[str, ...] = (), set_flags: Mapping[str, object] | None = None,
            go: str | None = None, toggle: str | None = None) -> Element:
    return Element("button", go=go, require=tuple(require),
                   set_flags=dict(set_flags or {}), toggle=toggle)


def _toggle(flag: str) -> Element:
    return Element("toggle", toggle=flag)


_BROWSER = World("browser", "home", {
    "home": Scene("https://example.test/", {
        "Contact": _link("contact"),
        "Sign in": _link("login"),
        "Careers": _link("careers"),
        "Docs": _link("docs"),
        "Search": _field(),
        "Go": _button(require=("Search",), go="results"),
    }),
    "login": Scene("https://example.test/login", {
        "User": _field(),
        "Password": _field(),
        "Sign in": _button(require=("User", "Password"),
                           set_flags={"signed_in": True}, go="account"),
    }),
    "account": Scene("https://example.test/account", {
        "Settings": _link("settings"),
        "Profile": _link("profile"),
        "Sign out": _button(set_flags={"signed_in": False}, go="home"),
    }),
    "settings": Scene("https://example.test/settings", {
        "Notifications": _toggle("notifications"),
        "Dark mode": _toggle("dark_mode"),
        "Save settings": _button(set_flags={"settings_saved": True}),
    }),
    "profile": Scene("https://example.test/profile", {
        "Display name": _field(),
        "Bio": _field(),
        "Save profile": _button(require=("Display name",),
                                set_flags={"profile_saved": True}),
    }),
    "contact": Scene("https://example.test/contact", {
        "Name": _field(),
        "Email": _field(),
        "Message": _field(),
        "Send": _button(require=("Name", "Email", "Message"),
                        set_flags={"sent": True}, go="thanks"),
    }),
    "thanks": Scene("https://example.test/thanks", {
        "Home": _link("home"),
        "Send another": _link("contact"),
    }),
    "careers": Scene("https://example.test/careers", {
        "Engineer": _link("engineer"),
        "Designer": _link("designer"),
    }),
    "engineer": Scene("https://example.test/careers/engineer", {"Apply": _button(go="apply")}),
    "designer": Scene("https://example.test/careers/designer", {"Apply": _button(go="apply")}),
    "apply": Scene("https://example.test/apply", {
        "Full name": _field(),
        "Email": _field(),
        "Resume": _field(),
        "Submit application": _button(require=("Full name", "Email", "Resume"),
                                      set_flags={"applied": True}, go="thanks"),
    }),
    "docs": Scene("https://example.test/docs", {
        "Search docs": _field(),
        "Find": _button(require=("Search docs",), set_flags={"docs_searched": True}),
    }),
    "results": Scene("https://example.test/results", {
        "Result one": _link("docs"),
        "Back": _link("home"),
    }),
})

_PHONE = World("phone", "home", {
    "home": Scene("home", {
        "Messages": _link("messages"),
        "Contacts": _link("contacts"),
        "Settings": _link("settings"),
        "Clock": _link("clock"),
    }),
    "messages": Scene("messages", {
        "To": _field(),
        "Body": _field(),
        "Send": _button(require=("To", "Body"), set_flags={"sent": True},
                        go="messages_sent"),
    }),
    "messages_sent": Scene("messages_sent", {
        "Home": _link("home"),
        "New message": _link("messages"),
    }),
    "contacts": Scene("contacts", {
        "Ada Lovelace": _link("contact_ada"),
        "Grace Hopper": _link("contact_grace"),
    }),
    "contact_ada": Scene("contact_ada", {
        "Call": _button(set_flags={"called": True}),
        "Message": _link("messages"),
    }),
    "contact_grace": Scene("contact_grace", {
        "Call": _button(set_flags={"called": True}),
        "Message": _link("messages"),
    }),
    "settings": Scene("settings", {
        "Wi-Fi": _toggle("wifi"),
        "Bluetooth": _toggle("bluetooth"),
        "Airplane mode": _toggle("airplane"),
        "Done": _button(go="home"),
    }),
    "clock": Scene("clock", {
        "Start timer": _button(set_flags={"timer": True}),
        "Alarms": _link("alarms"),
    }),
    "alarms": Scene("alarms", {
        "Time": _field(),
        "Set alarm": _button(require=("Time",), set_flags={"alarm_set": True}),
    }),
})

_DESKTOP = World("desktop", "desktop", {
    "desktop": Scene("desktop", {
        "Notes": _link("notes"),
        "Files": _link("files"),
        "Terminal": _link("terminal"),
        "Settings": _link("settings"),
    }),
    "notes": Scene("notes", {
        "Document": _field(),
        "Save": _button(require=("Document",), set_flags={"saved": True}),
    }),
    "files": Scene("files", {
        "Documents": _link("documents"),
        "Projects": _link("projects"),
    }),
    "documents": Scene("documents", {
        "New file": _button(go="editor"),
    }),
    "editor": Scene("editor", {
        "Filename": _field(),
        "Contents": _field(),
        "Create": _button(require=("Filename", "Contents"),
                          set_flags={"created": True}, go="files"),
    }),
    "projects": Scene("projects", {
        "Report.txt": _link("report"),
    }),
    "report": Scene("report", {
        "Open": _button(set_flags={"opened": True}),
    }),
    "terminal": Scene("terminal", {
        "Command": _field(),
        "Run": _button(require=("Command",), set_flags={"ran": True}),
    }),
    "settings": Scene("settings", {
        "Auto-save": _toggle("auto_save"),
        "Apply": _button(set_flags={"applied": True}),
    }),
})


def fixture_worlds() -> dict[str, World]:
    """The three built-in fixture environments, keyed by environment name."""
    return {"browser": _BROWSER, "phone": _PHONE, "desktop": _DESKTOP}


def _flag_name(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


class BenchmarkExecutor(Protocol):
    """What the harness needs from an injected environment executor."""

    environment: str
    state: dict

    def reset(self, overrides: Mapping[str, object] | None = None) -> None: ...

    def run(self, action: dict) -> str: ...


class FixtureExecutor:
    """Deterministic in-memory executor for one :class:`World`.

    ``state`` is ``{"scene", "fields", "flags", "history", "focus"}``. Actions
    address elements by their visible label only: no selector, coordinate or
    element id is ever consulted. An action that cannot be applied raises
    :class:`ActionError` and leaves the state as it was before that action.
    """

    def __init__(self, world: World) -> None:
        self.world = world
        self.environment = world.name
        self.state: dict = {}
        self.reset()

    def reset(self, overrides: Mapping[str, object] | None = None) -> None:
        state = {
            "scene": self.world.start,
            "fields": {},
            "flags": {},
            "history": [],
            "focus": "",
        }
        if overrides:
            _apply_setup(state, overrides)
        if state["scene"] not in self.world.scenes:
            raise ActionError(f"no scene named {state['scene']!r}")
        self.state = state

    @property
    def scene(self) -> Scene:
        return self.world.scenes[self.state["scene"]]

    def run(self, action: dict) -> str:
        snapshot = copy.deepcopy(self.state)
        try:
            return self._dispatch(action)
        except ActionError:
            # One action is atomic: a rejected action leaves no partial state.
            self.state = snapshot
            raise

    def _dispatch(self, action: dict) -> str:
        kind = action["kind"]
        target = action.get("target", "")
        text = action.get("text", "")
        if kind == "open":
            return self._open(text or target)
        if kind == "click":
            return self._click(target)
        if kind == "type":
            return self._type(target, text)
        if kind == "key":
            return self._key(text or target)
        if kind == "swipe":
            return self._swipe(text or target)
        if kind == "read":
            return self._read(target)
        raise ActionError(f"unsupported action kind {kind!r}")

    # -- actions -----------------------------------------------------------

    def _open(self, value: str) -> str:
        if not value:
            raise ActionError("open needs a url or scene name")
        for name, scene in self.world.scenes.items():
            if value in (name, scene.url) or (
                scene.url and value.rstrip("/") == scene.url.rstrip("/")
            ):
                self._navigate(name)
                return f"opened {name}"
        raise ActionError(f"no scene at {value!r}")

    def _click(self, target: str) -> str:
        if not target:
            raise ActionError("click needs a target label")
        element = self._element(target)
        if element.kind == "field":
            self.state["focus"] = target
            return f"focused {target}"
        if element.kind == "toggle":
            flag = element.toggle or _flag_name(target)
            self.state["flags"][flag] = not bool(self.state["flags"].get(flag))
            return f"toggled {flag}"
        if element.kind == "button":
            missing = [name for name in element.require
                       if not self.state["fields"].get(name)]
            if missing:
                raise ActionError(f"{target!r} needs {', '.join(missing)}")
            for key, value in element.set_flags.items():
                self.state["flags"][key] = value
            if element.toggle:
                flag = element.toggle
                self.state["flags"][flag] = not bool(self.state["flags"].get(flag))
            if element.go:
                self._navigate(element.go)
            return f"clicked {target}"
        if element.kind == "link":
            if not element.go:
                raise ActionError(f"link {target!r} has no destination")
            self._navigate(element.go)
            return f"followed {target}"
        raise ActionError(f"unknown element kind {element.kind!r}")

    def _type(self, target: str, text: str) -> str:
        label = target or self.state["focus"]
        if not label:
            raise ActionError("type needs a target or a focused field")
        element = self._element(label)
        if element.kind != "field":
            raise ActionError(f"{label!r} is not a field")
        self.state["fields"][label] = text
        self.state["focus"] = label
        return f"typed {len(text)} chars into {label}"

    def _key(self, key: str) -> str:
        key = key.lower()
        if key == "back":
            if not self.state["history"]:
                raise ActionError("no history to go back to")
            self.state["scene"] = self.state["history"].pop()
            self.state["focus"] = ""
            return f"back to {self.state['scene']}"
        if key == "home":
            self.state["scene"] = self.world.start
            self.state["history"] = []
            self.state["focus"] = ""
            return f"home {self.state['scene']}"
        if key == "enter":
            buttons = [label for label, element in self.scene.elements.items()
                       if element.kind == "button"]
            if not buttons:
                raise ActionError("no button to press")
            return self._click(buttons[0])
        raise ActionError(f"unknown key {key!r}")

    def _swipe(self, direction: str) -> str:
        return f"swiped {direction or 'up'}"

    def _read(self, target: str) -> str:
        element = self._element(target)
        if element.kind == "field":
            return self.state["fields"].get(target, "")
        return element.text or element.kind

    # -- internals ---------------------------------------------------------

    def _element(self, label: str) -> Element:
        element = self.scene.elements.get(label)
        if element is None:
            visible = ", ".join(sorted(self.scene.elements)) or "(none)"
            raise ActionError(
                f"{self.state['scene']}: no element {label!r}; visible: {visible}"
            )
        return element

    def _navigate(self, scene_name: str) -> None:
        if scene_name not in self.world.scenes:
            raise ActionError(f"no scene named {scene_name!r}")
        if scene_name != self.state["scene"]:
            self.state["history"].append(self.state["scene"])
        self.state["scene"] = scene_name
        self.state["focus"] = ""


def _apply_setup(state: dict, overrides: Mapping[str, object]) -> None:
    """Merge validated setup overrides into a fresh state."""
    for key, value in overrides.items():
        if key not in SETUP_KEYS:
            raise ActionError(f"setup key {key!r} is not one of {sorted(SETUP_KEYS)}")
        if key == "scene":
            if not isinstance(value, str):
                raise ActionError("setup scene must be a string")
            state["scene"] = value
        elif isinstance(value, Mapping) and isinstance(state.get(key), dict):
            state[key].update(value)
        else:
            state[key] = value


def default_executors() -> dict[str, Callable[[], FixtureExecutor]]:
    """Fresh-executor factories for the built-in fixture worlds."""
    worlds = fixture_worlds()
    return {name: (lambda world=world: FixtureExecutor(world))
            for name, world in worlds.items()}


# -- pack loading and validation ---------------------------------------------

@dataclass(frozen=True)
class Task:
    """One validated benchmark task."""

    id: str
    environment: str
    instruction: str
    actions: tuple[dict, ...]
    expect: Mapping[str, object]
    setup: Mapping[str, object] = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    description: str = ""


def _fail(where: str, message: str) -> None:
    raise PackError(f"{where}: {message}")


def _check_expect(value: object, where: str, path: str = "expect") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str) or not key:
                _fail(where, f"{path} keys must be non-empty strings")
            _check_expect(child, where, f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            _check_expect(child, where, f"{path}[{index}]")
        return
    if value is None or isinstance(value, (str, int, float, bool)):
        return
    _fail(where, f"{path} holds {type(value).__name__}; expected JSON scalars, lists or objects")


def _validate_action(raw: object, where: str, index: int) -> dict:
    at = f"action {index}"
    if not isinstance(raw, dict):
        _fail(where, f"{at} must be an object")
    selectors = sorted(set(raw) & SELECTOR_KEYS)
    if selectors:
        _fail(where, f"{at} is selector-based ({', '.join(selectors)}); packs are selector-free")
    unknown = sorted(set(raw) - ACTION_KEYS)
    if unknown:
        _fail(where, f"{at} has unknown keys: {', '.join(unknown)}")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in ACTION_KINDS:
        _fail(where, f"{at} kind must be one of {', '.join(ACTION_KINDS)}; got {kind!r}")
    for name in ("target", "text"):
        if name in raw and not isinstance(raw[name], str):
            _fail(where, f"{at} {name} must be a string")
    if kind in ("click", "read") and not raw.get("target"):
        _fail(where, f"{at} ({kind}) needs a target label")
    if kind == "open" and not (raw.get("text") or raw.get("target")):
        _fail(where, f"{at} (open) needs a url or scene name")
    if kind == "type" and "text" not in raw:
        _fail(where, f"{at} (type) needs text")
    if kind == "key" and not (raw.get("text") or raw.get("target")):
        _fail(where, f"{at} (key) needs a key name")
    return {"kind": kind,
            **({"target": raw["target"]} if "target" in raw else {}),
            **({"text": raw["text"]} if "text" in raw else {})}


def _validate_setup(raw: object, where: str) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _fail(where, "setup must be an object")
    unknown = sorted(set(raw) - SETUP_KEYS)
    if unknown:
        _fail(where, f"setup has unknown keys: {', '.join(unknown)}")
    if "scene" in raw and not isinstance(raw["scene"], str):
        _fail(where, "setup scene must be a string")
    for name in ("fields", "flags"):
        if name in raw:
            value = raw[name]
            if not isinstance(value, dict):
                _fail(where, f"setup {name} must be an object")
            for key, item in value.items():
                if not isinstance(key, str) or not key:
                    _fail(where, f"setup {name} keys must be non-empty strings")
                if name == "fields" and not isinstance(item, str):
                    _fail(where, f"setup fields.{key} must be a string")
                if name == "flags" and not isinstance(item, bool):
                    _fail(where, f"setup flags.{key} must be a boolean")
    return dict(raw)


def _validate_task(raw: object, where: str) -> Task:
    if not isinstance(raw, dict):
        _fail(where, "task must be a JSON object")
    unknown = sorted(set(raw) - TASK_KEYS)
    if unknown:
        _fail(where, f"unknown task keys: {', '.join(unknown)}")
    for name in ("id", "environment", "instruction"):
        value = raw.get(name)
        if not isinstance(value, str) or not value.strip():
            _fail(where, f"{name} must be a non-empty string")
    task_id = raw["id"]
    if not _ID.fullmatch(task_id):
        _fail(where, f"id {task_id!r} must match [a-z0-9][a-z0-9._-]*")
    environment = raw["environment"]
    if environment not in ENVIRONMENTS:
        _fail(where, f"environment must be one of {', '.join(ENVIRONMENTS)}; got {environment!r}")
    actions_raw = raw.get("actions")
    if not isinstance(actions_raw, list) or not actions_raw:
        _fail(where, "actions must be a non-empty list")
    if len(actions_raw) > MAX_ACTIONS:
        _fail(where, f"actions has {len(actions_raw)} entries; the cap is {MAX_ACTIONS}")
    actions = tuple(_validate_action(action, where, index)
                    for index, action in enumerate(actions_raw))
    success = raw.get("success")
    if not isinstance(success, dict) or set(success) != {"expect"}:
        _fail(where, "success must be an object with exactly one key: expect")
    expect = success["expect"]
    if not isinstance(expect, dict) or not expect:
        _fail(where, "success.expect must be a non-empty object")
    _check_expect(expect, where)
    tags_raw = raw.get("tags", [])
    if not isinstance(tags_raw, list) or not all(isinstance(tag, str) for tag in tags_raw):
        _fail(where, "tags must be a list of strings")
    description = raw.get("description", "")
    if not isinstance(description, str):
        _fail(where, "description must be a string")
    return Task(
        id=task_id,
        environment=environment,
        instruction=raw["instruction"],
        actions=actions,
        expect=expect,
        setup=_validate_setup(raw.get("setup"), where),
        tags=tuple(tags_raw),
        description=description,
    )


def load_tasks(items: object, source: str = "<memory>") -> list[Task]:
    """Validate a decoded task list and return :class:`Task` objects.

    Raises :class:`PackError` on an empty pack, a duplicate id or any malformed
    task. ``source`` prefixes error messages (a path, or path:line for JSONL).
    """
    if isinstance(items, dict):
        unknown = sorted(set(items) - {"version", "tasks"})
        if unknown:
            _fail(source, f"unknown pack keys: {', '.join(unknown)}")
        if items.get("version", PACK_VERSION) != PACK_VERSION:
            _fail(source, f"unsupported pack version {items.get('version')!r}")
        items = items.get("tasks")
    if not isinstance(items, list):
        _fail(source, "pack must be a list of tasks or an object with a tasks list")
    if not items:
        _fail(source, "pack has no tasks")
    tasks: list[Task] = []
    seen: dict[str, int] = {}
    for index, raw in enumerate(items):
        task = _validate_task(raw, f"{source}: task {index}")
        if task.id in seen:
            _fail(source, f"duplicate task id {task.id!r} (tasks {seen[task.id]} and {index})")
        seen[task.id] = index
        tasks.append(task)
    return tasks


def load_pack(path: str | Path) -> list[Task]:
    """Load and validate a ``.jsonl`` or ``.json`` task pack from ``path``."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        items = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise PackError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        return load_tasks(items, source=str(path))
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PackError(f"{path}: invalid JSON: {exc}") from exc
    return load_tasks(decoded, source=str(path))


# -- execution and scoring ----------------------------------------------------

def _state_digest(state: Mapping[str, object]) -> str:
    canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _matches(actual: object, expect: object) -> bool:
    """Recursive subset match: dicts match by expected keys, everything else exactly."""
    if isinstance(expect, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and _matches(actual[key], value)
                   for key, value in expect.items())
    if isinstance(expect, list):
        return isinstance(actual, list) and actual == expect
    return actual == expect


def _mismatches(actual: object, expect: object, path: str = "", limit: int = 3) -> list[str]:
    """Bounded human-readable reasons why ``actual`` does not match ``expect``."""
    where = path or "state"
    if isinstance(expect, dict):
        if not isinstance(actual, dict):
            return [f"{where} is not an object"]
        out = []
        for key, value in expect.items():
            child = f"{path}.{key}" if path else key
            if key not in actual:
                out.append(f"{child} missing")
            else:
                out.extend(_mismatches(actual[key], value, child, limit))
            if len(out) >= limit:
                break
        return out[:limit]
    if actual != expect:
        return [f"{where}: expected {expect!r}, got {actual!r}"]
    return []


@dataclass(frozen=True)
class TaskOutcome:
    """One task's result: status, replay agreement and an audit digest."""

    task_id: str
    environment: str
    ok: bool
    steps: int
    reason: str
    detail: str
    state_sha256: str
    replay_ok: bool

    def to_dict(self) -> dict:
        data = {
            "id": self.task_id,
            "environment": self.environment,
            "status": "pass" if self.ok else "fail",
            "reason": self.reason,
            "steps": self.steps,
            "state_sha256": self.state_sha256,
            "replay": "match" if self.replay_ok else "mismatch",
        }
        if self.detail:
            data["detail"] = self.detail
        return data


def _replay(task: Task, executor: BenchmarkExecutor) -> tuple[dict, list, str | None, int]:
    """Replay a task's plan on a fresh executor: (state, trace, error, steps)."""
    try:
        executor.reset(task.setup)
    except Exception as exc:  # noqa: BLE001 - a setup error is a task failure, not a crash
        return copy.deepcopy(getattr(executor, "state", {}) or {}), [], f"setup: {exc}", 0
    trace: list = []
    for index, action in enumerate(task.actions):
        try:
            result = executor.run(dict(action))
        except Exception as exc:  # noqa: BLE001 - fail closed per task
            trace.append((index, action["kind"], f"error: {exc}"))
            detail = f"step {index} ({action['kind']}): {exc}"
            return copy.deepcopy(executor.state), trace, detail, index + 1
        trace.append((index, action["kind"], result))
    return copy.deepcopy(executor.state), trace, None, len(task.actions)


def run_task(task: Task, executor_factory: Callable[[], BenchmarkExecutor]) -> TaskOutcome:
    """Replay one task twice and score it deterministically."""
    state, trace, error, steps = _replay(task, executor_factory())
    replay_state, replay_trace, replay_error, _ = _replay(task, executor_factory())
    digest = _state_digest(state)
    replay_ok = (digest == _state_digest(replay_state) and trace == replay_trace
                 and error == replay_error)
    if error is not None:
        ok, reason, detail = False, "action_error", error
    elif not _matches(state, task.expect):
        ok, reason = False, "success_mismatch"
        detail = "; ".join(_mismatches(state, task.expect))
    elif not replay_ok:
        ok, reason, detail = False, "nondeterministic", "the second replay diverged"
    else:
        ok, reason, detail = True, "ok", ""
    return TaskOutcome(task_id=task.id, environment=task.environment, ok=ok,
                       steps=steps, reason=reason, detail=detail,
                       state_sha256=digest, replay_ok=replay_ok)


@dataclass
class ScoreReport:
    """A scored pack: one outcome per task plus derived totals."""

    pack: str
    outcomes: list[TaskOutcome] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def passed(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.ok)

    @property
    def failed(self) -> int:
        return self.total - self.passed

    @property
    def score(self) -> float:
        return self.passed / self.total if self.total else 0.0

    def by_environment(self) -> dict[str, dict[str, int]]:
        groups: dict[str, dict[str, int]] = {}
        for outcome in self.outcomes:
            group = groups.setdefault(outcome.environment, {"total": 0, "passed": 0})
            group["total"] += 1
            group["passed"] += int(outcome.ok)
        return {name: groups[name] for name in sorted(groups)}

    def failures(self) -> list[TaskOutcome]:
        return [outcome for outcome in self.outcomes if not outcome.ok]

    def to_dict(self) -> dict:
        return {
            "version": REPORT_VERSION,
            "pack": self.pack,
            "score": round(self.score, 6),
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "environments": self.by_environment(),
            "tasks": [outcome.to_dict() for outcome in self.outcomes],
        }

    def summary(self) -> str:
        lines = [f"pack: {self.pack}",
                 f"score: {self.passed}/{self.total} ({self.score:.3f})"]
        groups = self.by_environment()
        lines.append("environments: " + ", ".join(
            f"{name} {group['passed']}/{group['total']}" for name, group in groups.items()))
        failures = self.failures()
        if not failures:
            lines.append("failures: none")
        else:
            lines.append(f"failures: {len(failures)}")
            for outcome in failures:
                detail = f" - {outcome.detail}" if outcome.detail else ""
                lines.append(f"  {outcome.task_id} ({outcome.environment}): "
                             f"{outcome.reason}{detail}")
        return "\n".join(lines)


def run_pack(tasks: list[Task],
             executors: Mapping[str, Callable[[], BenchmarkExecutor]] | None = None,
             receipts: ReceiptLog | None = None, pack: str = "<memory>") -> ScoreReport:
    """Run every task against its environment executor and score the pack.

    ``executors`` maps an environment name to a fresh-executor factory; the
    built-in fixture worlds are used when omitted. When ``receipts`` is given,
    one hash-chained record is appended per task (id, status, steps, digest,
    replay agreement, reason code) and no raw field text is ever written.
    """
    factories = dict(default_executors() if executors is None else executors)
    report = ScoreReport(pack=pack)
    for task in tasks:
        factory = factories.get(task.environment)
        if factory is None:
            outcome = TaskOutcome(task_id=task.id, environment=task.environment,
                                  ok=False, steps=0, reason="missing_executor",
                                  detail=f"no executor registered for {task.environment!r}",
                                  state_sha256="", replay_ok=False)
        else:
            outcome = run_task(task, factory)
        report.outcomes.append(outcome)
        if receipts is not None:
            receipts.append("benchmark", {
                "task": outcome.task_id,
                "environment": outcome.environment,
                "status": "pass" if outcome.ok else "fail",
                "steps": outcome.steps,
                "state_sha256": outcome.state_sha256,
                "replay": "match" if outcome.replay_ok else "mismatch",
                "reason": outcome.reason,
            })
    return report


# -- baseline and regression gate --------------------------------------------

def baseline_from_report(report: ScoreReport) -> dict:
    """The baseline document a report implies: score plus per-task status."""
    return {
        "version": BASELINE_VERSION,
        "score": round(report.score, 6),
        "tasks": {outcome.task_id: ("pass" if outcome.ok else "fail")
                  for outcome in report.outcomes},
    }


def save_baseline(report: ScoreReport, path: str | Path) -> Path:
    """Write the baseline implied by ``report`` to ``path`` (stable JSON)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(baseline_from_report(report), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


def load_baseline(path: str | Path) -> dict:
    """Load and validate a baseline document, raising :class:`BaselineError`."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BaselineError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BaselineError(f"{path}: baseline must be a JSON object")
    unknown = sorted(set(data) - {"version", "score", "tasks"})
    if unknown:
        raise BaselineError(f"{path}: unknown baseline keys: {', '.join(unknown)}")
    if data.get("version", BASELINE_VERSION) != BASELINE_VERSION:
        raise BaselineError(f"{path}: unsupported baseline version {data.get('version')!r}")
    score = data.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
        raise BaselineError(f"{path}: score must be a number in [0, 1]")
    tasks = data.get("tasks")
    if not isinstance(tasks, dict):
        raise BaselineError(f"{path}: tasks must be an object")
    for task_id, status in tasks.items():
        if not isinstance(task_id, str) or status not in ("pass", "fail"):
            raise BaselineError(
                f"{path}: tasks[{task_id!r}] must be 'pass' or 'fail'; got {status!r}")
    return data


def check_regression(report: ScoreReport, baseline: Mapping[str, object]) -> list[str]:
    """Reasons the report is below the baseline (empty list = no regression).

    A regression is a score drop below the baseline score, a baseline-passing
    task that now fails, or a baseline task missing from the report. New tasks
    are allowed; a baseline-failing task that now passes is an improvement.
    """
    problems: list[str] = []
    baseline_score = float(baseline["score"])  # validated by load_baseline
    if report.score + SCORE_EPSILON < baseline_score:
        problems.append(f"score dropped: {report.score:.3f} < baseline {baseline_score:.3f}")
    current = {outcome.task_id: ("pass" if outcome.ok else "fail")
               for outcome in report.outcomes}
    for task_id in sorted(baseline["tasks"]):
        expected = baseline["tasks"][task_id]
        if task_id not in current:
            problems.append(f"task missing from report: {task_id}")
        elif expected == "pass" and current[task_id] != "pass":
            problems.append(f"task regressed: {task_id}")
    return problems


# -- CLI ----------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m savvy.benchmark",
        description="Run a task pack through fixture executors and gate the score.",
    )
    parser.add_argument("pack", help="task pack file (.jsonl or .json)")
    parser.add_argument("--baseline",
                        help="baseline JSON; exit 1 when the score drops or a task regresses")
    parser.add_argument("--report", help="write the JSON score report here")
    parser.add_argument("--receipts", help="append one hash-chained receipt per task here")
    parser.add_argument("--write-baseline", metavar="FILE",
                        help="write the baseline implied by this run to FILE")
    parser.add_argument("--json", action="store_true",
                        help="print the report JSON, not the summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI: 0 = gate passed, 1 = regression or receipt failure, 2 = usage/pack error."""
    args = _parser().parse_args(argv)
    try:
        tasks = load_pack(args.pack)
    except (OSError, PackError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    receipts = ReceiptLog(args.receipts) if args.receipts else None
    report = run_pack(tasks, receipts=receipts, pack=Path(args.pack).name)
    if args.report:
        Path(args.report).write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.write_baseline:
        save_baseline(report, args.write_baseline)
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True) if args.json else report.summary())
    if receipts is not None:
        ok, detail = verify_receipts(receipts.path)
        print(f"receipts: {receipts.path} ({detail})")
        if not ok:
            return 1
    if args.baseline:
        try:
            baseline = load_baseline(args.baseline)
        except (OSError, BaselineError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        problems = check_regression(report, baseline)
        if problems:
            print("regression gate: FAIL", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        print(f"regression gate: PASS (score {report.score:.3f} >= "
              f"baseline {float(baseline['score']):.3f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
