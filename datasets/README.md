# Datasets

This directory holds the small, versioned datasets that ship with Savvy and the notes for
generating larger ones. Large image and trajectory corpora are **not** vendored here; they
are fetched by the training or evaluation job and pinned by revision in that job's receipt.

## What is here

- `risk-v0/` — a small weak-label pipeline smoke dataset: rule-derived labels for testing
  the risk classifier, export and evaluation code. It is not production training data.
- Larger training data is produced from Savvy's own receipted runs (decisions and evidence
  hashes only — no screenshots, audio, transcripts with secrets, or credentials) and from
  public upstream datasets listed in `catalogs/datasets-v2.csv` with their licences.
- Decider and grounding training scripts live under `modal/` and `scripts/`; their receipts
  live under `modal/receipts/`. The research paper and its evidence are under `paper/`.

## Rules

- Raw receipts are append-only. Exports reference each row by receipt sequence and hash so
  provenance is preserved.
- Media and credentials never enter a receipt or a dataset row; `ReceiptLog.append` rejects
  forbidden keys.
- A dataset version is promoted only with a receipt that records the dataset hash and the
  evaluation deltas it produced.
- Public datasets stay pinned by revision or content hash in the job receipt and are never
  copied into this repository.
- Check the licence of every dataset before using it; the dataset catalogs record the licence
  class for each entry.
