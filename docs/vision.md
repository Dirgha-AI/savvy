# Optional vision-only screen parsing

P-06 adds screenshot parsing and set-of-marks for the embedding/native VLM
path. It does **not** bundle an OCR engine, icon detector, or model, replace the
existing `Observer`, or enable itself when a model-server CLI flag is supplied.
No network, font, model, or OCR binary is invoked implicitly.

## Inject the capability

```python
from savvy import VisionObserver
from savvy.vision import PillowVisionRenderer

# icon_engine.detect(frame_bytes) -> [{"label": str, "bounds": [l,t,r,b], ...}]
# ocr_reader.read(frame_bytes)  -> [{"text": str, "bounds": [l,t,r,b], ...}]
# Bounds are inclusive logical screen pixels; confidence is optional, [0, 1].
observer = VisionObserver(
    native_observer,                 # observe() -> Observation, or
                                     # a ScreenFrame capture() object instead
    icons=icon_engine,
    ocr=ocr_reader,
    image_plug=PillowVisionRenderer(),  # requires provisioned Pillow
)
# The constructor is explicit: no config file, model CLI flag, or registry
# object loads or selects icon_engine/ocr_reader automatically.
```

Pass `observer` as the `observer=` argument of the embedding's `NativeLoop`.
This explicit wrapper is the activation and deactivation mechanism. Ordinary
`Observer`, vision streams, and other callers remain unchanged. A perception
stream explicitly supplied to `NativeLoop` follows that stream's existing path;
it is not retrofitted with screenshot parsing by this adapter.

`PillowVisionRenderer` imports Pillow only inside its marking method. Pillow was
not available in the supplied hermetic environment, so drawing there is not
claimed tested by the standard-library fake image plug. The renderer contract
requires a lossless PNG at the source image's dimensions. Analogous icon and
OCR engines are external, provisioned adapters; typical vendor-specific engine
outputs (quadrilaterals, relative offsets, additional fields) need adapters
returning the records above. Invalid, unavailable, and `None` outputs fail
closed instead of becoming reliable empty-screen observations.

## What parse and fusion do

`ScreenParser` validates each detection; coordinates must fit the supplied box
space and safe integer bounds. Partial/offscreen and degenerate boxes are
dropped. Input candidates are sorted by geometry/text/source before numbering.
`e1`, `e2`, ... are parse-local, not stable identities. Cross-source boxes at
IoU >= 0.5 deduplicate in the existing single-pass manner. This is a geometry
heuristic, not semantic proof: nested boxes may intentionally remain separate.
Frame digest, element count, dropped count, and optionally supplied per-engine
timing costs are retained separately. These engine timing records are not
end-to-end latency measurements.

The old `x,y: text` caption parser is available only as an explicit bounded
compatibility hook (64 lines / 4,096 characters), and does not replace OCR in
vision-only mode. Its old 0.90 prior is for deduplication, not calibrated OCR
accuracy or click-grounding confidence. Enablement still requires a real
vision engine; the hook is not a missing-engine fallback.

A logical screen rectangle may have nonzero origin: `ScreenParser.parse(...,
screen_origin=(x, y))` declares the coordinate origin for the legacy hook.
`VisionObserver` deliberately rejects mismatches between image size and its
action coordinate dimensions rather than silently rescaling. Cropping, HiDPI,
and multimonitor offsets require an adapter that maps *both* incoming
coordinates and model/action coordinates. No DPI conversion is guessed.

## What reaches a model and what can act

`SetOfMarks` uses a fixed seed for deterministic, unnumbered separator lines
and caps a generation at the policy defaults of 200 candidates, 50 displayed.
Each ID is painted on the image and printed beside an inclusive rectangle.
Prompt/image/element IDs/derivations share the original frame SHA-256; the
annotated PNG has its own SHA-256. A digest mismatch, non-PNG byte sequence,
or dimension change aborts the observation. OCR labels are escaped/bounded,
and recognized screen text is untrusted content, not an instruction.

The native loop sends the annotated frame through the existing configured
image transport, carrying the same element IDs in that step's prompt and
history. This is not a new permission to send to an unseen destination: the
caller chooses its model endpoint and disclosure policy. Receipts/trace events
carry hashes/counts, not OCR content or annotated pixels; a normal explicit
model trace can still carry the configured model input as before.
Freshness still keys on the original observation hash. No file/upload/backend
is created implicitly.

Use `click(element='e1')` (or `click('e1')`) to select a mark. The native-action
parser resolves its center and then follows the **unchanged** gate, freshness,
geometry verification, approval, mode, and receipt checks. `click(start_box=...)`
remains supported. Giving both an ID and coordinates requires the point to
fall within that rectangle. Positional points use the existing two-number
form and the model family's coordinate scale. Unknown/malformed IDs,
duplicate element references, ambiguous calls, and out-of-bounds points do not degrade to a free-coordinate click. A contained
point is not proof that detection is correct: no detector/element hit count is
reported as grounding accuracy.

The adapter returns typed `Element` rectangles (`x,y,w,h`) so geometry
verification actually bounds the selected click. The base observer's elements
are excluded unless `include_base_elements=True` is explicitly requested; in
that case the operation is not described as vision-only.

An unavailable renderer/engine reaches the native loop's existing
`observe_failed` handling and does not call the model or dispatch an action.
This is a snapshot-native-loop integration, not a certification of a new
high-frequency stream, measured accuracy target, pre-release registry ID, or
installation of missing OCR/icon/image runtimes. Model output quality still
requires a separately provisioned evaluation against actual detections.
