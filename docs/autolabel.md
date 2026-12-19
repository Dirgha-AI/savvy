# Auto-labelled desktop grounding

`scripts/autolabel_desktop.py` turns one UIA tree plus one screenshot into click-grounding
SFT rows. No model and no hand labelling are involved.

```bash
python scripts/autolabel_desktop.py --out-dir /tmp/autolabel --window Notepad [--dry-run]
python scripts/autolabel_desktop.py --out-dir /tmp/autolabel --dump-file dump.json --width 1366 --height 768
```

It writes `<out>/rows.jsonl`, `<out>/screenshot.png` (live capture only) and
`<out>/manifest.json` (provenance and row count). `--dry-run` prints counts and planned
paths and writes nothing. `--dump-file` labels a saved UIA dump offline (no screen, no
PowerShell) and requires `--width` and `--height`.

## Row format

The format is identical to `modal/train_grounder.py`:

```json
{"messages":[{"role":"user","content":"<image>Click on the Save button. Answer with the click point."},
             {"role":"assistant","content":"0.512,0.083"}],"images":["/path/to/screenshot.png"]}
```

The instruction is article-less on purpose (the template already supplies "the"), so
`noun_phrase()` returns `Save button` and `describe()` returns the spoken "the Save
button". `ROLE_NOUN` maps UIA `ControlType` to a noun (Button, Edit → text field,
MenuItem, TabItem, CheckBox, RadioButton, ComboBox → dropdown, ListItem, Hyperlink →
link, TreeItem). Kept controls are enabled, on-screen, named, have bounds larger than
4 px and a centre in `[0, 1]`. Duplicates by (name, centre) are dropped; rows are sorted
by name, y, x and role, so the same dump always produces the same rows.

## Coordinates and window scoping

The PNG is the whole virtual screen (`SystemInformation.VirtualScreen`, all monitors,
DPI-aware capture). UIA bounds are virtual-screen coordinates, so the tree is shifted by
`(-left, -top)` before normalizing by the captured width and height. With
`--window <substr>`, the desktop dump first proves the window exists (a miss fails and
lists what is there), then a walk rooted at that window supplies only its own subtree: a
flat dump has no parent links, so overlapping background windows must never leak labels.
`--dump-file` cannot re-walk and uses rectangle containment instead.

Host caveat: some Win32/WinForms applications surface every control as role `Pane`.
Notepad exposes only Window, editor Pane and status Pane (so it honestly yields zero
rows); Calculator exposes Buttons.

## Privacy and use

A screenshot is the user's whole desktop: keep it local, never commit it, and review it
before sharing. Any `--out-dir` inside the repository tree is refused. Append `rows.jsonl`
to the grounding mix used by `modal/train_grounder.py`; `images` holds the absolute PNG
path, so move the PNG together with its rows. Use one `--out-dir` per capture.
