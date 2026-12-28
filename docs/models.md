# Model profiles and serving

Savvy keeps model metadata in one place (`src/savvy/model_profiles.py`): the
coordinate space, prompt template, context length, licence and serving routes
for each supported native VLM family. Profiles are static metadata — no
network, no model import — and unknown model ids resolve to the `generic`
profile.

## 1. Profiles

| Id | Family | Coordinates | Prompt | Context | Licence | Serving |
|---|---|---|---|---|---:|---|
| `indeed-ui-8b` | `qwen3-vl` | 0-1000 | `computer_use` | — | not declared | vLLM, OpenAI-compatible |
| `ui-tars-1.5-7b` | `ui-tars` | 0-1000 | `computer_use` | 32,768 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible, HF endpoint |
| `ui-tars-2b-sft` | `ui-tars` | 0-1000 | `computer_use` | 32,768 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible, HF endpoint |
| `ui-tars-7b-dpo` | `ui-tars` | 0-1000 | `computer_use` | 32,768 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible, HF endpoint |
| `ui-tars-72b-dpo` | `ui-tars` | 0-1000 | `computer_use` | 32,768 | Apache-2.0 | vLLM, OpenAI-compatible, HF endpoint |
| `doubao-1.5-ui-tars` | `ui-tars` | 0-1000 | `computer_use` | — | proprietary (VolcEngine Ark) | VolcEngine Ark, OpenAI-compatible |
| `qwen3-vl-4b` | `qwen3-vl` | 0-1000 | `computer_use` | 262,144 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible |
| `qwen2.5-vl-7b` | `qwen2.5-vl` | absolute pixels | `computer_use` | 32,768 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible |
| `fara1.5-9b` | `fara` | 0-1000 | `computer_use` | 262,144 | MIT | vLLM, OpenAI-compatible |
| `generic` | `qwen3-vl` | 0-1000 | `computer_use` | — | operator-supplied | OpenAI-compatible |

Sources (checked 2026-12-27): the UI-TARS-1.5-7B, UI-TARS-2B-SFT,
UI-TARS-7B-DPO and UI-TARS-72B-DPO model cards (Apache-2.0, Qwen2-VL
backbone, same action space; the 2B/7B/72B cards do not state a context
length, so the UI-TARS paper arXiv:2501.12326 section 4.1 32k sequence-length
example is used; the HF endpoint recipe configures 65,536 input tokens); the
UI-TARS Desktop quick start for the hosted Doubao-1.5-UI-TARS Ark endpoint
(`https://ark.cn-beijing.volces.com/api/v3`, model `doubao-1.5-ui-tars-250328`);
the Qwen3-VL-4B-Instruct model card (native 256K context, expandable to 1M);
the Qwen2.5-VL-7B-Instruct model card (`config.json` context 32,768;
absolute-pixel coordinates); the Fara1.5-9B model card (MIT, 262,144-token
context, `<tool_call>` `computer_use` JSON); the ModelScope card for
Indeed-UI-8B (`IntellgenceIndeed/Indeed-UI-8B`, Qwen3-VL-8B backbone, 0-1000
`point_2d` JSON; the card declares no licence and no context length, and the
Hugging Face copy is unavailable). UI-TARS-2 weights are not open,
so `ui-tars-2` resolves to `generic` rather than silently to the 1.5-7B
profile; Seed-1.5-VL/1.6 are closed hosted models with no public profile.

```bash
savvy models list
savvy models show ui-tars-1.5-7b --json
savvy models show UI-TARS-1.5-7B --json   # resolves to ui-tars-1.5-7b
savvy models serve ui-tars-1.5-7b --json  # serving recipe (default runtime)
savvy models serve ui-tars-1.5-7b --runtime llama.cpp
savvy models serve doubao-1.5-ui-tars --json
savvy models default --json               # default grounder + env override
```

### Default 8B profile and laptop fallback

