# Persistent user memory (`savvy.persistent_memory`, `savvy memory`)

A `0600` JSONL store that keeps user notes across sessions, hash-chained and
tombstoned.

- Every line is a record: `note`, `update` or `tombstone`, carrying `prev`
  (the previous line's hash, `GENESIS` for the first) and its own `hash`
  (SHA-256 of the canonical JSON without `hash`). Note and update records
  also carry `text_sha256`.
- `remember(text, tags=(), note_id=None)` appends a note and returns it;
  empty text and text `savvy.privacy.contains_sensitive` would redact are
  refused. `update(note_id, text=, tags=)` supersedes a live note.
- `forget(note_id, reason=)` appends a tombstone: the note leaves the active
  set and `recall`/`notes`/`get` never return it, while the record keeps the
  note id, reason, time and the SHA-256 of the text — never the text itself.
  `tombstones()` lists them.
- `recall(query=None, tag=, limit=)` does keyword scoring over live notes
  (newest first without a query); `notes()` lists live notes; `verify()`
  re-checks the chain.
- `max_notes` auto-prunes the oldest live notes with tombstones
  (`reason="capacity"`).
- Fail closed: a broken chain, mismatched hash, forged text digest, duplicate
  note id, or a tombstone/update for an unknown note raises
  `MemoryIntegrityError` on load and makes `verify_store(path)` return
  `(False, reason)`.

```bash
savvy memory remember "Prefers dark mode" --tag ui --json
savvy memory recall dark --limit 5 --json
savvy memory forget n0001 --reason user_request
savvy memory list
savvy memory verify --json
```

The store path is `--file`, else `$SAVVY_MEMORY_FILE`, else
`$SAVVY_HOME/memory.jsonl` (`~/.savvy/memory.jsonl`).

Tests: `tests/test_persistent_memory.py`.
