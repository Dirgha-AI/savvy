"""Golden-trace runner for deterministic replay (stdlib only).

A trace is a small JSON document pinning one replay: workflow, scripted
executor/verifier outcomes, a seed and clock ticks, plus expected hashes and
the canonical result digest. The runner builds ``FakeClock``/``SeededRng``/
``ScriptedExecutor``/``ScriptedVerifier``, replays on a fresh temporary
receipt log, and compares every pinned field. Any drift fails the check;
``--update`` rewrites expectations and must be run explicitly after review,
never in CI.

CLI: ``PYTHONPATH=src python -m savvy.golden [--update] [trace.json ...]``.
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

from .clock import FakeClock, SeededRng
from .jcs import canonical_jcs
from .receipts import ReceiptLog, verify
from .replay import ReplayEngine, _validated_steps

REQUIRED_TRACE_KEYS = (
    "trace_id", "seed", "clock_ticks", "workflow",
    "executor_script", "verifier_script", "expected",
)
OPTIONAL_TRACE_KEYS = ("max_steps", "description")
EXPECTED_KEYS = (
    "ok", "steps", "succeeded", "failed_at",
    "receipt_hashes", "receipt_sha256", "result_sha256",
)


class ScriptedExecutor:
    """Deterministic executor: each call consumes one scripted result/error."""

    def __init__(self, script: list[dict]) -> None:
        self.script = [dict(item) for item in script]
        self.calls: list[str] = []

    def run(self, command: str) -> str:
        index = len(self.calls)
        self.calls.append(command)
        entry = self.script[index] if index < len(self.script) else {"result": "ok"}
        if "error" in entry:
            raise RuntimeError(entry["error"])
        return entry.get("result", "ok")


class ScriptedVerifier:
    """Deterministic verifier: each call consumes one scripted bool/error."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls = 0

    def __call__(self, step: dict, result_text: str) -> bool:
        index = self.calls
        self.calls += 1
        if index >= len(self.script):
            return True
        entry = self.script[index]
        if isinstance(entry, dict) and "error" in entry:
            raise RuntimeError(entry["error"])
        return bool(entry)


def _no_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def load_trace(path: str | Path) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text, object_pairs_hook=_no_duplicate_pairs)


def validate_trace(trace: object, *, require_expected: bool = True) -> None:
    if not isinstance(trace, dict):
        raise ValueError("trace must be a JSON object")
    allowed = set(REQUIRED_TRACE_KEYS) | set(OPTIONAL_TRACE_KEYS)
    unknown = set(trace) - allowed
    if unknown:
        raise ValueError(f"trace has unexpected keys: {sorted(unknown)}")
    required = [key for key in REQUIRED_TRACE_KEYS
                if not (key == "expected" and not require_expected)]
    for key in required:
        if key not in trace:
            raise ValueError(f"trace missing required key {key!r}")
    trace_id = trace.get("trace_id")
    if trace_id is not None:
        if not isinstance(trace_id, str) or not trace_id:
            raise ValueError("trace_id must be null or a non-empty string")
        if len(trace_id) > 256:
            raise ValueError("trace_id too long")
    seed = trace.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    ticks = trace.get("clock_ticks")
    if not isinstance(ticks, list) or not ticks:
        raise ValueError("clock_ticks must be a non-empty list of integers")
    previous = None
    for value in ticks:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("clock_ticks must be integers")
        if previous is not None and value < previous:
            raise ValueError("clock_ticks must be non-decreasing")
        previous = value
    max_steps = trace.get("max_steps", 100)
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 0:
        raise ValueError("max_steps must be a non-negative integer")
    executor_script = trace.get("executor_script")
    if not isinstance(executor_script, list):
        raise ValueError("executor_script must be a list")
    for entry in executor_script:
        if not isinstance(entry, dict) or not entry:
            raise ValueError("executor_script entries must be non-empty objects")
        if set(entry) - {"result", "error"}:
            raise ValueError("executor_script entries allow only result/error")
        for key in ("result", "error"):
            if key in entry and not isinstance(entry[key], str):
                raise ValueError(f"executor_script {key} must be a string")
    verifier_script = trace.get("verifier_script")
    if not isinstance(verifier_script, list):
        raise ValueError("verifier_script must be a list")
    for entry in verifier_script:
        if isinstance(entry, bool):
            continue
        if (isinstance(entry, dict) and set(entry) == {"error"}
                and isinstance(entry["error"], str)):
            continue
        raise ValueError("verifier_script entries must be bool or {'error': str}")
    _validated_steps(trace.get("workflow"))
    if require_expected:
        expected = trace.get("expected")
        if not isinstance(expected, dict):
            raise ValueError("expected must be an object")
        for key in EXPECTED_KEYS:
            if key not in expected:
                raise ValueError(f"expected missing key {key!r}")
        if set(expected) - set(EXPECTED_KEYS):
            raise ValueError("expected has unexpected keys")


