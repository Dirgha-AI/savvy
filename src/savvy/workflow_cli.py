"""`savvy workflow validate|plan FILE` — offline workflow checks, no dispatch."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .workflow import WorkflowError, WorkflowRunner, validate_workflow


def _load(path: str):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise WorkflowError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"{path} is not valid JSON: {exc}") from exc
    if isinstance(raw, dict) and "steps" in raw:
        raw = raw["steps"]
    return raw


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="savvy workflow",
                                     description="Validate or plan a Savvy workflow (no dispatch).")
    parser.add_argument("verb", choices=("validate", "plan"))
    parser.add_argument("file")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    try:
        steps = _load(args.file)
        summary = validate_workflow(steps)
    except WorkflowError as exc:
        print(f"savvy workflow: {exc}", file=sys.stderr)
        return 2
    if args.verb == "validate":
        payload = {"ok": True, **summary}
    else:
        runner = WorkflowRunner()
        result = runner.run(steps)
        payload = {"ok": result["status"] == "ok", "status": result["status"],
                   "planned": result["planned"], "steps": result["steps"],
                   "outcomes": [o for o in result["outcomes"] if o["status"] != "executed"]}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(" ".join(f"{key}={value}" for key, value in payload.items()
                       if key != "outcomes"))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
