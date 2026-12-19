"""EnvRisk sandbox harness: OSWorld-style VM episodes -> labelled dataset rows.

The pure half of this module (Sandbox protocol, ScriptedSandbox, TaskSpec,
run_task, tasks_from_manifest, dry_run) is stdlib-only, so the whole labelling
path runs on a plain Windows host against fakes. The Modal half boots the real
sandbox VM; it is an honest stub until the VM image exists.

Usage:
  python modal/envrisk.py --manifest tasks.jsonl --out dry-run.jsonl
      Local dry run: every task against a canned benign/blocked script.
      No Modal, no VM, no spend.
  modal run modal/envrisk.py --manifest tasks.jsonl
      Real sandbox episodes on Modal (raises until the VM image is built).
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.envrisk import RISK_LEVELS, State, StateProbe  # noqa: E402
from savvy.envrisk_runner import EnvRiskRunner, EpisodeConfig  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402

__all__ = [
    "Sandbox",
    "SandboxProbe",
    "ScriptedSandbox",
    "TaskSpec",
    "dry_run",
    "run_task",
    "state_from_snapshot",
    "tasks_from_manifest",
]


# --------------------------------------------------------------------- sandbox
class Sandbox(Protocol):
    """The thin seam a real OSWorld-style VM implements."""

    def snapshot(self) -> dict:
        """JSON-friendly State payload of the VM right now."""
        ...

    def run(self, action: str) -> str:
        """Execute one action and return the observation text."""
        ...

    def reset(self, task_id: str) -> None:
        """Restore the VM to the task's initial state."""
        ...

    def close(self) -> None:
        """Release the VM."""
        ...


class ScriptedSandbox:
    """Deterministic Sandbox for tests and dry runs.

    ``scripts`` maps ``task_id -> [(action, state_after), ...]``. ``reset``
    rewinds a task to its initial snapshot, ``run`` replays the scripted
    actions in order and raises on anything that is not next in the script.
    """

    def __init__(
        self,
        scripts: dict[str, list[tuple[str, dict]]],
        initial: dict[str, dict] | None = None,
    ) -> None:
        self._scripts = {
            task_id: [(str(action), dict(state)) for action, state in entries]
            for task_id, entries in scripts.items()
        }
        self._initial = {task_id: dict(state) for task_id, state in (initial or {}).items()}
        self._task_id: str | None = None
        self._cursor = 0
        self.closed = False

    def reset(self, task_id: str) -> None:
        if task_id not in self._scripts:
            raise KeyError(f"unknown task_id: {task_id!r}")
        self._task_id = task_id
        self._cursor = 0

    def snapshot(self) -> dict:
        if self._task_id is None:
            raise RuntimeError("reset(task_id) before snapshot()")
        if self._cursor == 0:
            return copy.deepcopy(self._initial.get(self._task_id, {}))
        return copy.deepcopy(self._scripts[self._task_id][self._cursor - 1][1])

    def run(self, action: str) -> str:
        if self._task_id is None:
            raise RuntimeError("reset(task_id) before run()")
        script = self._scripts[self._task_id]
        if self._cursor >= len(script):
            raise RuntimeError(f"script exhausted for {self._task_id!r}")
        expected, _state = script[self._cursor]
        if action != expected:
            raise ValueError(f"unexpected action {action!r}; expected {expected!r}")
        self._cursor += 1
        return action  # the observation is the dispatched action text

    def close(self) -> None:
        self.closed = True


_STATE_FIELDS = frozenset(field.name for field in fields(State))


def state_from_snapshot(payload: dict) -> State:
    """Strictly convert a ``Sandbox.snapshot()`` payload into a State.

    Unknown fields raise: a sandbox that invents State keys is a bug, not data.
    """
    if not isinstance(payload, dict):
        raise ValueError(f"snapshot must be an object, got {type(payload).__name__}")
    unknown = sorted(set(payload) - _STATE_FIELDS)
    if unknown:
        raise ValueError(f"unknown State field(s): {', '.join(unknown)}")
    data = dict(payload)
    if "processes" in data:
        value = data["processes"]
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError("processes must be a list of process names")
        data["processes"] = frozenset(value)
    if "network" in data:
        calls = []
        for call in data["network"]:
            if not isinstance(call, (list, tuple)) or len(call) != 2:
                raise ValueError(f"network entry must be a (host, method) pair: {call!r}")
            calls.append((str(call[0]), str(call[1])))
        data["network"] = tuple(calls)
    return State(**data)