def run_trace(trace: dict) -> dict:
    """Execute one validated trace on a fresh temp log and return computed fields."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "receipts.jsonl"
        log = ReceiptLog(path)
        clock = FakeClock(list(trace["clock_ticks"]))
        rng = SeededRng(trace["seed"])
        executor = ScriptedExecutor(trace["executor_script"])
        verifier = ScriptedVerifier(trace["verifier_script"])
        engine = ReplayEngine(
            executor, log, verifier=verifier,
            max_steps=trace.get("max_steps", 100),
            clock=clock, rng=rng, trace_id=trace.get("trace_id"),
        )
        result = engine.replay(trace["workflow"])
        file_bytes = path.read_bytes() if path.exists() else b""
        if file_bytes:
            chain_ok, chain_detail = verify(path)
        else:
            chain_ok, chain_detail = True, "chain ok (0 records)"
        result_dict = result.to_dict()
        file_sha = hashlib.sha256(file_bytes).hexdigest()
        result_sha = hashlib.sha256(canonical_jcs(result_dict)).hexdigest()
        return {
            "result": result_dict,
            "receipt_hashes": list(result.receipt_hashes),
            "receipt_sha256": file_sha,
            "result_sha256": result_sha,
            "chain_ok": chain_ok,
            "chain_detail": chain_detail,
            "receipts_text": file_bytes.decode("utf-8"),
        }


def computed_expected(trace: dict) -> dict:
    computed = run_trace(trace)
    result = computed["result"]
    return {
        "ok": result["ok"],
        "steps": result["steps"],
        "succeeded": result["succeeded"],
        "failed_at": result["failed_at"],
        "receipt_hashes": computed["receipt_hashes"],
        "receipt_sha256": computed["receipt_sha256"],
        "result_sha256": computed["result_sha256"],
    }


def check_trace(path: str | Path) -> list[str]:
    """Return drift problems for one trace (empty list = pass)."""
    try:
        trace = load_trace(path)
        validate_trace(trace)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"invalid trace: {exc}"]
    try:
        computed = run_trace(trace)
    except Exception as exc:
        return [f"trace execution failed: {type(exc).__name__}: {exc}"]
    errors: list[str] = []
    if not computed["chain_ok"]:
        errors.append(f"receipt chain failed: {computed['chain_detail']}")
    result = computed["result"]
    expected = trace["expected"]
    if result.get("receipt_sha256") != computed["receipt_sha256"]:
        errors.append("result receipt_sha256 does not match receipt file bytes")
    checks = {
        "ok": result["ok"],
        "steps": result["steps"],
        "succeeded": result["succeeded"],
        "failed_at": result["failed_at"],
        "receipt_hashes": computed["receipt_hashes"],
        "receipt_sha256": computed["receipt_sha256"],
        "result_sha256": computed["result_sha256"],
    }
    for key, value in checks.items():
        if expected.get(key) != value:
            errors.append(f"{key} drift: expected {expected.get(key)!r}, got {value!r}")
    return errors


def update_trace(path: str | Path) -> dict:
    """Explicitly recompute and rewrite one trace's expected block."""
    trace = load_trace(path)
    validate_trace(trace, require_expected=False)
    trace["expected"] = computed_expected(trace)
    Path(path).write_text(
        json.dumps(trace, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return trace


def default_traces_dir() -> Path:
    local = Path.cwd() / "tests" / "golden" / "traces"
    if local.is_dir():
        return local
    return Path(__file__).resolve().parents[2] / "tests" / "golden" / "traces"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    update = "--update" in args
    paths = [Path(arg) for arg in args if arg != "--update"]
    if not paths:
        paths = sorted(default_traces_dir().glob("*.json"))
    if not paths:
        print("no traces found", file=sys.stderr)
        return 1
    failures = 0
    for path in paths:
        if update:
            update_trace(path)
            print(f"updated {path}")
            continue
        errors = check_trace(path)
        if errors:
            failures += 1
            print(f"FAIL {path}: " + "; ".join(errors))
        else:
            print(f"ok {path}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
