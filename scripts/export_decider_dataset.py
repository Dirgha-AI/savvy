"""Export decider training rows from Savvy receipt chains (layer 2 -> layer 3).

Reads hash-chained receipts (savvy.receipts format), keeps records whose payload
carries decision-relevant fields (judgment/risk/action kinds), writes train.jsonl
with full provenance {source_file, seq, hash}. Runs nowhere near a GPU; stdlib only.

Usage: python export_decider_dataset.py <receipts.jsonl> [...] -o decider-v1/train.jsonl
"""
import json, pathlib, sys
sys.stdout.reconfigure(encoding="utf-8")

KEEP_HINTS = ("judgment", "risk", "action", "decision", "verif")

def main(argv: list[str]) -> int:
    args = [a for a in argv[1:]]
    out = pathlib.Path("train.jsonl")
    if "-o" in args:
        out = pathlib.Path(args[args.index("-o") + 1])
        args = [a for a in args if a not in ("-o", str(out))]
    rows = []
    for name in args:
        p = pathlib.Path(name)
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            payload = rec.get("payload") or {}
            kind = str(rec.get("kind", ""))
            hay = (kind + " " + json.dumps(payload)).lower()
            if any(h in hay for h in KEEP_HINTS):
                rows.append({"payload": payload, "kind": kind,
                             "provenance": {"file": p.name, "seq": rec.get("seq"), "hash": rec.get("hash")}})
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    print(f"exported {len(rows)} rows -> {out}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