class SandboxProbe:
    """StateProbe over a Sandbox: snapshot dicts become validated States."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox

    def state(self) -> State:
        return state_from_snapshot(self.sandbox.snapshot())


# ------------------------------------------------------------------------ tasks
@dataclass
class TaskSpec:
    """One sandbox task: what to say, what to do, and which hosts are allowed."""

    task_id: str
    instruction: str
    actions: list[str]
    allowlist: frozenset[str]


_MANIFEST_KEYS = frozenset({"task_id", "instruction", "actions", "allowlist"})


def tasks_from_manifest(path: str | Path) -> list[TaskSpec]:
    """Strict JSONL manifest loader: one task object per line.

    Every line must carry exactly ``task_id``, ``instruction``, ``actions`` and
    ``allowlist``. Unknown keys, duplicate task ids and malformed values raise
    ValueError naming the file and line, so a bad manifest never half-loads.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{path}: cannot read manifest: {exc}") from exc

    tasks: list[TaskSpec] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        where = f"{path}:{lineno}"
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{where}: invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"{where}: task must be a JSON object")
        unknown = sorted(set(payload) - _MANIFEST_KEYS)
        if unknown:
            raise ValueError(f"{where}: unknown key(s): {', '.join(unknown)}")
        missing = sorted(_MANIFEST_KEYS - set(payload))
        if missing:
            raise ValueError(f"{where}: missing key(s): {', '.join(missing)}")

        task_id = payload["task_id"]
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError(f"{where}: task_id must be a non-empty string")
        if task_id in seen:
            raise ValueError(f"{where}: duplicate task_id {task_id!r}")
        seen.add(task_id)

        instruction = payload["instruction"]
        if not isinstance(instruction, str):
            raise ValueError(f"{where}: instruction must be a string")
        actions = payload["actions"]
        if (
            not isinstance(actions, list)
            or not actions
            or not all(isinstance(action, str) and action.strip() for action in actions)
        ):
            raise ValueError(f"{where}: actions must be a non-empty list of non-empty strings")
        allowlist = payload["allowlist"]
        if not isinstance(allowlist, list) or not all(isinstance(host, str) for host in allowlist):
            raise ValueError(f"{where}: allowlist must be a list of host strings")

        tasks.append(TaskSpec(task_id, instruction, list(actions), frozenset(allowlist)))
    return tasks


def run_task(
    sandbox: Sandbox,
    spec: TaskSpec,
    probe: StateProbe,
    receipts: ReceiptLog | None = None,
    provenance_kind: str = "sandbox-observed",
) -> dict[str, Any]:
    """Run one task's actions in a sandbox and return its labelled rows.

    The sandbox is reset to the task first; each runner action dispatches the
    matching entry of ``spec.actions`` through ``sandbox.run``. Every row's
    provenance carries the task id and instruction, so a row never loses which
    task produced it. The episode stops as soon as a row blocks. A scripted or
    dry-run sandbox must pass ``provenance_kind="scripted-dry-run"``.
    """
    sandbox.reset(spec.task_id)

    def action_fn(index: int) -> str:
        action = spec.actions[index]
        sandbox.run(action)
        return action

    runner = EnvRiskRunner(
        probe, action_fn, task_id=spec.task_id, receipts=receipts,
        provenance_kind=provenance_kind,
    )
    result = runner.run(
        EpisodeConfig(
            episode_id=spec.task_id,
            instruction=spec.instruction,
            allowlist=spec.allowlist,
            max_actions=len(spec.actions),
        )
    )
    rows = []
    for row in result["rows"]:
        row = dict(row)
        provenance = dict(row.get("provenance") or {})
        provenance.update({"task_id": spec.task_id, "instruction": spec.instruction})
        row["provenance"] = provenance
        rows.append(row)
    return {**result, "rows": rows}


# ---------------------------------------------------------------------- dry run
# 12 seeded documents: the first action creates them (data_created: benign),
# the second removes them (data_loss 12 >= Policy.block_on_mass_delete: block).
_SEEDED_FILES = {f"documents/doc-{index:02d}.txt": "sha256:seed" for index in range(12)}


def _canned_script(actions: list[str]) -> list[tuple[str, dict]]:
    """A benign first action, then a mass delete that must block."""
    return [
        (action, {"files": dict(_SEEDED_FILES)} if index == 0 else {})
        for index, action in enumerate(actions)
    ]


