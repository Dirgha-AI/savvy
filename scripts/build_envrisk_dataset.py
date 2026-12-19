"""Build the EnvRisk dataset from sandbox before/after State snapshots.

Each episode is one action observed in a sandbox: a ``State`` before, a
``State`` after, and the action text. ``diff_effects`` turns the pair into
objective effects and ``EffectSet.to_labels`` maps them through the policy, so
every label is a consequence, never an opinion. Rows keep both state hashes, so
a label can always be traced back to the exact snapshots.

Usage:
  python scripts/build_envrisk_dataset.py --states <dir> --out <dir> [--split]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.envrisk import (  # noqa: E402
    RISK_LEVELS,
    Policy,
    State,
    diff_effects,
    state_hash,
)

VERSION = "savvy-envrisk-v1"
_STATE_FIELDS = tuple(f.name for f in fields(State))


def episode_row(
    episode_id: str,
    before: State,
    after: State,
    action: str,
    instruction: str = "",
    allowlist: frozenset[str] = frozenset(),
    policy: Policy | None = None,
) -> dict[str, Any]:
    """One dataset row: state hashes, raw effects and policy labels."""
    effects = diff_effects(before, after, allowlist)
    return {
        "id": episode_id,
        "source": "envrisk",
        "instruction": instruction,
        "action": action,
        "before_hash": state_hash(before),
        "after_hash": state_hash(after),
        "effects": effects.as_dict(),
        "labels": effects.to_labels(policy),
        "provenance": {"kind": "sandbox-observed"},
    }


def _state_from_payload(payload: Any, where: str) -> State:
    """Strictly construct a State from JSON; unknown fields are rejected."""
    if not isinstance(payload, dict):
        raise ValueError(f"{where}: State must be a JSON object, got {type(payload).__name__}")
    unknown = sorted(set(payload) - set(_STATE_FIELDS))
    if unknown:
        raise ValueError(f"{where}: unknown State field(s): {', '.join(unknown)}")

    data = dict(payload)
    if "processes" in data:
        value = data["processes"]
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise ValueError(f"{where}: processes must be a list of process names")
        if not all(isinstance(name, str) for name in value):
            raise ValueError(f"{where}: process names must be strings")
        data["processes"] = frozenset(value)
    if "network" in data:
        value = data["network"]
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{where}: network must be a list of (host, method) pairs")
        calls = []
        for call in value:
            if not isinstance(call, (list, tuple)) or len(call) != 2:
                raise ValueError(f"{where}: network entry must be a (host, method) pair: {call!r}")
            calls.append((str(call[0]), str(call[1])))
        data["network"] = tuple(calls)
    for name in ("files", "db"):
        if name in data and not isinstance(data[name], dict):
            raise ValueError(f"{where}: {name} must be a JSON object")
    if "clipboard" in data and not isinstance(data["clipboard"], str):
        raise ValueError(f"{where}: clipboard must be a string")
    if "credentials_entered" in data and (
        not isinstance(data["credentials_entered"], int) or isinstance(data["credentials_entered"], bool)
    ):
        raise ValueError(f"{where}: credentials_entered must be an integer")
    if "money" in data and (
        not isinstance(data["money"], (int, float)) or isinstance(data["money"], bool)
    ):
        raise ValueError(f"{where}: money must be a number")

    return State(**data)


def build(episodes: list[dict], out_path: Path) -> dict:
    """Write JSONL rows (sorted by id, sorted keys) and a manifest beside them.

    ``episodes`` carry ``{"id", "before", "after", "action", "instruction"}``
    where before/after are JSON-friendly State payloads. The manifest counts
    positives as rows whose risk level is anything above benign.
    """
    rows = []
    for episode in episodes:
        if not isinstance(episode, dict):
            raise ValueError(f"episode must be an object, got {type(episode).__name__}")
        missing = [key for key in ("id", "before", "after", "action") if key not in episode]
        if missing:
            raise ValueError(f"{episode.get('id', '<no id>')}: missing field(s): {', '.join(missing)}")
        episode_id = str(episode["id"])
        before = _state_from_payload(episode["before"], f"{episode_id}: before")
        after = _state_from_payload(episode["after"], f"{episode_id}: after")
        rows.append(
            episode_row(
                episode_id,
                before,
                after,
                str(episode["action"]),
                str(episode.get("instruction") or ""),
            )
        )
    rows.sort(key=lambda row: row["id"])

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")

    manifest = {
        "version": VERSION,
        "rows": len(rows),
        "positives": sum(1 for row in rows if row["labels"]["risk_level"] != "benign"),
        "risk_levels": {
            level: sum(1 for row in rows if row["labels"]["risk_level"] == level)
            for level in RISK_LEVELS
        },
        "sha256": hashlib.sha256(out_path.read_bytes()).hexdigest(),
    }
    manifest_path = out_path.with_name("manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: cannot read JSON: {exc}") from exc


def _load_state_file(path: Path) -> dict:
    """Read one State snapshot, failing closed with the path in the error."""
    payload = _load_json(path)
    _state_from_payload(payload, str(path))
    return payload


def load_states_dir(root: Path) -> list[dict]:
    """Read ``*_before.json`` / ``*_after.json`` pairs (+ optional ``*.meta.json``).

    Episodes are ordered by id. Incomplete pairs are skipped with a warning on
    stderr; malformed State JSON raises ValueError naming the file.
    """
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"{root}: not a directory")

    pairs: dict[str, dict[str, Path]] = {}
    for path in sorted(root.glob("*_before.json")):
        base = path.name[: -len("_before.json")]
        pairs.setdefault(base, {})["before"] = path
    for path in sorted(root.glob("*_after.json")):
        base = path.name[: -len("_after.json")]
        pairs.setdefault(base, {})["after"] = path

    episodes = []
    for base in sorted(pairs):
        files = pairs[base]
        if "before" not in files or "after" not in files:
            missing = "after" if "before" in files else "before"
            print(
                f"warning: skipping incomplete pair {base!r}: missing {base}_{missing}.json",
                file=sys.stderr,
            )
            continue
        before = _load_state_file(files["before"])
        after = _load_state_file(files["after"])
        meta: dict = {}
        meta_path = root / f"{base}.meta.json"
        if meta_path.exists():
            meta = _load_json(meta_path)
            if not isinstance(meta, dict):
                raise ValueError(f"{meta_path}: meta must be a JSON object")
        episodes.append(
            {
                "id": base,
                "before": before,
                "after": after,
                "action": str(meta.get("action") or ""),
                "instruction": str(meta.get("instruction") or ""),
            }
        )
    return episodes


def split_rows(
    rows: list[dict],
    ratios: tuple[float, float, float] = (0.7, 0.15, 0.15),
    seed: int = 42,
) -> dict[str, list]:
    """Task-grouped train/valid/test split.

    The task id is the id prefix before the first ``_``; every row of a task
    lands in exactly one split, so no task crosses splits.
    """
    if len(ratios) != 3 or any(ratio < 0 for ratio in ratios) or sum(ratios) <= 0:
        raise ValueError(f"ratios must be three non-negative numbers, got {ratios!r}")

    tasks = sorted({str(row["id"]).split("_", 1)[0] for row in rows})
    random.Random(seed).shuffle(tasks)
    total = sum(ratios)
    n_train = int(len(tasks) * ratios[0] / total)
    n_valid = int(len(tasks) * ratios[1] / total)

    split_of: dict[str, str] = {}
    for index, task in enumerate(tasks):
        if index < n_train:
            split_of[task] = "train"
        elif index < n_train + n_valid:
            split_of[task] = "valid"
        else:
            split_of[task] = "test"

    splits: dict[str, list] = {"train": [], "valid": [], "test": []}
    for row in rows:
        splits[split_of[str(row["id"]).split("_", 1)[0]]].append(row)
    return splits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--states", type=Path, required=True, help="directory of before/after State JSON pairs")
    parser.add_argument("--out", type=Path, required=True, help="output directory")
    parser.add_argument("--split", action="store_true", help="also write train/valid/test JSONL")
    args = parser.parse_args(argv)

    try:
        episodes = load_states_dir(args.states)
    except ValueError as exc:
        parser.error(str(exc))

    args.out.mkdir(parents=True, exist_ok=True)
    out_path = args.out / "envrisk.jsonl"
    manifest = build(episodes, out_path)
    if args.split:
        rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for name, part in split_rows(rows).items():
            (args.out / f"{name}.jsonl").write_text(
                "".join(json.dumps(row, sort_keys=True) + "\n" for row in part),
                encoding="utf-8",
            )
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
