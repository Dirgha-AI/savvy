"""Live capture and screen-read backend for the Python stdio MCP server.

``SAVVY_MODE`` governs read/capture behavior fail-closed:
- ``dry-run`` (default): handled by :mod:`savvy.mcp_server` with no OS I/O.
- ``live``: captures real PNG via :mod:`savvy.drivers.screen`, probes live
  accessibility via :mod:`savvy.a11y_live`, stores PNG artifacts on disk,
  returns MCP ``text`` + ``image`` content blocks, and appends an Ed25519-signed
  :class:`~savvy.receipt_v1.ReceiptLogV1` record for every capture or refusal
  (hashes and metadata only, never raw pixels or secrets). Fails closed with
  ``code="capture_unavailable"`` and ``isError=True`` when no backend works.
- ``disabled`` or unrecognized values: fail closed with ``capture_unavailable``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .a11y_live import LiveA11y, LiveA11yError
from .drivers import screen as screen_driver
from .drivers.screen_win import CaptureError
from .receipt_v1 import Ed25519Signer, ReceiptLogV1

MODE_ENV = "SAVVY_MODE"
STATE_DIR_ENV = "SAVVY_MCP_STATE_DIR"
MAX_INLINE_BYTES_ENV = "SAVVY_MCP_MAX_INLINE_IMAGE_BYTES"
VALID_MODES = ("disabled", "dry-run", "live")
DEFAULT_MAX_INLINE_IMAGE_BYTES = 4 * 1024 * 1024
LIVE_A11Y_TIMEOUT_S = 5.0
LIVE_CAPTURE_TIMEOUT_S = 15.0
OCR_TIMEOUT_S = 10.0
OCR_MAX_CHARS = 4096
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class LiveCaptureError(RuntimeError):
    """Typed fail-closed error for live MCP capture/observation."""

    def __init__(self, message: str, *, code: str = "capture_unavailable") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LiveToolReply:
    """Structured MCP ``tools/call`` outcome from live mode."""

    content: list[dict[str, Any]]
    is_error: bool = False


def resolve_mcp_mode(explicit: str | None = None,
                     env: Mapping[str, str] | None = None) -> str:
    """Resolve effective MCP mode; raise :class:`LiveCaptureError` if invalid."""
    raw = (str(explicit) if explicit is not None
           else str((os.environ if env is None else env).get(MODE_ENV, ""))).strip().lower()
    if not raw:
        return "dry-run"
    if raw not in VALID_MODES:
        raise LiveCaptureError(f"{MODE_ENV} must be one of {VALID_MODES}, got {raw!r}")
    return raw


def default_state_dir(explicit: str | Path | None = None,
                      env: Mapping[str, str] | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    configured = str((os.environ if env is None else env).get(STATE_DIR_ENV, "")).strip()
    return Path(configured) if configured else Path.home() / ".savvy" / "mcp-live"


def _max_inline_bytes(env: Mapping[str, str] | None = None) -> int:
    raw = str((os.environ if env is None else env).get(MAX_INLINE_BYTES_ENV, "")).strip()
    if not raw:
        return DEFAULT_MAX_INLINE_IMAGE_BYTES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_MAX_INLINE_IMAGE_BYTES


def _load_or_create_signer(state_dir: Path) -> tuple[Ed25519Signer, Path]:
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    key_path = state_dir / "mcp-receipt.key"
    pub_path = state_dir / "mcp-receipt.pub"
    if key_path.exists():
        seed = key_path.read_bytes()
        if len(seed) != 32:
            raise LiveCaptureError(f"corrupt MCP receipt key at {key_path}: expected 32 bytes")
    else:
        seed = os.urandom(32)
        try:
            fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            seed = key_path.read_bytes()
        else:
            try:
                os.write(fd, seed)
            finally:
                os.close(fd)
    signer = Ed25519Signer(seed)
    pub_hex = signer.public_key.hex()
    if not pub_path.exists() or pub_path.read_text(encoding="utf-8").strip() != pub_hex:
        pub_path.write_text(pub_hex + "\n", encoding="utf-8")
    return signer, pub_path


def _append_signed_receipt(state_dir: Path, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        signer, pub_path = _load_or_create_signer(state_dir)
        receipts_path = state_dir / "receipts.v1.jsonl"
        rec = ReceiptLogV1(receipts_path, signer).append(kind, payload)
    except LiveCaptureError:
        raise
    except Exception as exc:
        raise LiveCaptureError(f"signed receipt log unavailable: {type(exc).__name__}: {exc}") from None
    return {
        "receipt_hash": rec["hash"],
        "receipt_seq": rec["seq"],
        "receipt_key_id": rec["sig"]["key_id"],
        "receipt_sig_alg": rec["sig"]["alg"],
        "receipt_path": str(receipts_path),
        "receipt_public_key_path": str(pub_path),
    }


def capture_live_png_bytes(*, timeout: float = LIVE_CAPTURE_TIMEOUT_S) -> tuple[bytes, dict[str, Any]]:
    """Capture a lossless full-screen PNG via the real OS screen driver."""
    try:
        result = screen_driver.capture_with(gate=False, capture_form="model-form", timeout=timeout)
    except CaptureError as exc:
        raise LiveCaptureError(str(exc)) from None
    png = result.png
    if not isinstance(png, (bytes, bytearray)) or not bytes(png).startswith(_PNG_SIGNATURE):
        raise LiveCaptureError("screen driver returned no valid PNG payload")
    png_bytes = bytes(png)
    if result.png_width <= 0 or result.png_height <= 0:
        raise LiveCaptureError(f"invalid captured PNG dimensions {result.png_width}x{result.png_height}")
    return png_bytes, {
        "platform": result.platform,
        "capture_tool": result.tool,
        "media_type": "image/png",
        "width": int(result.png_width),
        "height": int(result.png_height),
        "artifact_sha256": hashlib.sha256(png_bytes).hexdigest(),
        "artifact_size": len(png_bytes),
        "distinct_values": len(set(result.frame)),
    }


def _store_png_artifact(state_dir: Path, png_bytes: bytes, sha256_hex: str) -> Path:
    artifacts_dir = state_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    path = artifacts_dir / f"capture-{sha256_hex[:16]}.png"
    tmp = artifacts_dir / f".capture-{sha256_hex[:16]}.{os.getpid()}.tmp"
    tmp.write_bytes(png_bytes)
    os.replace(tmp, path)
    return path


def _try_ocr(artifact_path: Path) -> dict[str, Any]:
    binary = shutil.which("tesseract")
    if not binary:
        return {"available": False}
    try:
        proc = subprocess.run(
            [binary, str(artifact_path), "stdout", "--psm", "6"],
            capture_output=True, text=True, timeout=OCR_TIMEOUT_S, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "error": f"tesseract failed: {type(exc).__name__}"}
    if proc.returncode != 0:
        return {"available": False, "error": f"tesseract exited {proc.returncode}"}
    text = proc.stdout.strip()
    return {
        "available": True,
        "tool": "tesseract",
        "text": text[:OCR_MAX_CHARS],
        "truncated": len(text) > OCR_MAX_CHARS,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _fail_reply(state_dir: Path, *, kind: str, tool_name: str, scope: str,
                code: str, error: str, mode: str = "live",
                extra: dict[str, Any] | None = None) -> LiveToolReply:
    receipt_info: dict[str, Any] = {}
    try:
        receipt_info = _append_signed_receipt(state_dir, kind, {
            "tool_name": tool_name, "mode": mode, "scope": scope,
            "code": code, "reason": error[:500],
        })
    except LiveCaptureError:
        receipt_info = {}
    body: dict[str, Any] = {
        "code": code, "error": error, "mode": mode, "scope": scope, "tool_name": tool_name,
    }
    if extra:
        body.update(extra)
    body.update(receipt_info)
    return LiveToolReply(content=[{"type": "text", "text": _compact(body)}], is_error=True)


def handle_live_screenshot(scope: str, *, state_dir: str | Path | None = None,
                           env: Mapping[str, str] | None = None) -> LiveToolReply:
    """Execute ``savvy_screenshot`` in ``SAVVY_MODE=live`` with signed receipt."""
    root = default_state_dir(state_dir, env=env)
    if scope == "browser":
        from . import mcp_browser
        return mcp_browser.handle_live_browser_screenshot(root, env=env)
    if scope != "screen":
        return _fail_reply(
            root, kind="mcp.capture_failed", tool_name="savvy_screenshot", scope=scope,
            code="capture_unavailable",
            error=f"live capture in stdio MCP core supports scope='screen', not {scope!r}",
        )
    try:
        png_bytes, meta = capture_live_png_bytes()
        artifact_path = _store_png_artifact(root, png_bytes, meta["artifact_sha256"])
        receipt_payload = {
            "tool_name": "savvy_screenshot", "mode": "live", "scope": scope,
            **meta, "artifact_path": str(artifact_path),
        }
        receipt_info = _append_signed_receipt(root, "mcp.capture", receipt_payload)
    except LiveCaptureError as exc:
        return _fail_reply(
            root, kind="mcp.capture_failed", tool_name="savvy_screenshot",
            scope=scope, code=exc.code, error=str(exc),
        )
    inline = len(png_bytes) <= _max_inline_bytes(env)
    body = {**receipt_payload, **receipt_info, "image_inline": inline}
    content: list[dict[str, Any]] = [{"type": "text", "text": _compact(body)}]
    if inline:
        content.append({
            "type": "image",
            "data": base64.b64encode(png_bytes).decode("ascii"),
            "mimeType": "image/png",
        })
    return LiveToolReply(content=content, is_error=False)


def handle_live_read_screen(tool_name: str, scope: str, *,
                            state_dir: str | Path | None = None,
                            env: Mapping[str, str] | None = None) -> LiveToolReply:
    """Execute ``savvy_read_screen`` or ``savvy_observe`` in ``SAVVY_MODE=live``."""
    root = default_state_dir(state_dir, env=env)
    kind_base = "mcp.observe" if tool_name == "savvy_observe" else "mcp.read_screen"
    if scope == "browser":
        from . import mcp_browser
        return mcp_browser.handle_live_browser_read(tool_name, root, env=env)
    if scope != "screen":
        return _fail_reply(
            root, kind=f"{kind_base}_failed", tool_name=tool_name, scope=scope,
            code="capture_unavailable",
            error=f"live screen read in stdio MCP core supports scope='screen', not {scope!r}",
        )
    a11y_data, a11y_error = None, None
    try:
        a11y_data = {"available": True, **LiveA11y(
            require_live=False, timeout=LIVE_A11Y_TIMEOUT_S, env=env
        ).summary(include_sample=True)}
    except (LiveA11yError, Exception) as exc:
        a11y_error = str(exc)

    capture_data, capture_error = None, None
    ocr_data: dict[str, Any] = {"available": False}
    try:
        png_bytes, meta = capture_live_png_bytes()
        artifact_path = _store_png_artifact(root, png_bytes, meta["artifact_sha256"])
        capture_data = {"available": True, **meta, "artifact_path": str(artifact_path)}
        ocr_data = _try_ocr(artifact_path)
    except LiveCaptureError as exc:
        capture_error = str(exc)

    a11y_has_elements = a11y_data is not None and int(a11y_data.get("elements", 0)) > 0
    if capture_data is None and not a11y_has_elements:
        if a11y_data is not None and a11y_error is None:
            a11y_error = f"{a11y_data.get('source', 'a11y')} returned 0 elements with no display capture"
        return _fail_reply(
            root, kind=f"{kind_base}_failed", tool_name=tool_name, scope=scope,
            code="capture_unavailable",
            error=f"no live screen backend succeeded (a11y: {a11y_error}; capture: {capture_error})",
            extra={"a11y_error": a11y_error, "capture_error": capture_error},
        )

    receipt_payload: dict[str, Any] = {
        "tool_name": tool_name, "mode": "live", "scope": scope,
        "a11y_available": a11y_data is not None,
        "capture_available": capture_data is not None,
        "ocr_available": bool(ocr_data.get("available")),
    }
    if a11y_data is not None:
        receipt_payload.update({
            "a11y_source": a11y_data["source"],
            "a11y_elements": a11y_data["elements"],
            "a11y_digest": a11y_data["digest"],
        })
    if capture_data is not None:
        for k in ("platform", "capture_tool", "width", "height",
                  "artifact_sha256", "artifact_size", "artifact_path"):
            receipt_payload[k] = capture_data[k]
    if ocr_data.get("available"):
        receipt_payload["ocr_sha256"] = ocr_data["sha256"]
    try:
        receipt_info = _append_signed_receipt(root, kind_base, receipt_payload)
    except LiveCaptureError as exc:
        return _fail_reply(
            root, kind=f"{kind_base}_failed", tool_name=tool_name,
            scope=scope, code=exc.code, error=str(exc),
        )
    body = {
        "tool_name": tool_name, "mode": "live", "scope": scope,
        "a11y": a11y_data if a11y_data is not None else {"available": False, "error": a11y_error},
        "capture": capture_data if capture_data is not None else {"available": False, "error": capture_error},
        "ocr": ocr_data,
        **receipt_info,
    }
    return LiveToolReply(content=[{"type": "text", "text": _compact(body)}], is_error=False)