`default_profile()` (`DEFAULT_PROFILE_ID = "indeed-ui-8b"`) is the default 8B
grounder, paired with adaptive two-pass zoom (`--zoom`, section 5). On the
ScreenSpot-Pro 300-item slice it scores **70.33%** two-pass and 62.00%
one-shot (4 MP, native prompt, greedy, official point-in-bbox judge).
`laptop_fallback_profile()` (`LAPTOP_FALLBACK_PROFILE_ID = "qwen3-vl-4b"`) is
the 4B fallback for laptops and CPU-only machines: the Savvy 4B SFT fine-tune
scores 64.33% two-pass and 53.33% one-shot on the same slice and runs on
llama.cpp.

Serving recommendation for the default 8B profile (vLLM 0.35+, Qwen3-VL
architecture, BF16 weights ~17.6 GB):

```bash
modelscope download --model IntellgenceIndeed/Indeed-UI-8B --local_dir indeed-ui-8b
vllm serve ./indeed-ui-8b --served-model-name indeed-ui-8b \
  --max-model-len 16384 --limit-mm-per-prompt '{"image":1}' \
  --gpu-memory-utilization 0.85 --dtype bfloat16

savvy run --instruction "Click Save" --base-url http://127.0.0.1:8000/v1 \
  --model indeed-ui-8b --frame /tmp/shot.png --zoom
```

`--max-model-len 8192` is enough for single-shot grounding; 16384 covers the
multi-step loop. Indeed-UI-8B is a grounding model (it returns a point, not a
JSON action), so a multi-step JSON-action harness needs an output adapter.
The ModelScope card declares no licence; confirm terms before redistribution.

### Swapping the grounder model

The grounder is configuration, not code: `savvy run` and `savvy parse --native`
resolve the model in this order (highest first):

1. `--model <id>` on the command line;
2. the `SAVVY_GROUNDER_MODEL` environment variable;
3. the default, `indeed-ui-8b`.

Sentinels resolve to the two supported profiles: `default` / `8b` /
`indeed-ui-8b` select Indeed-UI-8B (the 8B default); `laptop` /
`laptop-fallback` / `fallback` / `4b` / `qwen3-vl-4b` select Qwen3-VL-4B (the
4B laptop/CPU fallback). Any other id is passed through unchanged so an
operator can point at a custom OpenAI-compatible model; unknown ids resolve to
the `generic` profile for coordinate and prompt handling.

```bash
# Default: Indeed-UI-8B
savvy run --instruction "Click Save" --base-url http://127.0.0.1:8000/v1

# Laptop fallback: Qwen3-VL-4B via llama.cpp
SAVVY_GROUNDER_MODEL=laptop-fallback \
  savvy run --instruction "Click Save" --base-url http://127.0.0.1:8080/v1

# Explicit override for one run
savvy run --instruction "Click Save" --base-url http://127.0.0.1:8000/v1 \
  --model ui-tars-1.5-7b

# Inspect the resolved model and its source (cli | env | default)
savvy models default --json
```

`SavvyConfig.grounder_model` (from `SAVVY_GROUNDER_MODEL`) exposes the same
setting to library and daemon callers; `redacted_repr()` prints the resolved
model id. `resolve_grounder_model(value, env)` and
`grounder_model_source(value, env)` are the pure helpers.

## 2. Serving recipes

Savvy core never downloads or loads a model. Serve the model with any
OpenAI-compatible chat-completions server and point `savvy run --base-url` at
it; the base URL includes the version prefix the server expects.

`savvy models serve <model> [--runtime <runtime>] [--json]` prints the static
recipe for one profile: the command template, environment variables, endpoint
and notes. Runtimes are `vllm`, `llama.cpp`, `openai-compatible`,
`hf-endpoint` and `volcengine-ark`; a runtime the profile does not list is a
usage error (exit 2), never a guess. The recipe is a template — Savvy does not
run it.

### vLLM

```bash
vllm serve <hf-model-id> \
  --served-model-name ui-tars-1.5-7b \
  --max-model-len 32768 \
  --limit-mm-per-prompt image=5
```

