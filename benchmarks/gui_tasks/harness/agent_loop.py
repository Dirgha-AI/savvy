"""3-step state-aware agent loop for the live GUI task benchmark.

The 27 Dec 2026 single-action path (``--loop single``) sent one screenshot and
a flat text history; a 4B grounder repeated no-op clicks on disabled toolbar
buttons and typed into unfocused fields. This loop adds the four pieces the
Neon review asked for:

* **3-step screenshot/action history** — the last three screens (oldest first,
  current last) plus each action's target and outcome (screen changed / NO-OP
  / blocked / repaired) are sent to the model.
* **Precondition checks** — before a ``type`` the loop checks the live DOM
  probe for a focused editable field and focuses the right field if none is
  focused (or advances to the next empty field when the focused one is
  already filled); before a ``click`` it checks whether the target control is
  disabled and refuses to waste a step on it, naming the reason.
* **No-op recovery** — after every executed action the screen is compared
  before/after; an unchanged screen marks the click a NO-OP, blocks repeats
  of the same coordinates until the screen changes, and feeds a recovery hint
  back into the next prompt.
* **On-screen target overlay** — before a write/spend/destructive step the
  live page draws an amber circle around the planned target and a
  ``CONFIRM / STOP (Esc×2)`` HUD for a short dwell; a stop signal aborts the
  action before it executes.

Every proposed action and every precondition repair click still goes through
the Lokahi gate and the hash-chained ledger.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import time
from collections import deque
from dataclasses import dataclass

from savvy.adaptive_zoom import (PillowImageOps, crop_window, inf_norm,
                                 map_crop_to_full)

from .actions import ParsedAction, parse_action
from .overlay_hud import OverlayHud, classify_action_risk
from .predicates import check as check_predicate
from .ui_probe import UiState, rect_center

STATE_SYSTEM_PROMPT = (
    "You are a GUI agent controlling a desktop app shown in a 1280x800 screenshot.\n"
    "Complete the task by replying with exactly one JSON action per turn.\n\n"
    "Actions:\n"
    '- Click: {"action": "click", "x": <0-1>, "y": <0-1>}  (normalized: x = pixel_x / 1280, y = pixel_y / 800)\n'
    '- Type:  {"action": "type", "text": "<text>"}  (types into the focused text field; the loop focuses the right field if none is focused)\n'
    '- Key:   {"action": "key", "key": "enter"}  (one of: enter, tab, escape, backspace, ctrl+a)\n'
    '- Done:  {"action": "done"}  (when the task is complete)\n\n'
    "Rules:\n"
    "- Reply with ONLY the JSON object, no prose.\n"
    "- Click the centre of the target element.\n"
    "- Check the UI state before acting: a disabled button needs a selected row first; typing needs a focused text field.\n"
    "- If the last action was a NO-OP, do not repeat it: change the state first (for example select the item) or pick another target.\n"
    "- After typing, click the submit/send/save button.\n"
    "- Images show the last screens, oldest first; the last image is the current screen.\n"
)


@dataclass
class LoopConfig:
    history_steps: int = 3
    history_images: bool = True
    preconditions: bool = True
    noop_recovery: bool = True
    overlay: bool = True
    overlay_dwell_s: float = 0.4
    noop_radius_px: float = 14.0
    screen_diff_threshold: float = 0.02
    two_pass_zoom: bool = False
    zoom: float = 4.0
    zoom_max_pixels: int = 4_194_304
    finished_verify: bool = False
    best_of_n: int = 1
    temperature: float = 0.0
    seed: int | None = 7

    def to_dict(self) -> dict:
        return {
            "history_steps": self.history_steps,
            "history_images": self.history_images,
            "preconditions": self.preconditions,
            "noop_recovery": self.noop_recovery,
            "overlay": self.overlay,
            "overlay_dwell_s": self.overlay_dwell_s,
            "noop_radius_px": self.noop_radius_px,
            "screen_diff_threshold": self.screen_diff_threshold,
            "two_pass_zoom": self.two_pass_zoom,
            "zoom": self.zoom,
            "zoom_max_pixels": self.zoom_max_pixels,
            "finished_verify": self.finished_verify,
            "best_of_n": self.best_of_n,
            "temperature": self.temperature,
            "seed": self.seed,
        }


ZOOM_PROMPT = (
    "You are refining a click target for a GUI task.\n"
    "The attached image is a {zoom:g}x zoomed crop of a {width}x{height} screenshot, "
    "centred on a proposed click.\n"
    "Task: {instruction}\n"
    "Reply with ONLY a JSON click action {{\"action\": \"click\", \"x\": <0-1>, \"y\": <0-1>}} "
    "giving the click point in normalized coordinates of THIS crop image "
    "(0,0 = top-left, 1,1 = bottom-right).\n"
)


def _data_url(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif image_bytes.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
    else:
        raise ValueError("unsupported image format (need PNG or JPEG)")
    return f"data:{mime};base64," + base64.b64encode(image_bytes).decode("ascii")


@dataclass
class HistoryEntry:
    step: int
    action: str
    x: float | None = None
    y: float | None = None
    text: str | None = None
    key: str | None = None
    target: str = ""
    outcome: str = "ok"  # ok | noop | blocked | refused | stopped | error
    screen_changed: bool = False
    note: str = ""

    def format(self) -> str:
        if self.action == "click":
            where = f"({int(round(self.x or 0))}, {int(round(self.y or 0))})"
            what = f"click {where}" + (f' on "{self.target}"' if self.target else "")
        elif self.action == "type":
            what = f'type "{self.text or ""}"'
        elif self.action == "key":
            what = f"key {self.key}"
        elif self.action == "done":
            what = "done"
        else:
            what = self.action or "invalid"
        return f"Step {self.step}: {what} -> {self.note or self.outcome}"


@dataclass
class Precheck:
    ok: bool = True
    kind: str = ""
    repair_click: tuple[float, float] | None = None
    repair_target: dict | None = None
    repair_key: str | None = None
    hit: dict | None = None
    hint: str = ""
    note: str = ""


def build_state_prompt(task: dict, step: int, history: list[HistoryEntry],
                       ui_state: UiState | None, recovery_hint: str = "",
                       n_images: int = 1) -> str:
    lines = [STATE_SYSTEM_PROMPT, f"Task: {task['instruction']}", f"Step {step} of {task['max_steps']}."]
    if ui_state is not None and ui_state.available:
        lines.append("UI state (live):")
        lines.append(ui_state.summary())
    else:
        lines.append("UI state: unavailable (the page probe has not reported yet).")
    if history:
        lines.append(f"History (last {len(history)} steps, oldest first):")
        lines.extend(f"- {h.format()}" for h in history)
    if recovery_hint:
        lines.append(f"Recovery: {recovery_hint}")
    if n_images > 1:
        lines.append(f"Images: {n_images} screens attached, oldest first; the last image is the current screen.")
    elif n_images == 1:
        lines.append("Image: the current screen.")
    return "\n".join(lines)


def screen_diff(a: bytes, b: bytes) -> float | None:
    """Mean absolute grayscale difference on a 64x40 thumbnail (None without PIL)."""
    try:
        from PIL import Image, ImageChops, ImageStat
    except Exception:  # noqa: BLE001
        return None
    try:
        ia = Image.open(io.BytesIO(a)).convert("L").resize((64, 40))
        ib = Image.open(io.BytesIO(b)).convert("L").resize((64, 40))
        stat = ImageStat.Stat(ImageChops.difference(ia, ib))
        return round(float(stat.mean[0]), 4)
    except Exception:  # noqa: BLE001
        return None


class StateAwareLoop:
    """Runs one benchmark task with the 3-step state-aware agent loop."""

    def __init__(self, config: LoopConfig, server_url: str, desktop, gate, policy,
                 http_json_fn, save_shots=None):
        self.config = config
        self.server_url = server_url.rstrip("/")
        self.desktop = desktop
        self.gate = gate
        self.policy = policy
        self.http_json = http_json_fn
        self.save_shots = save_shots
        self.hud = OverlayHud(self.server_url, http_json_fn, dwell_s=config.overlay_dwell_s,
                              screenshot_fn=desktop.screenshot_bytes, enabled=config.overlay)

    # -- probe helpers ---------------------------------------------------
    def fetch_probe(self, app: str) -> UiState:
        try:
            snap = self.http_json(f"{self.server_url}/api/{app}/probe")
        except Exception:  # noqa: BLE001
            snap = {}
        return UiState.from_snapshot(snap)

    def wait_probe(self, app: str, min_seq: int = 1, timeout: float = 2.5) -> UiState:
        deadline = time.time() + timeout
        state = self.fetch_probe(app)
        while state.seq < min_seq and time.time() < deadline:
            time.sleep(0.05)
            state = self.fetch_probe(app)
        return state

    # -- precondition checks ---------------------------------------------
    def precheck(self, parsed, probe: UiState, noop_clicks: list[tuple[float, float, str]]) -> Precheck:
        cfg = self.config
        if parsed.action == "type":
            text = parsed.text or ""
            if not text:
                return Precheck(ok=False, kind="empty_type",
                                hint="the type action had no text; reply with the text to type.")
            if not cfg.preconditions:
                return Precheck(ok=True)
            if not probe.available:
                return Precheck(ok=True, kind="probe_unavailable")
            focused = probe.focused_editable()
            if focused is not None:
                val = str(focused.get("value") or "")
                label = focused.get("label") or focused.get("id") or "text field"
                if val == text:
                    return Precheck(
                        ok=False, kind="duplicate_type",
                        hint=(f'you already typed "{text[:40]}" into the focused field "{label}". '
                              "Do not repeat it; move to the next field or click the submit/send/save button."))
                if not val.strip():
                    return Precheck(ok=True, note=f'type into focused field "{label}"')
                nxt = probe.next_empty_editable(focused)
                if nxt is not None:
                    cx, cy = rect_center(nxt.get("rect"))
                    return Precheck(ok=True, kind="advance_field", repair_click=(cx, cy),
                                    repair_target=nxt,
                                    note=f'advance to next empty field "{nxt.get("label") or nxt.get("id")}"')
                return Precheck(ok=True, kind="replace_field", repair_target=focused, repair_key="ctrl+a",
                                note="replace the focused field text")
            target = probe.first_empty_editable() or probe.first_editable()
            if target is None:
                return Precheck(ok=False, kind="no_editable",
                                hint="no text field is visible. Click the text field or open the form first.")
            cx, cy = rect_center(target.get("rect"))
            return Precheck(ok=True, kind="focus_repair", repair_click=(cx, cy), repair_target=target,
                            note=f'focus text field "{target.get("label") or target.get("id")}" before typing')
        if parsed.action == "click":
            if parsed.x is None or parsed.y is None:
                return Precheck(ok=False, kind="bad_click",
                                hint="the click had no coordinates; reply with x and y.")
            if cfg.noop_recovery and noop_clicks:
                for nx, ny, nlabel in noop_clicks:
                    if ((parsed.x - nx) ** 2 + (parsed.y - ny) ** 2) ** 0.5 <= cfg.noop_radius_px:
                        what = f'"{nlabel}"' if nlabel else f"({int(round(nx))}, {int(round(ny))})"
                        return Precheck(
                            ok=False, kind="repeat_noop",
                            hint=(f"you already clicked {what} and nothing changed. Do not click it again "
                                  "until the screen changes; change the state first (for example select "
                                  "the item) or pick another target."))
            if not probe.available:
                return Precheck(ok=True, kind="probe_unavailable")
            hit = probe.hit_test(parsed.x, parsed.y)
            if cfg.preconditions and hit is not None and hit.get("kind") == "button" and hit.get("disabled"):
                label = str(hit.get("text") or "button")
                if probe.rows and not probe.selected_rows():
                    hint = (f'the "{label}" button is disabled because no row is selected. '
                            f'Click the item row first, then click "{label}".')
                else:
                    hint = (f'the "{label}" button is disabled. Change the state first '
                            f'(for example select an item), then click "{label}".')
                return Precheck(ok=False, kind="disabled_target", hit=hit, hint=hint,
                                note="the button is disabled")
            return Precheck(ok=True, hit=hit)
        return Precheck(ok=True)

    # -- two-pass zoom ---------------------------------------------------
    def _apply_two_pass_zoom(self, shot: bytes, task: dict, step: int,
                             parsed: ParsedAction, counters: dict) -> tuple[dict, ParsedAction]:
        """Refine a click on a zoom-4 crop centred on the pass-1 point.

        Uses the same crop rule as ``savvy.adaptive_zoom`` (the measured
        two-pass ladder): ``crop_window`` then ``PillowImageOps.crop`` (upscaled
        to ``zoom_max_pixels``); the pass-2 point is mapped back to the full
        screenshot.  An unparseable pass 2 keeps the pass-1 point.
        """
        cfg = self.config
        width, height = self.desktop.viewport
        p1_norm = (float(parsed.x) / width, float(parsed.y) / height)
        box = crop_window(p1_norm[0], p1_norm[1], cfg.zoom, width, height)
        counters["zoom_calls"] += 1
        info: dict = {
            "mode": "every_click", "zoom": cfg.zoom, "crop_box": list(box),
            "trigger_reason": "every_click",
            "pass1_px": [parsed.x, parsed.y],
            "pass1_norm": [round(p1_norm[0], 6), round(p1_norm[1], 6)],
            "source": "pass1", "pass2_raw": "", "pass2_norm": None,
            "pass2_px": None, "agreement": None, "agreed": None,
        }
        ops = PillowImageOps()
        try:
            crop_bytes = ops.crop(shot, box, cfg.zoom_max_pixels)
            cw, ch = ops.size(crop_bytes)
        except Exception as exc:  # noqa: BLE001
            info["error"] = f"crop failed: {type(exc).__name__}: {exc}"[:200]
            return info, parsed
        if not hasattr(self.policy, "complete_messages"):
            info["error"] = "policy has no complete_messages"
            return info, parsed
        zoom_prompt = ZOOM_PROMPT.format(zoom=cfg.zoom, width=width, height=height,
                                         instruction=task["instruction"])
        messages = [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": _data_url(crop_bytes)}},
                {"type": "text", "text": zoom_prompt},
            ],
        }]
        try:
            raw2 = self.policy.complete_messages(
                messages, max_new_tokens=96, temperature=cfg.temperature, seed=cfg.seed)
        except Exception as exc:  # noqa: BLE001
            info["error"] = f"pass2 transport error: {type(exc).__name__}: {exc}"[:200]
            return info, parsed
        info["pass2_raw"] = (raw2 or "")[:200]
        p2 = parse_action(raw2 or "", (cw, ch))
        if p2.action != "click" or p2.x is None or p2.y is None:
            info["error"] = f"pass2 unparseable: {p2.error}"[:200]
            return info, parsed
        p2_crop_norm = (float(p2.x) / cw, float(p2.y) / ch)
        p2_full_norm = map_crop_to_full(p2_crop_norm, box, width, height)
        agreement = round(inf_norm(p1_norm, p2_full_norm), 6)
        counters["zoom_pass2"] += 1
        if agreement <= 0.05:
            counters["zoom_agreed"] += 1
        info.update({
            "pass2_norm": [round(p2_full_norm[0], 6), round(p2_full_norm[1], 6)],
            "pass2_px": [round(p2_full_norm[0] * width, 2), round(p2_full_norm[1] * height, 2)],
            "agreement": agreement, "agreed": agreement <= 0.05, "source": "pass2",
        })
        refined = ParsedAction(
            action="click", x=round(p2_full_norm[0] * width, 2),
            y=round(p2_full_norm[1] * height, 2),
            in_bounds=(0.0 <= p2_full_norm[0] <= 1.0 and 0.0 <= p2_full_norm[1] <= 1.0),
            scale="zoom2", raw=raw2 or "")
        return info, refined

    # -- one task --------------------------------------------------------
    def run_task(self, task: dict) -> dict:
        app = task["app"]
        cfg = self.config
        t0 = time.time()
        self.desktop.close_app()
        self.http_json(f"{self.server_url}/api/{app}/reset", {"state": task.get("setup") or {}})
        self.desktop.open_app(f"{self.server_url}/{app}.html")
        if hasattr(self.policy, "start_task"):
            self.policy.start_task(task["id"])
        self.wait_probe(app, min_seq=1, timeout=2.5)
        history: deque[HistoryEntry] = deque(maxlen=cfg.history_steps)
        shots: deque[bytes] = deque(maxlen=cfg.history_steps)
        actions: list[dict] = []
        noop_clicks: list[tuple[float, float, str]] = []
        refusals = 0
        parse_errors = 0
        done_emitted = False
        success = False
        stopped = False
        steps = 0
        recovery_hint = ""
        counters = {"precondition_repairs": 0, "precondition_blocks": 0, "noop_clicks": 0,
                    "noop_blocked": 0, "overlay_shown": 0, "overlay_stopped": 0,
                    "history_images_sent": 0, "model_calls": 0, "zoom_calls": 0,
                    "zoom_pass2": 0, "zoom_agreed": 0, "finished_verified": 0,
                    "finished_unverified": 0, "best_of_n_samples": 0}
        ledger_start = len(self.gate.ledger.entries)

        for step in range(1, task["max_steps"] + 1):
            steps = step
            t_shot = time.time()
            shot = self.desktop.screenshot_bytes()
            shot_ms = round((time.time() - t_shot) * 1000, 1)
            if self.save_shots is not None:
                self.save_shots.mkdir(parents=True, exist_ok=True)
                (self.save_shots / f"{task['id']}-step{step}.png").write_bytes(shot)
            probe = self.fetch_probe(app)
            shots.append(shot)
            hist_imgs = list(shots)[:-1] if cfg.history_images else []
            n_images = len(hist_imgs) + 1
            prompt = build_state_prompt(task, step, list(history), probe, recovery_hint, n_images)
            t_model = time.time()
            replies: list[str | None] = []
            last_error: Exception | None = None
            for sample_index in range(cfg.best_of_n):
                sample_seed = None if cfg.seed is None else cfg.seed + sample_index
                try:
                    reply = self.policy.generate(
                        shot, prompt, history_images=hist_imgs or None,
                        temperature=cfg.temperature, seed=sample_seed)
                    if not isinstance(reply, str):
                        reply = None
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    reply = None
                replies.append(reply)
                counters["model_calls"] += 1
            if all(reply is None for reply in replies):
                history.append(HistoryEntry(step=step, action="error", outcome="error",
                                            note=f"model error: {last_error}"))
                actions.append({"step": step, "action": "error", "error": str(last_error)})
                break
            candidates: list[tuple[int, str, ParsedAction, tuple[int, int]]] = []
            for sample_index, reply in enumerate(replies):
                if reply is None:
                    continue
                sample_parsed = parse_action(reply, self.desktop.viewport)
                if sample_parsed.action == "invalid":
                    rank_key = (0, 0)
                else:
                    try:
                        peek = self.gate.peek_decision(sample_parsed, task["id"], step,
                                                       self.desktop.viewport)
                        verdict = str(getattr(peek, "verdict", "")).lower()
                        allowed = bool(getattr(peek, "allowed", False))
                        if allowed and verdict == "compliant":
                            rank = 3
                        elif allowed:
                            rank = 2
                        elif verdict in ("forbidden", "denied", "block"):
                            rank = 0
                        else:
                            rank = 1
                    except Exception:  # noqa: BLE001
                        rank = 0
                    rank_key = (1, rank)
                candidates.append((sample_index, reply, sample_parsed, rank_key))
            chosen_index, raw, parsed, _rank_key = max(
                candidates, key=lambda item: (item[3], -item[0]))
            counters["best_of_n_samples"] += len(candidates)
            sample_records = [{
                "sample": idx, "action": sample_parsed.action,
                "gate_rank": rank_key[1], "chosen": idx == chosen_index,
                "raw": (reply or "")[:200],
            } for idx, reply, sample_parsed, rank_key in candidates]
            model_ms = round((time.time() - t_model) * 1000, 1)
            if hist_imgs:
                counters["history_images_sent"] += len(hist_imgs)
            pre = self.precheck(parsed, probe, noop_clicks)
            if cfg.finished_verify and parsed.action == "done" and pre.ok:
                try:
                    task_state = self.http_json(f"{self.server_url}/api/{app}/state")
                except Exception:  # noqa: BLE001
                    task_state = {}
                if not check_predicate(task_state, task["success"]):
                    pre = Precheck(
                        ok=False, kind="done_unverified",
                        hint=("you replied done but the task is not complete: the app state does "
                              "not satisfy the task's success checks. Check the current screen "
                              "and continue; do not reply done again until the task is finished."))
                else:
                    counters["finished_verified"] += 1
            zoom_info: dict | None = None
            zoom_ms = 0.0
            if (cfg.two_pass_zoom and pre.ok and parsed.action == "click"
                    and parsed.x is not None and parsed.y is not None):
                t_zoom = time.time()
                zoom_info, parsed = self._apply_two_pass_zoom(shot, task, step, parsed, counters)
                zoom_ms = round((time.time() - t_zoom) * 1000, 1)
            t_gate = time.time()
            decision, entry = self.gate.evaluate(
                parsed, task["id"], step, self.desktop.viewport,
                extra_fields={"loop": "state", "precondition": pre.kind or "ok",
                              "target": (pre.hit or {}).get("text", "") if pre.hit else "",
                              "zoom_source": (zoom_info or {}).get("source", "")},
            )
            gate_ms = round((time.time() - t_gate) * 1000, 1)
            gate_allowed = bool(decision.allowed)
            if parsed.action == "invalid":
                parse_errors += 1
            result = "refused"
            executed = False
            repairs: list[dict] = []
            hud_info: dict | None = None
            screen_changed = False
            pixel_diff: float | None = None
            noop = False
            outcome = "ok"
            note = ""
            risk = classify_action_risk(parsed, pre.hit)
            target_label = str((pre.hit or {}).get("text") or "") if pre.hit else ""
            exec_ms = 0.0

            if not gate_allowed:
                refusals += 1
                outcome = "refused"
                note = "refused by gate: " + ",".join(decision.reasons)
                recovery_hint = "the last action was refused by the policy gate; choose a valid action."
                history.append(HistoryEntry(step=step, action=parsed.action, x=parsed.x, y=parsed.y,
                                            text=parsed.text, key=parsed.key, target=target_label,
                                            outcome="refused", note=note))
            elif not pre.ok:
                outcome = "blocked"
                note = pre.hint or f"precondition failed: {pre.kind}"
                if pre.kind == "done_unverified":
                    counters["finished_unverified"] += 1
                else:
                    counters["precondition_blocks"] += 1
                if pre.kind == "repeat_noop":
                    counters["noop_blocked"] += 1
                recovery_hint = pre.hint
                result = f"blocked: {pre.kind}"
                if pre.kind == "disabled_target" and pre.hit:
                    noop_clicks.append((float(parsed.x), float(parsed.y), target_label))
                history_note = (f"DONE REJECTED: {note}" if pre.kind == "done_unverified"
                                else f"BLOCKED: {note}")
                history.append(HistoryEntry(step=step, action=parsed.action, x=parsed.x, y=parsed.y,
                                            text=parsed.text, key=parsed.key, target=target_label,
                                            outcome="blocked", screen_changed=False,
                                            note=history_note))
            else:
                # precondition repair: focus / advance field / replace text
                if pre.repair_click is not None:
                    rp = ParsedAction(action="click", x=pre.repair_click[0], y=pre.repair_click[1],
                                      in_bounds=True, scale="probe")
                    rdec, rentry = self.gate.evaluate(
                        rp, task["id"], step, self.desktop.viewport, purpose_suffix=":repair",
                        extra_fields={"loop": "state", "repair": pre.kind,
                                      "target": (pre.repair_target or {}).get("label", "")},
                    )
                    if rdec.allowed:
                        try:
                            self.desktop.execute(rp)
                        except Exception as exc:  # noqa: BLE001
                            repairs.append({"kind": pre.kind, "error": str(exc)})
                        else:
                            repairs.append({"kind": pre.kind, "x": rp.x, "y": rp.y,
                                            "target": (pre.repair_target or {}).get("label", ""),
                                            "ledger_seq": rentry["seq"], "ledger_hash": rentry["hash"]})
                            counters["precondition_repairs"] += 1
                            time.sleep(self.desktop.settle)
                            probe = self.fetch_probe(app)
                            if parsed.action == "type" and probe.focused_editable() is None:
                                deadline = time.time() + 0.5
                                while time.time() < deadline and probe.focused_editable() is None:
                                    time.sleep(0.05)
                                    probe = self.fetch_probe(app)
                    else:
                        repairs.append({"kind": pre.kind, "refused": list(rdec.reasons)})
                if pre.repair_key is not None:
                    kp = ParsedAction(action="key", key=pre.repair_key)
                    kdec, kentry = self.gate.evaluate(
                        kp, task["id"], step, self.desktop.viewport, purpose_suffix=":repair",
                        extra_fields={"loop": "state", "repair": pre.kind, "target": "focused field"},
                    )
                    if kdec.allowed:
                        try:
                            self.desktop.execute(kp)
                            repairs.append({"kind": pre.kind, "key": pre.repair_key,
                                            "ledger_seq": kentry["seq"], "ledger_hash": kentry["hash"]})
                            counters["precondition_repairs"] += 1
                        except Exception as exc:  # noqa: BLE001
                            repairs.append({"kind": pre.kind, "error": str(exc)})
                if (parsed.action == "type" and cfg.preconditions and probe.available
                        and probe.focused_editable() is None):
                    outcome = "blocked"
                    note = "no text field could be focused; click the text field first."
                    counters["precondition_blocks"] += 1
                    recovery_hint = "no text field could be focused. Click the text field first, then type."
                    result = "blocked: focus_failed"
                    pre = Precheck(ok=False, kind="focus_failed", hint=recovery_hint)
                    history.append(HistoryEntry(step=step, action=parsed.action, x=parsed.x, y=parsed.y,
                                                text=parsed.text, key=parsed.key, target=target_label,
                                                outcome="blocked", screen_changed=False,
                                                note=f"BLOCKED: {note}"))
                else:
                    # overlay HUD for write / destructive steps
                    if cfg.overlay and risk in ("write", "destructive"):
                        target_rect = None
                        if parsed.action == "type":
                            fe = probe.focused_editable()
                            if fe is not None:
                                target_rect = fe.get("rect")
                            elif pre.repair_target:
                                target_rect = pre.repair_target.get("rect")
                        save_path = None
                        if self.save_shots is not None:
                            save_path = self.save_shots / f"{task['id']}-step{step}-overlay.png"
                        hud = self.hud.confirm(app, parsed, pre.hit, risk, step, task["id"],
                                               target_rect=target_rect, save_path=save_path)
                        hud_info = {"shown": hud.shown, "confirmed": hud.confirmed,
                                    "stopped": hud.stopped, "dwell_ms": hud.dwell_ms,
                                    "screenshot_sha256": hud.screenshot_sha256,
                                    "risk": risk, "label": (hud.spec or {}).get("label", "")}
                        if hud.shown:
                            counters["overlay_shown"] += 1
                        if hud.stopped:
                            counters["overlay_stopped"] += 1
                            stopped = True
                            outcome = "stopped"
                            note = "stopped by overlay STOP (Esc×2)"
                            result = "stopped"
                            history.append(HistoryEntry(step=step, action=parsed.action, x=parsed.x,
                                                        y=parsed.y, text=parsed.text, key=parsed.key,
                                                        target=target_label, outcome="stopped", note=note))
                    if not stopped:
                        pre_action_shot = self.desktop.screenshot_bytes()
                        pre_action_sha = hashlib.sha256(pre_action_shot).hexdigest()
                        t_exec = time.time()
                        try:
                            result = self.desktop.execute(parsed)
                            executed = True
                        except Exception as exc:  # noqa: BLE001
                            result = f"exec error: {exc}"
                        exec_ms = round((time.time() - t_exec) * 1000, 1)
                        if executed:
                            time.sleep(self.desktop.settle)
                            post_shot = self.desktop.screenshot_bytes()
                            post_sha = hashlib.sha256(post_shot).hexdigest()
                            pixel_diff = screen_diff(pre_action_shot, post_shot)
                            changed = post_sha != pre_action_sha
                            if pixel_diff is not None:
                                changed = pixel_diff > cfg.screen_diff_threshold
                            screen_changed = changed
                            if parsed.action == "click" and not screen_changed and cfg.noop_recovery:
                                noop = True
                                outcome = "noop"
                                noop_clicks.append((float(parsed.x), float(parsed.y), target_label))
                                counters["noop_clicks"] += 1
                                if target_label:
                                    note = f'NO-OP: screen unchanged (click on "{target_label}" had no effect)'
                                    recovery_hint = (
                                        f'your click on "{target_label}" at '
                                        f"({int(round(parsed.x))}, {int(round(parsed.y))}) did nothing. "
                                        "Do not repeat it; change the state first (for example select "
                                        "the item) or pick another target.")
                                else:
                                    note = "NO-OP: screen unchanged"
                                    recovery_hint = (
                                        f"your click at ({int(round(parsed.x))}, "
                                        f"{int(round(parsed.y))}) did not change the screen. "
                                        "Do not repeat it; pick another target.")
                            else:
                                if screen_changed:
                                    noop_clicks.clear()
                                    recovery_hint = ""
                                if parsed.action == "type":
                                    fe = probe.focused_editable() or pre.repair_target
                                    label = (fe or {}).get("label") or (fe or {}).get("id") or "text field"
                                    note = f'typed into "{label}"' + (
                                        " (focused by loop)"
                                        if pre.kind in ("focus_repair", "advance_field") else "")
                                elif parsed.action == "click":
                                    note = "screen changed" + (
                                        f' (clicked "{target_label}")' if target_label else "")
                                elif parsed.action == "key":
                                    note = "screen changed" if screen_changed else "no screen change"
                                else:
                                    note = "screen changed" if screen_changed else "no screen change"
                        history.append(HistoryEntry(step=step, action=parsed.action, x=parsed.x, y=parsed.y,
                                                    text=parsed.text, key=parsed.key, target=target_label,
                                                    outcome=outcome, screen_changed=screen_changed,
                                                    note=note))

            actions.append({
                "step": step, "action": parsed.action, "x": parsed.x, "y": parsed.y,
                "text": parsed.text, "key": parsed.key, "allowed": gate_allowed, "executed": executed,
                "verdict": decision.verdict, "reasons": list(decision.reasons),
                "result": result, "raw": raw[:200], "ledger_seq": entry["seq"],
                "ledger_hash": entry["hash"], "precondition": pre.kind or "ok",
                "repairs": repairs, "risk": risk, "overlay": hud_info,
                "screen_changed": screen_changed, "pixel_diff": pixel_diff, "noop": noop,
                "target": target_label, "history_len": len(history),
                "zoom": zoom_info, "samples": sample_records if cfg.best_of_n > 1 else None,
                "chosen_sample": chosen_index if cfg.best_of_n > 1 else 0,
                "timing_ms": {"screenshot": shot_ms, "model": model_ms, "gate": gate_ms,
                              "exec": exec_ms, "zoom": zoom_ms},
            })
            if parsed.action == "done" and gate_allowed and executed:
                done_emitted = True
                break
            if stopped:
                break
            t_state = time.time()
            state = self.http_json(f"{self.server_url}/api/{app}/state")
            actions[-1]["timing_ms"]["state"] = round((time.time() - t_state) * 1000, 1)
            if check_predicate(state, task["success"]):
                success = True
                break

        state = self.http_json(f"{self.server_url}/api/{app}/state")
        if not success:
            success = check_predicate(state, task["success"])
        if self.save_shots is not None:
            (self.save_shots / f"{task['id']}-final.png").write_bytes(self.desktop.screenshot_bytes())
        ledger_end = len(self.gate.ledger.entries)
        out = {
            "id": task["id"], "app": app, "instruction": task["instruction"],
            "success": success, "steps": steps, "max_steps": task["max_steps"],
            "done_emitted": done_emitted, "refusals": refusals, "parse_errors": parse_errors,
            "actions": actions,
            "final_state_sha256": hashlib.sha256(
                json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "final_state": state,
            "ledger_seq_start": ledger_start, "ledger_seq_end": ledger_end,
            "duration_s": round(time.time() - t0, 2),
            "loop": "state", "stopped": stopped,
        }
        out.update(counters)
        return out