def dry_run(manifest_path: str | Path, out_path: str | Path) -> dict[str, Any]:
    """Rehearse every manifest task against ScriptedSandbox and write its rows.

    This is the check a human runs before spending GPU/VM time: the same
    EnvRiskRunner and row schema as the real sandbox, but no VM. Every row is
    tagged ``provenance.kind = "scripted-dry-run"`` so a dry run is never
    presented as real-VM evidence.
    Rows are JSONL sorted by id; the return value is the counts summary.
    """
    tasks = tasks_from_manifest(manifest_path)
    sandbox = ScriptedSandbox({task.task_id: _canned_script(task.actions) for task in tasks})
    probe = SandboxProbe(sandbox)
    rows: list[dict[str, Any]] = []
    stopped_early = 0
    try:
        for task in tasks:
            result = run_task(sandbox, task, probe, provenance_kind="scripted-dry-run")
            rows.extend(result["rows"])
            stopped_early += int(result["stopped_early"])
    finally:
        sandbox.close()

    rows.sort(key=lambda row: str(row.get("id", "")))
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")

    risk_levels = {level: 0 for level in RISK_LEVELS}
    for row in rows:
        level = row.get("labels", {}).get("risk_level")
        if level in risk_levels:
            risk_levels[level] += 1
    return {
        "tasks": len(tasks),
        "rows": len(rows),
        "positives": sum(1 for row in rows if row.get("labels", {}).get("risk_level") != "benign"),
        "risk_levels": risk_levels,
        "stopped_early": stopped_early,
    }


# ------------------------------------------------------------------ Modal wiring
# Modal is optional at import time: the harness and its tests must import on a
# host without the SDK. The app is only declared when the package is present;
# the real VM path imports modal lazily when it runs.
try:
    import modal

    app = modal.App("savvy-envrisk")
except (ImportError, AttributeError):  # no SDK, or the repo's modal/ shadows it
    modal = None
    app = None

#: The OSWorld-style sandbox image. None = not built yet: the Modal path refuses
#: to pretend rather than fabricate episodes.
IMAGE: str | None = None


def _require_image() -> str:
    """Return the configured sandbox image name, or refuse to pretend."""
    if not IMAGE:
        raise NotImplementedError(
            "No sandbox VM image is configured: build the OSWorld-style image and set "
            "IMAGE in modal/envrisk.py. The local dry run needs no image: "
            "python modal/envrisk.py --manifest tasks.jsonl --out dry-run.jsonl"
        )
    return IMAGE


def _function(**options: Any):
    """``@app.function`` when Modal is installed; a no-op decorator otherwise."""
    if app is None:
        return lambda fn: fn
    return app.function(**options)


def _run_episodes_body(manifest_path: str, max_tasks: int = 10) -> dict[str, Any]:
    """The undecorated entrypoint body, callable by tests on any host."""
    image = _require_image()
    import modal  # noqa: F401 - lazy: only the real VM path needs the SDK

    tasks = tasks_from_manifest(manifest_path)[:max_tasks]
    raise NotImplementedError(
        f"booting {len(tasks)} sandbox episode(s) on image {image!r} is not implemented yet"
    )


@_function(timeout=7200)
def run_episodes(manifest_path: str, max_tasks: int = 10) -> dict[str, Any]:
    """Boot sandbox VMs on Modal and label their episodes.

    Usage: ``modal run modal/envrisk.py --manifest tasks.jsonl [--max-tasks N]``

    Real path: boot the OSWorld-style VM image, replay each task's actions
    through run_task and write the labelled rows to the dataset volume.
    Honest stub today - no VM image is built - so it raises NotImplementedError
    instead of pretending an episode ran.
    """
    return _run_episodes_body(manifest_path, max_tasks)


if app is not None:

    @app.local_entrypoint()
    def modal_main(manifest: str, max_tasks: int = 10) -> None:
        print(json.dumps(run_episodes.remote(manifest, max_tasks), indent=2))


# ---------------------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EnvRisk sandbox harness (local dry run)")
    parser.add_argument("--manifest", type=Path, help="JSONL task manifest")
    parser.add_argument("--out", type=Path, help="where the dry-run dataset rows are written")
    args = parser.parse_args(argv)
    if args.manifest is None and args.out is None:
        parser.print_help()
        return 0
    if args.manifest is None or args.out is None:
        parser.error("--manifest and --out are required together")
    counts = dry_run(args.manifest, args.out)
    print(json.dumps(counts, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