`<hf-model-id>` is the model repository id from the profile's model card.

```bash
savvy run --instruction "Open the settings page" \
  --base-url http://127.0.0.1:8000/v1 --model ui-tars-1.5-7b
```

### llama.cpp (local / air-gapped)

```bash
llama-server -m ui-tars-1.5-7b-Q4_K_M.gguf --mmproj mmproj.gguf \
  --host 127.0.0.1 --port 8080 --ctx-size 32768
```

```bash
savvy run --instruction "Open the settings page" \
  --base-url http://127.0.0.1:8080/v1 --model ui-tars-1.5-7b
```

### Hosted inference endpoint

The UI-TARS-1.5-7B deployment guide recommends an L40S 48G (or L4 / A100),
`Max Input Length 65536`, `Max Batch Prefill Tokens 65536`, `CUDA_GRAPHS=0`
and `PAYLOAD_LIMIT=8000000` for large screenshots. Point `--base-url` at the
endpoint URL and set the key in an environment variable named by
`--api-key-env` (default `SAVVY_API_KEY`); the key is never printed.

### Local-only posture

`savvy local --planner vllm:ui-tars-1.5-7b --local-only` classifies the
planner hop as on-device; `openai-compatible` is treated as cloud until a
loopback URL is proven elsewhere. `savvy run` itself is dry-run only and makes
no network call unless `--base-url` is passed.

## 3. Coordinate conventions

- **0-1000 relative** (`ui-tars`, `qwen3-vl`, `fara`, `generic`): values in
  `[0, 1]` are accepted as already normalized; a 4-number box uses its centre.
- **Absolute pixels** (`qwen2.5-vl`): the parser needs the model input frame
  size (`width`, `height`); out-of-frame values are rejected. The loop passes
  the observation size automatically.

## 4. Adding a profile

Add one `ModelProfile` entry to `PROFILES` in `src/savvy/model_profiles.py`
and, when the id is not already matched by a family alias, one alias pair in
`_ALIASES`. Keep `context_tokens` and `licence` sourced from the model card or
paper; leave `None` when not verified. Tests live in
`tests/test_model_profiles.py`.

## 5. Adaptive two-pass zoom and click verifier

`src/savvy/adaptive_zoom.py` wraps a native grounder with a second pass on a
zoomed crop and a pre-dispatch click verifier. It is opt-in:

```bash
savvy run --instruction "Click Save" --base-url http://127.0.0.1:8000/v1 \
  --model indeed-ui-8b --frame /tmp/shot.png --zoom
```

- **Adaptive trigger.** The zoom-4 crop (same documented crop rule as the
  ScreenSpot-Pro ladder: `round_to(W/4, 32)` x `round_to(H/4, 32)` source
  pixels, shifted to stay inside the frame, upscaled to the 4 MP budget) runs
  only when the screen is high-resolution (`width * height >= 1920*1080`), the
  resolved target element is small (`<= 64*64` px), or the first pass is
  unparsed or low-confidence (`< 0.6`). `ZoomPolicy` changes the thresholds.
- **Click verifier.** On write, spend and destructive actions a red marker is
  drawn at the candidate point on the crop (or on the full frame when no crop
  was triggered) and the model is asked a strict yes/no question. Only a
  literal yes accepts; no or an unparseable reply fails closed.
- **Fail closed.** If pass 1 and pass 2 disagree by more than
  `agree_tolerance` (default 0.05 normalized inf-norm) on a risky action, the
  loop stops with `needs_approval` and asks the user instead of clicking.
  Read actions keep the measured fallback: pass 2 if it parses, else pass 1.
- **Receipts.** Every zoom decision appends a `native.zoom` receipt (trigger
  reason, pass-1/pass-2 points, crop box, agreement, verifier verdict) and the
  step trace carries the same record under `zoom`.
- **Image ops.** Core stays stdlib-only: cropping and marker drawing go
  through the injected `ImageOps`; `PillowImageOps` is the optional Pillow
  implementation (imported lazily).
