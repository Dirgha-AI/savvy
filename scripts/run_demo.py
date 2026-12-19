#!/usr/bin/env python
"""D3 "Prove it" demo: run a workflow, receipt it, replay it offline.

One fully offline pass, deterministic except the output path:

    planner stream -> grammar -> gate -> session -> actuator (dry-run)
    -> hash-chained receipts -> verify -> compile workflow -> replay

Every printed line is prefixed with the beat number from the demo script,
D3 "Prove it":

    [1] 0-3 s    Any workflow, recorded (stream, gate table, session, dry-run act).
    [2] 3-8 s    savvy demo receipt: JSONL written and verified, chain ok (n records).
    [3] 8-11 s   Every step, hash-chained.
    [4] 11-15 s  savvy demo replay: keep/drop, workflow: k kept, d dropped.
    [5] 15-19 s  Only executed and verified steps compile into the replay.
    [6] 19-23 s  Second run, no keys: identical output, instantly (0 model calls).
    [7] 23-28 s  savvy replay <receipts.jsonl>: chain OK, verified offline.
    [8] 28-32 s  End card: summary line (the only line --quiet prints).

Usage:
    python scripts/run_demo.py [--out DIR] [--quiet]
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.actuator import Actuator  # noqa: E402
from savvy.gate import ActuationMode, classify  # noqa: E402
from savvy.grammar import LineParser  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.receipts import ReceiptLog, compile_workflow, verify  # noqa: E402
from savvy.session import SessionMachine  # noqa: E402

# Scripted planner reply, streamed in fixed chunks through LineParser.
PLANNER_REPLY = (
    "I'll record the quarter-close workflow.\n"
    "click 120 240\n"
    "press #2\n"
    "press #9\n"
    'type "quarter close"\n'
    "All done.\n"
)
ELEMENT_IDS = {1, 2}
CHUNK = 11

# The click target the planner meant, grounded from the fused element table.
GROUNDED = Element(ref=1, source="uia", role="button", name="Close quarter",
                   bounds=(100, 200, 60, 80), enabled=True, score=1.0)
POINT = (120, 240)

# Synthetic trajectory for the replay compiler: only executed AND verified steps
# enter the workflow (DEMOS.md D3 beat 5).
EVENTS = [
    {"kind": "click", "text": "", "target": "120,240", "executed": True, "verified": True},
    {"kind": "press", "text": "#2", "target": "element", "executed": True, "verified": True},
    {"kind": "type", "text": "quarter close", "target": "", "executed": True, "verified": False},
]

# No model backend is imported by this demo, so the replay makes zero model calls.
MODEL_CALLS = 0


def _cmd_text(cmd) -> str:
    if cmd.element_id is not None:
        return f"{cmd.verb} #{cmd.element_id}"
    if cmd.coords:
        return f"{cmd.verb} {', '.join(str(c) for c in cmd.coords)}"
    return f"{cmd.verb} {' '.join(cmd.args)}".strip()


def _verify_or_exit(path: str | Path) -> str:
    """Fail closed: a chain that does not verify exits 1 with the reason."""
    ok, message = verify(path)
    if not ok:
        print(f"receipt verification failed: {message}", file=sys.stderr)
        raise SystemExit(1)
    return message


def _record_count(path: Path) -> int:
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def run_demo(out_dir: str | Path, verbose: bool = True) -> dict:
    """Run the D3 demo offline into ``out_dir``; return the summary counts."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    receipt_path = out / "receipts.jsonl"
    if receipt_path.exists():
        receipt_path.unlink()  # demo artifact: every run starts a fresh chain

    def say(beat: int, text: str) -> None:
        if verbose:
            print(f"[{beat}] {text}")

    # -- [1] Any workflow, recorded -----------------------------------------
    # 1. Stream the planner reply; lines parse as they arrive, prose is kept.
    parser = LineParser(element_ids=ELEMENT_IDS)
    commands = []
    for start in range(0, len(PLANNER_REPLY), CHUNK):
        commands.extend(parser.feed(PLANNER_REPLY[start:start + CHUNK]))
    commands.extend(parser.flush())
    refused = any(p.startswith("press #9") for p in parser.prose)
    note = " (press #9 refused: element never shown)" if refused else ""
    say(1, f"stream: {len(commands)} commands, {len(parser.prose)} prose lines{note}")

    # 2. Gate every command; the gate is total, so every row gets a decision.
    rows = []
    for cmd in commands:
        action = cmd.to_action()
        risk, decision, reason = classify(action)
        rows.append((cmd, action, risk, decision, reason))
    header = ("command", "risk", "gate", "reason")
    body = [(_cmd_text(cmd), risk.value, decision.value, reason)
            for cmd, _action, risk, decision, reason in rows]
    widths = [max(len(str(r[i])) for r in (header, *body)) for i in range(3)]
    say(1, f"gate  {header[0]:<{widths[0]}}  {header[1]:<{widths[1]}}  "
           f"{header[2]:<{widths[2]}}  {header[3]}")
    for row in body:
        say(1, f"gate  {row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  "
               f"{row[2]:<{widths[2]}}  {row[3]}")

    # 3. Session walk: idle -> notice -> consent -> listening -> planning ->
    #    acting -> verifying -> done.
    machine = SessionMachine()
    walk = [machine.state.value]
    for event in ("session.start", "notice.ack", "consent.granted", "speech.heard",
                  "plan.ready", "action.done", "verify.passed"):
        walk.append(machine.transition(event).value)
    say(1, "session " + " -> ".join(walk))

    # 4. Actuator in dry-run over a fresh receipt chain: the first click is
    #    verified against the grounded element, then planned (never dispatched).
    log = ReceiptLog(receipt_path)
    for _cmd, action, risk, decision, _reason in rows:
        log.append("intent", {"verb": action.kind, "gate": decision.value, "risk": risk.value})
    actuator = Actuator(log, mode=ActuationMode.DRY_RUN)
    first_click = next(cmd for cmd in commands if cmd.verb == "click")
    outcome = actuator.act(first_click.to_action(), element=GROUNDED, point=POINT)
    if outcome.status != "dry_run":
        print(f"expected dry_run, got {outcome.status}: {outcome.reason}", file=sys.stderr)
        raise SystemExit(1)
    verdict = outcome.verdict.reason if outcome.verdict is not None else "no verdict"
    say(1, f"actuator {_cmd_text(first_click)} -> {outcome.status} "
           f"({outcome.reason}; verdict: {verdict})")

    # -- [2] Receipt written and verified ------------------------------------
    records = _record_count(receipt_path)
    say(2, f"receipts {records} records -> {receipt_path}")
    say(2, _verify_or_exit(receipt_path))

    # -- [3] Every step, hash-chained ----------------------------------------
    say(3, "every step, hash-chained")

    # -- [4] Replay compiler -------------------------------------------------
    workflow = compile_workflow(EVENTS)
    kept = len(workflow["steps"])
    dropped = workflow["dropped_unverified"]
    say(4, f"workflow: {kept} kept, {dropped} dropped")

    # -- [5] Only executed and verified steps compile ------------------------
    say(5, "only executed and verified steps compile into the replay")

    # -- [6] Second run: no keys, no model, identical output -----------------
    replay_log = ReceiptLog(receipt_path)  # re-reads the saved chain from disk
    _verify_or_exit(replay_log.path)
    say(6, f"replay: {MODEL_CALLS} model calls, chain ok")

    # -- [7] Verify the saved chain offline ----------------------------------
    saved_records = _record_count(receipt_path)
    if saved_records != records:
        print(f"saved chain changed: {saved_records} records, expected {records}",
              file=sys.stderr)
        raise SystemExit(1)
    say(7, f"offline verify: {_verify_or_exit(receipt_path)}")

    # -- [8] End card -------------------------------------------------------
    summary = (f"summary: chain ok ({records} records) | workflow {kept} kept, "
               f"{dropped} dropped | replay {MODEL_CALLS} model calls")
    print(f"[8] {summary}")

    return {"receipts": receipt_path, "records": records, "kept": kept,
            "dropped": dropped, "chain_ok": True}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="D3 'Prove it': workflow -> hash-chained receipts -> offline replay.")
    ap.add_argument("--out", default=None,
                    help="output directory for receipts.jsonl (default: a temp dir)")
    ap.add_argument("--quiet", action="store_true",
                    help="print only the final summary line")
    args = ap.parse_args(argv)
    out_dir = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="savvy-demo-"))
    run_demo(out_dir, verbose=not args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
