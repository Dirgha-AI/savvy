#!/usr/bin/env python3
"""Minimal greedy VLM server for the GUI task benchmark (transformers, BF16).

Runs on the GPU box and serves one model at a time:

    python serve_vlm.py --model Qwen/Qwen3-VL-4B-Instruct --port 8000

    POST /generate {"image_b64": "...", "prompt": "...", "max_new_tokens": 96}
      -> {"text": "...", "model": "...", "latency_ms": 1234}
    GET /healthz -> {"ok": true, "model": "..."}

Greedy decoding (do_sample=False) matches the Savvy grounding eval harness.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import torch
from PIL import Image
from transformers import AutoModelForImageTextToText, AutoProcessor

_STATE: dict = {"model": None, "proc": None, "model_id": None, "lock": threading.Lock()}


def load_model(model_id: str) -> None:
    t0 = time.time()
    try:
        proc = AutoProcessor.from_pretrained(model_id)
    except TypeError:
        proc = AutoProcessor.from_pretrained(model_id)
    model = AutoModelForImageTextToText.from_pretrained(
        model_id, torch_dtype=torch.bfloat16, device_map="auto"
    )
    model.eval()
    _STATE.update({"model": model, "proc": proc, "model_id": model_id})
    print(f"loaded {model_id} in {time.time() - t0:.1f}s", flush=True)


def generate(image: Image.Image, prompt: str, max_new_tokens: int) -> str:
    proc = _STATE["proc"]
    model = _STATE["model"]
    messages = [{
        "role": "user",
        "content": [{"type": "image"}, {"type": "text", "text": prompt}],
    }]
    text = proc.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = proc(text=[text], images=[image], return_tensors="pt").to(model.device)
    with torch.inference_mode():
        out = model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False)
    return proc.decode(out[0, inputs["input_ids"].shape[1]:], skip_special_tokens=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "SavvyGuiBenchVLM/1.0"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            return self._json(200, {"ok": True, "model": _STATE["model_id"]})
        return self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/generate":
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 30_000_000:
            return self._json(400, {"error": "bad body size"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            image = Image.open(io.BytesIO(base64.b64decode(body["image_b64"]))).convert("RGB")
            prompt = str(body["prompt"])
            max_new_tokens = int(body.get("max_new_tokens", 96))
        except Exception as exc:  # noqa: BLE001
            return self._json(400, {"error": f"bad request: {exc}"})
        t0 = time.time()
        with _STATE["lock"]:
            try:
                text = generate(image, prompt, max_new_tokens)
            except Exception as exc:  # noqa: BLE001
                return self._json(500, {"error": f"generation failed: {exc}"})
        return self._json(200, {
            "text": text,
            "model": _STATE["model_id"],
            "latency_ms": round((time.time() - t0) * 1000, 1),
        })


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    load_model(args.model)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"serving {args.model} on http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
