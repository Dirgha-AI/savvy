# Model profiles and serving

Savvy keeps model metadata in one place (`src/savvy/model_profiles.py`): the
coordinate space, prompt template, context length, licence and serving routes
for each supported native VLM family. Profiles are static metadata — no
network, no model import — and unknown model ids resolve to the `generic`
profile.

## 1. Profiles

| Id | Family | Coordinates | Prompt | Context | Licence | Serving |
|---|---|---|---|---|---:|---|
| `ui-tars-1.5-7b` | `ui-tars` | 0-1000 | `computer_use` | 32,768 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible, HF endpoint |
| `qwen3-vl-4b` | `qwen3-vl` | 0-1000 | `computer_use` | 262,144 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible |
| `qwen2.5-vl-7b` | `qwen2.5-vl` | absolute pixels | `computer_use` | 32,768 | Apache-2.0 | vLLM, llama.cpp, OpenAI-compatible |
| `fara1.5-9b` | `fara` | 0-1000 | `computer_use` | 262,144 | MIT | vLLM, OpenAI-compatible |
| `generic` | `qwen3-vl` | 0-1000 | `computer_use` | — | operator-supplied | OpenAI-compatible |

Sources (checked 2026-12-27): the UI-TARS-1.5-7B model card and UI-TARS paper
arXiv:2501.12326 section 4.1 (32k sequence length example; the HF endpoint
recipe configures 65,536 input tokens); the Qwen3-VL-4B-Instruct model card
(native 256K context, expandable to 1M); the Qwen2.5-VL-7B-Instruct model card
(`config.json` context 32,768; absolute-pixel coordinates); the Fara1.5-9B
model card (MIT, 262,144-token context, `<tool_call>` `computer_use` JSON).

```bash
savvy models list
savvy models show ui-tars-1.5-7b --json
savvy models show UI-TARS-1.5-7B --json   # resolves to ui-tars-1.5-7b
```

## 2. Serving recipes

Savvy core never downloads or loads a model. Serve the model with any
OpenAI-compatible chat-completions server and point `savvy run --base-url` at
it; the base URL includes the version prefix the server expects.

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
