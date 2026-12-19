"""Phone session loop (PhoneGo round loop, MIT): round-0 macro-first routing
through the app map or macro library, an injected command runner, fallback
planner rounds with typed handover outcomes, per-round checkpoints and
deterministic round accounting. Executes nothing itself: the caller supplies
the runner (ADB, WDA, UIA or a dry run) and the fallback planner.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable

from .app_map import AppMap
from .devices import PhoneAction
from .macros import Macro, MacroLibrary, plan_replay


@dataclass
class PhoneRound:
    """One recorded round: macro routing, fallback action, handover or terminal."""

    round: int
    kind: str  # "macro" | "fallback" | "handover" | "done" | "failed"
    detail: str
    command: str | None = None


Runner = Callable[[str], str]
Fallback = Callable[[str, list[PhoneRound]], PhoneAction | None]


def dry_runner(seen: list[str]) -> Runner:
    """Runner that records each command and returns "ok"; spawns no process."""
    def runner(command: str) -> str:
        seen.append(command)
        return "ok"
    return runner


class PhoneSession:
    """Bounded phone task loop: macro-first round 0, then fallback rounds.

    ``runner`` executes one rendered command (ADB/WDA/UIA or a dry run).
    ``library`` routes the task to a known macro; ``app_map``, when given, is
    consulted first. Rounds are numbered from 0 and stop at ``max_rounds``
    fallback attempts. Every round is recorded and, with ``checkpoint_store``,
    checkpointed as ``(task_id, round, plan_remaining, receipt_seq=0)``.
    """

    def __init__(
        self,
        runner: Runner,
        library: MacroLibrary,
        app_map: AppMap | None = None,
        task_id: str = "default",
        max_rounds: int = 12,
        width: int = 1080,
        height: int = 2400,
        checkpoint_store: object | None = None,
    ) -> None:
        if not callable(runner):
            raise TypeError("runner must be callable")
        if not isinstance(library, MacroLibrary):
            raise TypeError("library must be a MacroLibrary")
        if app_map is not None and not isinstance(app_map, AppMap):
            raise TypeError("app_map must be an AppMap or None")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
            raise ValueError("max_rounds must be a positive integer")
        for label, value in (("width", width), ("height", height)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{label} must be a positive integer")
        self.runner = runner
        self.library = library
        self.app_map = app_map
        self.task_id = task_id
        self.max_rounds = max_rounds
        self.width = width
        self.height = height
        self.checkpoint_store = checkpoint_store

    def run(self, task: str, fallback: Fallback) -> dict:
        """Run one task to done/handover/failed, never crashing on runner errors.

        ``fallback(task, history)`` gets the PhoneRounds so far and returns the
        next PhoneAction, or None to finish. A ``hand_over`` action stops the
        session with status ``handover``. Returns
        ``{"task", "status", "rounds", "commands"}``.
        """
        if not isinstance(task, str):
            raise ValueError("task must be a string")
        if not callable(fallback):
            raise TypeError("fallback must be callable")
        store = self._resolve_checkpoint_store()
        if store is not None and not callable(getattr(store, "save", None)):
            raise TypeError(
                "checkpoint_store must expose "
                "save(task_id, round, plan_remaining, receipt_seq)"
            )
        rounds: list[PhoneRound] = []
        commands: list[str] = []

        def record(round_no: int, kind: str, detail: str,
                   command: str | None = None,
                   plan_remaining: list[str] | None = None) -> None:
            rounds.append(PhoneRound(round_no, kind, detail, command))
            if store is not None:
                store.save(
                    task_id=self.task_id,
                    round=round_no,
                    plan_remaining=list(plan_remaining or []),
                    receipt_seq=0,
                )

        macro = self._route(task)
        round_no = 0
        if macro is not None:
            plan = plan_replay(macro)
            failure: tuple[int, str, BaseException] | None = None
            for index, command in enumerate(plan):
                commands.append(command)
                try:
                    self.runner(command)
                except Exception as exc:  # fail closed: never crash the session
                    failure = (index, command, exc)
                    break
            if failure is None:
                record(0, "macro", f"macro {macro.name!r} replayed ({len(plan)} commands)")
                record(1, "done", f"macro {macro.name!r} completed")
                return self._result(task, "done", rounds, commands)
            index, command, exc = failure
            record(0, "macro", f"macro {macro.name!r} failed: {exc}",
                   command, plan[index + 1:])
            round_no = 1

        while True:
            if round_no >= self.max_rounds:
                record(round_no, "failed", f"max rounds ({self.max_rounds}) exhausted")
                return self._result(task, "failed", rounds, commands)
            try:
                action = fallback(task, list(rounds))
            except Exception as exc:  # fail closed: a bad planner is a failed round
                record(round_no, "failed", f"fallback raised: {exc}")
                return self._result(task, "failed", rounds, commands)
            if action is None:
                record(round_no, "done", "fallback returned no action")
                return self._result(task, "done", rounds, commands)
            if not isinstance(action, PhoneAction):
                record(round_no, "failed",
                       f"fallback returned {type(action).__name__}, expected PhoneAction")
                return self._result(task, "failed", rounds, commands)
            if action.name == "hand_over":
                record(round_no, "handover", action.text or "hand over to a human")
                return self._result(task, "handover", rounds, commands)
            command = action.to_adb(self.width, self.height)
            commands.append(command)
            try:
                self.runner(command)
            except Exception as exc:  # fail closed: never crash the session
                record(round_no, "fallback", f"{action.name} failed: {exc}", command)
            else:
                record(round_no, "fallback", f"{action.name} executed", command)
            round_no += 1

    def _route(self, task: str) -> Macro | None:
        if self.app_map is not None:
            operation = self.app_map.route(task, library=self.library)
            if operation is not None:
                return operation.to_macro()
        return self.library.route(task)

    def _resolve_checkpoint_store(self) -> object | None:
        """Return the store, or lazily import savvy.checkpoint for a path.

        checkpoint.py is optional; when it is absent a path store degrades to
        a clear RuntimeError instead of a broken import at module load.
        """
        store = self.checkpoint_store
        if store is None or not isinstance(store, (str, os.PathLike)):
            return store
        try:
            from .checkpoint import CheckpointStore
        except ImportError as exc:
            raise RuntimeError(
                "checkpoint_store was given as a path but savvy.checkpoint is "
                "not available; pass an object exposing "
                "save(task_id, round, plan_remaining, receipt_seq)"
            ) from exc
        return CheckpointStore(store)

    @staticmethod
    def _result(task: str, status: str, rounds: list[PhoneRound],
                commands: list[str]) -> dict:
        return {"task": task, "status": status, "rounds": rounds,
                "commands": commands}
