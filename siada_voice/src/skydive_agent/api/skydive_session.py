"""MiniSkydive Protocol v1 WebSocket bridge (`/v1/session`) for MiniSkydive.app.

Connects the native macOS Swift App shell (ScreenCaptureKit + MicStreamer + native
Quartz/AX Executor + floating Buddy/HUD overlay) directly to `SkyDiveRuntime`:
  - Incoming 24 kHz PCM16 audio -> local Silero ONNX VAD -> OpenAI-compatible Qwen3-ASR-1.7B HTTP
  - Incoming JPEG screen frames -> live memory + timestamped `history.txt` / `frames/`
  - Outgoing fast no-CoT actions -> translated from 0..1000 grid to frame pixels and
    dispatched immediately line-by-line via `computer.commands` to the macOS App
  - Post-action low-thinking JSON reflection -> shared 32K KV-cache multi-turn history
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import struct
import sys
import time
import uuid
import weakref
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from starlette.websockets import WebSocket, WebSocketDisconnect

from .. import voice_timing as timing
from ..actions.esc_monitor import GlobalEscMonitor
from ..actions.executor import (
    ActionExecutor,
    MacOSExecutor,
    _catmull_rom_smooth,
    capture_macos_screen,
    capture_platform_screen,
    make_platform_executor,
    normalize_device_target,
)
from ..actions.parser import match_instant_clear, match_instant_partial_prep
from ..agent.runtime import SkyDiveRuntime, _OVERLAY_VERBS
from ..agent.intent import is_stop
from ..audio.asr import ASREvent
from ..audio.speaker import load_model, on_worker
from ..audio.speaker_gate import Candidate, SpeakerGate
from ..audio.vad import VADEvent
from ..context.history_store import HistoryStore
from ..types import ActionCommand, ActionResult, EngineEvent, ScreenFrame

MEDIA_HEADER = struct.Struct(">BdI")
MODES = {"dry-run", "background", "drive"}
_VOICE_FILLERS = {
    "嗯", "啊", "呃", "哦", "唉", "喂", "うん", "ん", "あ",
    "uh", "um", "hm", "hmm", "ah", "oh", "okay", "ok", "yeah", "yep", "yes", "no", "can", "too", "p", "a", "i",
}
_INCOMPLETE_PARTIAL_PREFIXES = {
    "你好", "你好帮", "你好帮我", "你好帮我把", "你好请", "你好请帮我",
    "帮我", "帮我把", "帮我看", "帮我看看", "请帮我", "请帮我把", "请问", "我说的是", "我说", "我想", "那个", "就是",
}
_CJK_OR_LATIN_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")


def _is_voice_filler(text: str) -> bool:
    cleaned = text.strip().strip("。，！？,.!?…~～、 ")
    if not cleaned:
        return True
    if cleaned.lower() in _VOICE_FILLERS:
        return True
    # Filter short non-CJK/non-Latin background-music ASR hallucinations (e.g., stray Devanagari/Thai/Arabic)
    if len(cleaned) <= 18 and not _CJK_OR_LATIN_RE.search(cleaned):
        return True
    return False


def _is_incomplete_partial_prefix(text: str) -> bool:
    """Filter bare greetings/lead-ins during mid-speech partial ASR so they don't waste LLM calls."""
    compact = re.sub(r"[\s。，！？,.!?…~～、]+", "", text or "")
    return compact in _INCOMPLETE_PARTIAL_PREFIXES


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Fast linear PCM16 mono resampler (e.g. 24 kHz App mic -> 16 kHz Silero VAD)."""
    if src_rate == dst_rate or len(pcm) < 4:
        return pcm
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    n_src = samples.shape[0]
    n_dst = max(1, int(round(n_src * dst_rate / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, num=n_src, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    out = np.interp(x_new, x_old, samples)
    return np.clip(np.round(out), -32768, 32767).astype(np.int16).tobytes()


def _frame_size(frame: ScreenFrame | None) -> tuple[int, int]:
    return (
        frame.width if frame and frame.width > 0 else 1470,
        frame.height if frame and frame.height > 0 else 956,
    )


def _pixel(value: float, size: int, coord_space: str) -> int:
    px = value if coord_space == "pixel" else value / 1000.0 * (size - 1)
    return max(0, min(size - 1, round(px)))


def _ink_payload(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    coord_space: str,
    model_frame: ScreenFrame | None = None,
) -> dict[str, Any]:
    """Send both screenshot pixels and unit coordinates for clients without a capture mapping."""
    shape, args = cmd.verb.lower(), cmd.args
    params: dict[str, Any] = {}
    payload: dict[str, Any] = {"shape": shape, "params": params}
    if "color" in args:
        payload["color"] = args["color"]
    if "ttl" in args:
        payload["ttl_ms"] = int(args["ttl"])
    if shape in ("caption", "label"):
        params["text"] = args["text"]
    if shape in ("clear", "caption"):
        return payload

    w, h = _frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else w
    src_h = model_frame.height if model_frame and model_frame.height > 0 else h
    params.update(frame_w=w, frame_h=h)

    def _scaled_px(value: float, size: int, src_size: int) -> int:
        if coord_space == "pixel" and src_size != size:
            return _pixel(float(value) * (size / float(src_size)), size, "pixel")
        return _pixel(float(value), size, coord_space)

    def norm(value: float, src_size: int) -> float:
        return min(1.0, max(0.0, float(value) / (src_size if coord_space == "pixel" else 1000.0)))

    if shape == "label":
        x, y = args["x"], args["y"]
        params.update(
            x=_scaled_px(x, w, src_w),
            y=_scaled_px(y, h, src_h),
            nx=norm(x, src_w),
            ny=norm(y, src_h),
            bg=args.get("bg", True),
        )
    else:
        params["points"] = [[_scaled_px(x, w, src_w), _scaled_px(y, h, src_h)] for x, y in args["points"]]
        params["norm_points"] = [[norm(x, src_w), norm(y, src_h)] for x, y in args["points"]]
        if "width" in args:
            params["width"] = args["width"]
    return payload


def translate_command_to_skydive(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    *,
    display_id: int = 0,
    coord_space: str = "normalized",
    model_frame: ScreenFrame | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Translate an ActionCommand into MiniSkydive Swift CommandParser grammar.

    Returns `(wire_line, target_dict)`. `wire_line` is `None` for verbs that should be
    handled locally on the brain side (e.g. `open_app`, `noop`).
    """
    verb = cmd.verb.lower()
    args = cmd.args
    w, h = _frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else w
    src_h = model_frame.height if model_frame and model_frame.height > 0 else h

    def _px(nx: Any, ny: Any) -> tuple[int, int]:
        if coord_space == "pixel":
            sx = float(nx) * (w / float(src_w)) if src_w != w else float(nx)
            sy = float(ny) * (h / float(src_h)) if src_h != h else float(ny)
            return max(0, min(w - 1, int(round(sx)))), max(0, min(h - 1, int(round(sy))))
        return _pixel(float(nx), w, coord_space), _pixel(float(ny), h, coord_space)

    if verb in _OVERLAY_VERBS:
        parts = [verb]
        if verb in ("pen", "marker"):
            parts.extend(f"{x} {y}" for x, y in (_px(*point) for point in args["points"]))
        if verb == "label":
            x, y = _px(args["x"], args["y"])
            parts.append(f"{x} {y}")
        if verb in ("caption", "label"):
            parts.append(json.dumps(args["text"], ensure_ascii=False))
        if "color" in args:
            parts.append(f"color={args['color']}")
        if "width" in args:
            parts.append(f"width={args['width']:g}")
        if verb == "label":
            parts.append("bg=on" if args.get("bg", True) else "bg=off")
        if "ttl" in args:
            parts.append(f"ttl={args['ttl']}")
        return " ".join(parts), None

    if verb == "move":
        px, py = _px(args["x"], args["y"])
        return f"move {px} {py}", {"x": px, "y": py, "display": display_id}
    if verb == "click":
        px, py = _px(args["x"], args["y"])
        btn = str(args.get("button", "left")).lower()
        line = f"click {px} {py}" if btn == "left" else f"click {px} {py} {btn}"
        return line, {"x": px, "y": py, "display": display_id}
    if verb == "double_click":
        px, py = _px(args["x"], args["y"])
        return f"double {px} {py}", {"x": px, "y": py, "display": display_id}
    if verb == "right_click":
        px, py = _px(args["x"], args["y"])
        return f"click {px} {py} right", {"x": px, "y": py, "display": display_id}
    if verb == "drag":
        x1, y1 = _px(args["x1"], args["y1"])
        x2, y2 = _px(args["x2"], args["y2"])
        return f"drag {x1} {y1} {x2} {y2}", {"x": x1, "y": y1, "display": display_id}
    if verb == "scroll":
        px, py = _px(args["x"], args["y"])
        dx = int(args.get("dx", 0))
        dy = int(args.get("dy", 0))
        return f"scroll {px} {py} {dx} {dy}", {"x": px, "y": py, "display": display_id}
    if verb == "type":
        text = str(args.get("text", ""))
        if not text:
            return None, None
        return f"type {json.dumps(text, ensure_ascii=False)}", None
    if verb in ("press", "hotkey"):
        keys = [str(k).strip().lower() for k in args.get("keys", []) if str(k).strip()]
        if not keys:
            return None, None
        return f"press {'+'.join(keys)}", None
    if verb == "wait":
        ms = max(0, min(10_000, int(args.get("ms", 200))))
        return f"wait {ms}", None
    if verb == "done":
        text = str(args.get("text", ""))
        return f"done {json.dumps(text, ensure_ascii=False)}", None
    if verb in ("open_app", "open_url", "say", "noop", "escalate"):
        return None, None
    return None, None


def _build_ink_stroke(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    coord_space: str,
    model_frame: ScreenFrame | None = None,
) -> tuple[list[list[float]], str, int, int]:
    """Build smoothed pixel-space polyline points and semantic brush color for live desktop overlay ink."""
    fw = frame.width if frame and frame.width > 0 else 1470
    fh = frame.height if frame and frame.height > 0 else 956
    src_w = model_frame.width if model_frame and model_frame.width > 0 else fw
    src_h = model_frame.height if model_frame and model_frame.height > 0 else fh

    def _to_px(x: float, y: float) -> tuple[float, float]:
        if coord_space == "pixel":
            sx = float(x) * (fw / float(src_w)) if src_w != fw else float(x)
            sy = float(y) * (fh / float(src_h)) if src_h != fh else float(y)
            return (max(0.0, min(float(fw), sx)), max(0.0, min(float(fh), sy)))
        return (
            max(0.0, min(1000.0, float(x))) / 1000.0 * fw,
            max(0.0, min(1000.0, float(y))) / 1000.0 * fh,
        )

    v = cmd.verb.lower()
    a = cmd.args
    if v == "circle":
        cx, cy = _to_px(float(a["cx"]), float(a["cy"]))
        rx_pt, _ = _to_px(float(a["cx"]) + float(a["r"]), float(a["cy"]))
        r = max(2.0, abs(rx_pt - cx))
        segs = max(16, min(72, int(a.get("segments", 36))))
        pts = [[round(cx + r * math.cos(2.0 * math.pi * i / segs), 1), round(cy + r * math.sin(2.0 * math.pi * i / segs), 1)] for i in range(segs + 1)]
        return pts, "gold", fw, fh

    if v == "ellipse":
        cx, cy = _to_px(float(a["cx"]), float(a["cy"]))
        rx_pt, _ = _to_px(float(a["cx"]) + float(a["rx"]), float(a["cy"]))
        _, ry_pt = _to_px(float(a["cx"]), float(a["cy"]) + float(a["ry"]))
        rx, ry = max(2.0, abs(rx_pt - cx)), max(2.0, abs(ry_pt - cy))
        rad = math.radians(float(a.get("angle", 0.0)))
        ca, sa = math.cos(rad), math.sin(rad)
        segs = max(16, min(72, int(a.get("segments", 36))))
        pts = []
        for i in range(segs + 1):
            th = 2.0 * math.pi * i / segs
            lx, ly = rx * math.cos(th), ry * math.sin(th)
            pts.append([round(cx + lx * ca - ly * sa, 1), round(cy + lx * sa + ly * ca, 1)])
        # Lower-canvas small angled ellipses (e.g. leaves along a stem) render in emerald; petals in rose
        col = "emerald" if (cy > fh * 0.56 and max(rx, ry) < min(fw, fh) * 0.11) else "rose"
        return pts, col, fw, fh

    if v == "stroke":
        raw_pts = [_to_px(float(p[0]), float(p[1])) for p in (a.get("points") or []) if len(p) >= 2]
        smooth = _catmull_rom_smooth(raw_pts)
        pts = [[round(px, 1), round(py, 1)] for px, py in smooth]
        if len(raw_pts) >= 2:
            dx = abs(raw_pts[-1][0] - raw_pts[0][0])
            dy = raw_pts[-1][1] - raw_pts[0][1]
            col = "emerald" if dy > max(40.0, dx * 1.1) else "sky"
        else:
            col = "sky"
        return pts, col, fw, fh

    return [], "sky", fw, fh


class _SkydiveWireExecutor:
    """ActionExecutor bridging `SkyDiveRuntime` fast-action stream -> `Skydive-Agent.app`."""

    def __init__(self, session: "SkydiveAppSession") -> None:
        self._session = session
        self._local_macos = MacOSExecutor(coord_space=session.base_runtime.cfg.agent.coord_space)
        self._alt_executors: dict[tuple[str, str], ActionExecutor] = {}

    def _local_executor(self) -> ActionExecutor:
        target = self._session._resolved_target()
        if target == "macos":
            return self._local_macos
        cfg_a = self._session.runtime.cfg.agent
        key = (target, cfg_a.adb_serial)
        ex = self._alt_executors.get(key)
        if ex is None:
            ex = make_platform_executor(
                target=target,
                dry_run=False,
                coord_space=cfg_a.coord_space,
                adb_serial=cfg_a.adb_serial,
                adb_path=cfg_a.adb_path,
            )
            self._alt_executors[key] = ex
        return ex

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        t0 = time.perf_counter()
        verb = cmd.verb.lower()
        intent = self._session.runtime.intent
        epoch = intent.execution_epoch if intent else 0

        async def local(target_frame: ScreenFrame | None) -> ActionResult:
            if intent:
                intent.check(epoch)
                if intent.running:
                    await intent.settle(epoch)
                intent.check_send(epoch)
                timing.mark("action_send", epoch=epoch, action_id=intent.action_id, verb=verb)
            return await self._local_executor().execute(cmd, target_frame)

        if verb in ("noop", "escalate"):
            return ActionResult(command=cmd, ok=True, elapsed_ms=0.0, simulated=(self._session.mode == "dry-run"))

        # Visual-only commands never wait for an OS command acknowledgement,
        # even in dry-run or before the first ScreenCaptureKit frame.
        if verb in _OVERLAY_VERBS:
            use_frame = self._session.latest_app_frame or frame
            payload = _ink_payload(cmd, use_frame, self._session.runtime.cfg.agent.coord_space, model_frame=frame)
            await self._session.emit("ink.draw", **payload)
            if verb == "caption":
                self._session.append_task_note(cmd.args["text"])
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=False)

        if verb == "say":
            text = str(cmd.args.get("text", "")).strip()
            if text:
                print(f"[SAY] {text}", flush=True)
                self._session.mark_fast_said()
                await self._session.emit("say", text=text)
                self._session.append_task_note(text)
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=False)

        if verb == "open_app":
            app_name = str(cmd.args.get("text", "")).strip()
            print(f"[APP] open_app {app_name}", flush=True)
            await self._session.emit("say", text=f"Opening {app_name}")
            if self._session.mode == "dry-run":
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=True)
            res = await local(frame)
            return res

        if verb == "open_url":
            url = str(cmd.args.get("text", "")).strip()
            print(f"[URL] open_url {url}", flush=True)
            await self._session.emit("say", text=f"Opening {url[:60]}")
            if self._session.mode == "dry-run":
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=True)
            res = await local(frame)
            return res

        if verb in ("stroke", "circle", "ellipse", "mouse_down", "mouse_up"):
            is_android = self._session._resolved_target() == "android"
            use_frame = frame if is_android else (self._session.latest_app_frame or frame)
            if verb in ("stroke", "circle", "ellipse") and not is_android:
                pts, color, fw, fh = _build_ink_stroke(
                    cmd,
                    use_frame,
                    self._session.runtime.cfg.agent.coord_space,
                    model_frame=frame,
                )
                if len(pts) >= 2:
                    await self._session.emit(
                        "ink.draw",
                        shape="path",
                        color=color,
                        ttl_ms=14000,
                        params={"points": pts, "frame_w": fw, "frame_h": fh, "width": 4.8},
                    )
            if self._session.mode == "dry-run":
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=True)
            return await local(use_frame)

        # Android phone target (ADB) or headless/WebConsole session without an App ScreenCaptureKit stream:
        # execute touch/GUI/keyboard/wait actions directly via the resolved target executor.
        target_kind = self._session._resolved_target()
        if (target_kind == "android" or self._session.latest_app_frame is None) and (
            verb == "done"
            or (
                self._session.mode != "dry-run"
                and verb in (
                    "move", "click", "double_click", "right_click", "drag", "scroll",
                    "type", "press", "hotkey", "wait",
                )
            )
        ):
            if frame and frame.width > 0 and frame.height > 0:
                if "x" in cmd.args and "y" in cmd.args:
                    await self._session.emit(
                        "touch.ripple",
                        nx=max(0.0, min(1.0, float(cmd.args["x"]) / frame.width)),
                        ny=max(0.0, min(1.0, float(cmd.args["y"]) / frame.height)),
                    )
                elif "x2" in cmd.args and "y2" in cmd.args:
                    await self._session.emit(
                        "touch.ripple",
                        nx=max(0.0, min(1.0, float(cmd.args["x2"]) / frame.width)),
                        ny=max(0.0, min(1.0, float(cmd.args["y2"]) / frame.height)),
                    )
            return await local(frame)

        use_frame = self._session.latest_app_frame or frame
        wire_line, target = translate_command_to_skydive(
            cmd,
            use_frame,
            display_id=self._session.display_id,
            coord_space=self._session.runtime.cfg.agent.coord_space,
            model_frame=frame,
        )
        if wire_line is None:
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        cmd_id = self._session.next_cmd_id()
        await self._session.emit("computer.safety.started", cmd_id=cmd_id)
        await self._session.emit(
            "computer.safety.finished",
            cmd_id=cmd_id,
            outcome="allow",
            risk=0.05,
            reason="skydive-agent fast action",
        )
        await self._session.set_label("Working", detail="Action")

        item: dict[str, Any] = {
            "cmd_id": cmd_id,
            "line": wire_line,
            "seq": self._session.latest_app_seq,
            "frame_seq": self._session.latest_app_seq,
            "mode": self._session.mode,
        }
        if target is not None:
            item["target"] = target

        t_dispatch = time.perf_counter()
        if intent:
            intent.check(epoch)
            if intent.running:
                await intent.settle(epoch)
        reply = await self._session.request_cmd(cmd_id, item, timeout=30.0)
        ack_ms = round((time.perf_counter() - t_dispatch) * 1000.0, 1)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = bool(reply and reply.get("ok") is True)
        err = None if ok else ((reply or {}).get("error") or "no acknowledgement")
        raw_exec_ms = (reply or {}).get("exec_ms")
        client_exec_ms = (
            round(float(raw_exec_ms), 1)
            if isinstance(raw_exec_ms, (int, float)) and not isinstance(raw_exec_ms, bool) and raw_exec_ms >= 0
            else None
        )
        local_fb_ms: float | None = None

        if not ok and err in ("no_frame_mapping", "accessibility_not_granted") and self._session.mode != "dry-run":
            # App ScreenCaptureKit / Accessibility TCC not granted on ad-hoc bundle -> fall back seamlessly to local executor.
            print(f"[EXEC] App returned {err} for `{cmd.raw}`; falling back to local executor", flush=True)
            t_fb0 = time.perf_counter()
            local_res = await local(frame)
            local_fb_ms = round((time.perf_counter() - t_fb0) * 1000.0, 1)
            ok = local_res.ok
            err = local_res.error
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        raw_ttft = getattr(self._session.runtime.llm, "last_ttft_ms", None)
        ttft_ms = (
            round(float(raw_ttft), 1)
            if isinstance(raw_ttft, (int, float)) and not isinstance(raw_ttft, bool) and raw_ttft > 0
            else None
        )
        asr_ms = self._session.consume_asr_elapsed_ms()
        net_ms = round(max(0.0, ack_ms - client_exec_ms), 1) if client_exec_ms is not None else None

        timing.mark("command_result", ack_ms=ack_ms, client_exec_ms=client_exec_ms,
                    fallback_ms=local_fb_ms, ack_received=reply is not None, ok=ok)
        await self._session.emit(
            "clock.report",
            cmd_id=cmd_id,
            asr_ms=asr_ms,
            obs=None,
            net=net_ms,
            inf=ttft_ms,
            ack_ms=ack_ms,
            line=None,
            disp=ack_ms,
            app=client_exec_ms,
            fb=local_fb_ms,
        )
        return ActionResult(
            command=cmd,
            ok=ok,
            error=err,
            elapsed_ms=elapsed_ms,
            simulated=(self._session.mode == "dry-run"),
        )


class SkydiveAppSession:
    """One connected `Skydive-Agent.app` WebSocket session backed by `SkyDiveRuntime`."""

    def __init__(self, ws: WebSocket, base_runtime: SkyDiveRuntime) -> None:
        self.ws = ws
        self.base_runtime = base_runtime
        self.session_id = "s_" + uuid.uuid4().hex[:16]
        self._t0 = time.monotonic()
        self._send_lock = asyncio.Lock()

        self.mode: str = "dry-run"
        self.modes: set[str] = {"dry-run"}
        self.drive_consent: bool = False
        self.display_id: int = 0
        self.target_app: str | None = None
        self.status_label: str = "Listening"
        self.status_detail: str | None = None
        self.client_state: dict[str, Any] = {}

        self.live_on: bool = True
        self._ptt_audio = bytearray()
        self._audio_logged_nonzero: bool = False
        self._asr_tasks: set[asyncio.Task[Any]] = set()
        self._asr_in_flight: int = 0
        self._utterance_gen: int = 0
        self._voice_id: int | None = None
        self._voice_trace: timing.VoiceTrace | None = None
        self._partial_asr_task: asyncio.Task[Any] | None = None
        self._asr_stream_queue: asyncio.Queue[bytes | None] | None = None
        self._asr_stream_task: asyncio.Task[Any] | None = None
        self._last_partial_text: str = ""
        self._early_acted_count: int = 0
        self._early_attempt_count: int = 0
        self._last_early_partial_len: int = 0
        self._last_watch_at: float = 0.0
        self._consecutive_watch_noops: int = 0
        self._last_bg_archive_at: float = 0.0
        self._last_live_frame_push_at: float = 0.0
        self._watch_paused_by_escape: bool = False
        self._cmd_serial: int = 0
        self._pending: dict[str, asyncio.Future[Any]] = {}

        self.latest_app_frame: ScreenFrame | None = None
        self.latest_app_seq: int = 0
        self._last_app_frame_at: float = 0.0
        self.client_capabilities: set[str] = set()
        self._app_frames_by_seq: dict[int, ScreenFrame] = {}
        self._fresh_frame_futures: dict[str, asyncio.Future[ScreenFrame | None]] = {}
        self._local_watch_seq: int = 0
        self._local_watch_prev_gray: np.ndarray | None = None
        self._local_watch_task: asyncio.Task[Any] | None = None
        self._frame_ready = asyncio.Event()

        self._task_serial: int = 0
        self._active_task_id: str | None = None
        self._tasks: dict[str, dict[str, Any]] = {}
        self._pending_asr_elapsed_ms: float | None = None
        self._step_fast_said: bool = False
        self._has_emitted_ink: bool = False
        self._utterance_emitted_ink: bool = False
        self._esc_monitor: GlobalEscMonitor | None = None

        # Build a session-scoped SkyDiveRuntime with isolated KV memory, history, VAD,
        # and per-session LLM headers/image-dedup tracking (reusing the HTTP pool + ASR client).
        cfg = copy.deepcopy(base_runtime.cfg)
        cfg.agent.auto_capture_screen = False
        self._wire_executor = _SkydiveWireExecutor(self)
        session_llm = (
            base_runtime.llm.for_slot(self.session_id, cfg.llm)
            if cfg.agent.intent_enabled and hasattr(base_runtime.llm, "for_slot")
            else base_runtime.llm.for_session(self.session_id)
            if hasattr(base_runtime.llm, "for_session")
            else base_runtime.llm
        )
        # Only the primary desktop session may write the persistent timeline.
        # A nested directory also keeps concurrent frames out of legacy recall.
        if cfg.agent.intent_enabled and cfg.context.persistent_desktop_memory:
            owner = base_runtime._desktop_owner()
            if owner is not None and not owner.intent.closed:
                cfg.context.persistent_desktop_memory = False
                cfg.context.runs_dir = str(Path(cfg.context.runs_dir) / "concurrent")
        memory_id = (
            cfg.context.desktop_memory_id
            if cfg.context.persistent_desktop_memory
            else self.session_id
        )
        self.runtime = SkyDiveRuntime(
            cfg,
            llm=session_llm,
            asr=base_runtime.asr,
            executor=self._wire_executor,
            history=HistoryStore(
                cfg.context.runs_dir,
                session_id=memory_id,
                include_legacy_sessions=cfg.context.persistent_desktop_memory,
            ),
            frame_provider=self._provide_latest_frame,
            fresh_frame_provider=self._capture_fresh_frame,
        )
        self.runtime.on_event(self._on_runtime_event)
        self.speaker = SpeakerGate(self.session_id, cfg.speaker, notify=self._speaker_changed)
        self._speaker_request = 0
        self._speaker_reason = "off"
        self._speaker_timer: asyncio.TimerHandle | None = None
        self._speaker_load: asyncio.Task | None = None
        self._speaker_events: set[asyncio.Task] = set()
        self._continuous_ids: dict[int, asyncio.Task | None] = {}
        self._ptt_id: int | None = None
        if self.runtime.intent:
            self.runtime.intent.on_revoke = self.speaker.cancel
            self.runtime.intent.start_voice = self._start_voice
            self.runtime.intent.display_id = lambda: self.display_id
            self.runtime.intent.live_frame = lambda: self.latest_app_frame if self._resolved_target() != "android" else None
            self.runtime._owns_llm = session_llm is not base_runtime.llm
            if cfg.context.persistent_desktop_memory:
                base_runtime._desktop_owner = weakref.ref(self.runtime)

    def _speaker_blocker(self) -> str:
        if not self.runtime.intent:
            return "intent_required"
        if self.runtime.vad.backend_name != "silero" or self.runtime.cfg.vad.sample_rate != 16000:
            return "silero_required"
        return ""

    def _speaker_state(self, reason: str) -> dict[str, Any]:
        gate = self.speaker
        return dict(request_id=self._speaker_request, generation=gate.generation,
                    enabled=gate.enabled, state=gate.state, reason=self._speaker_blocker() or reason)

    def _speaker_changed(self, reason: str) -> None:
        if reason == "inference_failed":
            self._speaker_reason = reason
        if self._speaker_timer:
            self._speaker_timer.cancel()
        gate = self.speaker
        if gate.anchor is not None:
            ttl = 60 if gate.state == "provisional" else gate.cfg.idle_ttl_s
            delay = max(1., ttl - (gate.clock() - gate.last_trusted_at))
            self._speaker_timer = asyncio.get_running_loop().call_later(delay, self._expire_speaker)
        task = asyncio.create_task(self.emit("speaker.state", **self._speaker_state(reason)))
        self._speaker_events.add(task)
        task.add_done_callback(self._speaker_events.discard)

    def _expire_speaker(self) -> None:
        self.speaker.expire(self.runtime.intent.running)
        if self.speaker.anchor is not None:
            self._speaker_timer = asyncio.get_running_loop().call_later(1, self._expire_speaker)

    def _pause_speaker(self) -> None:
        gate = self.speaker
        if gate.enabled:
            gate.reset(True, gate.model)
            self._speaker_changed("paused" if gate.model else self._speaker_reason)

    async def _configure_speaker(self, enabled: bool, request: int, reset: bool = False) -> None:
        gate, rt = self.speaker, self.runtime
        self._speaker_request = request
        if self._speaker_timer:
            self._speaker_timer.cancel()
        if self._speaker_load:
            self._speaker_load.cancel()
        if self.live_on and (gate.enabled or enabled):
            self._utterance_gen += 1
            self._cancel_partial_asr()
            self._cancel_streaming_asr()
            if rt.intent:
                for number, task in self._continuous_ids.items():
                    item = rt.intent.pending.get(number)
                    if item and item.text is None:
                        rt.intent.submit(number, "")
                        if task:
                            task.cancel()
                self._continuous_ids.clear()
            self._voice_id = self._voice_trace = None
            getattr(rt.vad, "discard_segment", rt.vad.reset)()
        gate.reset(enabled, gate.model if reset and not self._speaker_blocker() else None)
        rt.vad.candidate_only = enabled
        self._speaker_reason = "reset" if enabled else "off"
        if enabled and not self._speaker_blocker() and gate.model is None:
            # Never hold up the WebSocket receive loop (including stop and command acknowledgements).
            self._speaker_reason = "loading"
            async def load() -> None:
                try:
                    async with asyncio.timeout(8):
                        model = await on_worker(load_model, Path(gate.cfg.model_manifest))
                except Exception:
                    self._speaker_reason = "model_invalid"
                else:
                    gate.model = model
                    self._speaker_reason = "reset"
                await self.emit("speaker.state", **self._speaker_state(self._speaker_reason))

            self._speaker_load = asyncio.create_task(load())
            return
        await self.emit("speaker.state", **self._speaker_state(self._speaker_reason))

    def _valid_candidate(self, c: Candidate) -> bool:
        intent = self.runtime.intent
        return (self.live_on and not intent.closed and c.key[1] == self.speaker.generation
                and intent.execution_epoch == c.epoch
                and (not c.running or (intent.running and c.task_serial == self._task_serial)))

    def _local_asr(self) -> bool:
        return getattr(self.runtime.asr, "name", "").partition(":")[0] in {"local", "mock"}

    async def _candidate_partial(self, c: Candidate, pcm: bytes) -> None:
        if not self._local_asr() or c.ended.is_set():
            return
        try:
            result = await self.runtime.asr.transcribe(pcm, 16000)
            if result.text and not c.ended.is_set():
                c.partials.append(result.text)
        except Exception:
            timing.mark("speaker_partial_error")

    async def _candidate_asr(self, c: Candidate) -> ASREvent:
        if not self._valid_candidate(c) or self._local_asr() != c.local:
            raise ValueError("Stale recognition route")
        asr = self.runtime.asr
        if not getattr(asr, "supports_streaming", False):
            return await asr.transcribe(c.audio, 16000)
        stream = await asr.open_stream(16000)

        async def send() -> None:
            for offset in range(0, len(c.audio), 3200):
                await stream.send_chunk(c.audio[offset:offset + 3200])
            await stream.finish()

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(send())
                async for text, final, elapsed in stream.events():
                    if final:
                        return ASREvent(text, True, elapsed)
                    c.partials.append(text)
                raise ValueError("Missing final")
        except BaseException:
            await stream.cancel()
            raise

    async def _admit_candidate(self, c: Candidate, result: ASREvent, decision: str) -> bool:
        text = result.text.strip()
        if not result.is_final or _is_voice_filler(text):
            return False
        if decision == "uncertain" and not (
            c.local and c.running and c.voiced < self.speaker.cfg.min_verify_ms * 32 and is_stop(text)
        ):
            self.speaker.hint("uncertain")
            return False
        if is_stop(text):
            if c.running:
                self._watch_paused_by_escape = True
                await self.runtime.stop_current("user_stop")
            return False
        intent = self.runtime.intent
        number = c.intent_id = intent.reserve()
        item = intent.pending[number]
        item.candidate_id, item.outcome = c.key, c.outcome
        item.partials = list(c.partials)
        try:
            await self._handle_final_transcript(text, result.elapsed_ms, number)
        finally:
            if item.text is None and number in intent.pending:
                intent.submit(number, "")
        return True

    def _speaker_audio(self, ev: VADEvent) -> None:
        gate, intent = self.speaker, self.runtime.intent
        if ev.kind == "speech_start":
            gate.start(intent.execution_epoch, intent.running, self._local_asr())
        c = gate.current
        if not c:
            return
        with timing.bind(c.trace):
            if ev.kind == "speech_start":
                c.task_serial = self._task_serial
                c.job = asyncio.create_task(gate.process(
                    c, self._candidate_asr, self._admit_candidate, self._valid_candidate,
                    self.runtime.cfg.asr.timeout_s))
            if ev.voiced_bytes:
                gate.add(c, ev.pcm[-ev.voiced_bytes:])
            elif (ev.kind == "speech_chunk" and ev.trailing_silence_ms >= 160
                  and c.voiced >= gate.cfg.min_enroll_ms * 32):
                gate.prepare_full(c)
            if ev.kind == "speech_limit":
                gate.timeout(c)
            elif ev.kind == "speech_partial" and c.local and (not c.partial or c.partial.done()):
                c.partial = asyncio.create_task(self._candidate_partial(c, ev.pcm))
            elif ev.kind == "speech_end":
                gate.current = None
                c.trace.end = time.monotonic()
                timing.mark("vad_end", audio_ms=ev.duration_ms, silence_ms=ev.trailing_silence_ms)
                if c.partial:
                    c.partial.cancel()
                c.audio = ev.pcm
                c.ended.set()

    async def _start_voice(self, text: str) -> None:
        await self._start_task(text, source="voice")

    def _now(self) -> float:
        return round(time.monotonic() - self._t0, 6)

    def next_cmd_id(self) -> str:
        self._cmd_serial += 1
        return f"c_{self._cmd_serial:012d}"

    def _resolved_target(self) -> str:
        return normalize_device_target(self.runtime.cfg.agent.device_target, platform_override=sys.platform)

    def _capture_local_target(self, *, max_edge: int, jpeg_quality: int, seq: int) -> ScreenFrame:
        target = self._resolved_target()
        if target == "macos":
            return capture_macos_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
        cfg_a = self.runtime.cfg.agent
        return capture_platform_screen(
            target=target,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            seq=seq,
            adb_serial=cfg_a.adb_serial,
            adb_path=cfg_a.adb_path,
        )

    def _provide_latest_frame(self, seq: int) -> ScreenFrame:
        max_edge = max(640, self.runtime.cfg.agent.watch_max_edge)
        quality = getattr(self.runtime.cfg.agent, "jpeg_quality", 48)
        target = self._resolved_target()
        if target != "android" and self.latest_app_frame is not None:
            f = self.latest_app_frame
            f = SkyDiveRuntime._downscale_frame(f, max_edge)
            return ScreenFrame(
                jpeg_bytes=f.jpeg_bytes,
                width=f.width,
                height=f.height,
                seq=seq,
                ts=f.ts,
                mime_type=f.mime_type,
            )
        can_local = (target == "android") or (target == "macos" and sys.platform == "darwin") or (target == "windows" and sys.platform == "win32")
        if can_local and not self.runtime.cfg.agent.dry_run:
            try:
                return self._capture_local_target(
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
            except Exception as exc:
                print(f"[SCREEN] Local {target} capture fallback failed: {exc}", flush=True)
        # Fallback synthetic empty frame only if neither App nor local device capture succeeded
        im = Image.new("RGB", (896, 560), (24, 28, 36))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=60)
        return ScreenFrame(jpeg_bytes=buf.getvalue(), width=896, height=560, seq=seq)

    async def _capture_fresh_frame(self, seq: int) -> ScreenFrame | None:
        """Request a pull-based fresh screenshot from the App or connected Android phone."""
        if self.runtime.cfg.agent.dry_run:
            return None
        t_cf0 = time.perf_counter()
        if self._resolved_target() == "android":
            max_edge = max(640, self.runtime.cfg.agent.watch_max_edge)
            quality = getattr(self.runtime.cfg.agent, "jpeg_quality", 55)
            try:
                res_android = await asyncio.to_thread(
                    self._capture_local_target,
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
                confirm_ms = round((time.perf_counter() - t_cf0) * 1000.0, 1)
                await self.emit(
                    "frame.confirmed",
                    request_id="adb_pull",
                    seq=res_android.seq,
                    ok=True,
                    confirm_frame_ms=confirm_ms,
                )
                return res_android
            except Exception as exc:
                print(f"[SCREEN] Android fresh post-action capture failed: {exc}", flush=True)
                await self.emit(
                    "frame.confirmed",
                    request_id="adb_pull",
                    seq=seq,
                    ok=False,
                    confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
                )
                return None
        if "fresh_frame" not in self.client_capabilities:
            return None
        loop = asyncio.get_running_loop()
        req_id = "fr_" + uuid.uuid4().hex[:16]
        fut: asyncio.Future[ScreenFrame | None] = loop.create_future()
        self._fresh_frame_futures[req_id] = fut
        try:
            await self.emit("media.frame.request", request_id=req_id)
            fresh = await asyncio.wait_for(fut, timeout=0.9)
            await self.emit(
                "frame.confirmed",
                request_id=req_id,
                seq=fresh.seq if fresh is not None else seq,
                ok=fresh is not None,
                confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
            )
            return fresh
        except TimeoutError:
            print("[SCREEN] On-demand fresh frame request timed out; falling back", flush=True)
            await self.emit(
                "frame.confirmed",
                request_id=req_id,
                seq=seq,
                ok=False,
                confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
            )
            return None
        except Exception as exc:
            print(f"[SCREEN] On-demand fresh frame request failed: {exc}", flush=True)
            return None
        finally:
            self._fresh_frame_futures.pop(req_id, None)

    async def emit(self, kind: str, **data: Any) -> None:
        if kind == "ink.draw":
            is_draw = data.get("shape") != "clear"
            self._has_emitted_ink = is_draw
            if is_draw:
                self._utterance_emitted_ink = True
            else:
                self._utterance_emitted_ink = False
        envelope = {
            "type": kind,
            "id": "evt_" + uuid.uuid4().hex[:20],
            "session": self.session_id,
            "ts": self._now(),
            "data": data,
        }
        trace = timing.current.get()
        intent = self.runtime.intent
        epoch = intent.execution_epoch if intent else 0
        async with self._send_lock:
            if intent and kind in ("computer.commands", "say", "ink.draw"):
                intent.check_send(epoch)
                if kind == "computer.commands":
                    timing.mark("action_send", epoch=epoch, action_id=intent.action_id)
            if trace is not None and kind in ("live.transcript", "computer.commands", "say", "ink.draw"):
                envelope.update(trace_id=trace.trace_id, sent_mono_ns=time.monotonic_ns())
            await self.ws.send_text(json.dumps(envelope, allow_nan=False))

    async def set_label(self, label: str, detail: str | None = None) -> None:
        if label != self.status_label or detail != self.status_detail:
            self.status_label = label
            self.status_detail = detail
            d: dict[str, Any] = {"label": label}
            if detail:
                d["detail"] = detail
            await self.emit("computer.label.updated", **d)

    async def request_cmd(self, cmd_id: str, item: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            await self.emit("computer.commands", cmds=[item], frame_seq=item.get("frame_seq"))
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            return None
        finally:
            self._pending.pop(cmd_id, None)

    def _resolve(self, key: str, value: Any) -> None:
        fut = self._pending.get(key)
        if fut is not None and not fut.done():
            fut.set_result(value)

    def consume_asr_elapsed_ms(self) -> float | None:
        val = self._pending_asr_elapsed_ms
        self._pending_asr_elapsed_ms = None
        return round(float(val), 1) if isinstance(val, (int, float)) and val >= 0 else None

    def mark_fast_said(self) -> None:
        self._step_fast_said = True

    def append_task_note(self, note: str) -> None:
        if self._active_task_id and self._active_task_id in self._tasks:
            self._tasks[self._active_task_id]["notes"].append(note)

    async def _close_active_tasks(
        self,
        final_state: str = "stopped",
        *,
        outcome: str | None = None,
        reason: str | None = None,
    ) -> None:
        eff_outcome = outcome or ("completed" if final_state == "done" else "cancelled")
        closed_ids: list[str] = []

        async def _finalize_rec(tid: str, rec: dict[str, Any]) -> None:
            rec["state"] = final_state
            rec["outcome"] = eff_outcome
            if reason:
                rec["reason"] = reason
            await self.emit("task.updated", **rec)
            await self.emit(
                "task.outcome",
                task_id=tid,
                state=final_state,
                outcome=eff_outcome,
                reason=reason,
            )

        if self._active_task_id and self._active_task_id in self._tasks:
            rec = self._tasks[self._active_task_id]
            if rec.get("state") == "active":
                await _finalize_rec(self._active_task_id, rec)
                closed_ids.append(self._active_task_id)
        for tid, rec in list(self._tasks.items()):
            if tid not in closed_ids and rec.get("state") == "active":
                await _finalize_rec(tid, rec)
        self._active_task_id = None

    async def _on_runtime_event(self, ev: EngineEvent) -> None:
        try:
            if ev.type == "task.started":
                self._step_fast_said = False
                if ev.data.get("source") == "voice_interrupt":
                    await self._close_active_tasks("stopped", outcome="superseded", reason="voice_interrupt")
                    self._task_serial += 1
                    self._active_task_id = str(self._task_serial)
                    rec = dict(task_id=self._active_task_id, title=ev.data["goal"], state="active", notes=[])
                    self._tasks[self._active_task_id] = rec
                    await self.emit("task.updated", **rec)
                if ev.data.get("source") == "screen_watch":
                    self._task_serial += 1
                    tid = str(self._task_serial)
                    self._active_task_id = tid
                    rec = {"task_id": tid, "title": str(ev.data.get("goal") or "Proactive assist"), "state": "active", "notes": []}
                    self._tasks[tid] = rec
                    await self.emit("task.updated", **rec)
                await self.set_label("Working", detail="Action")
            elif ev.type == "action.emit":
                verb = str(ev.data.get("verb") or "").lower()
                if verb not in ("noop", "wait", "done"):
                    timing.mark("action_start", step=ev.data.get("step"), reply=verb == "say")
                print(f"[FAST step={ev.data.get('step')}] {ev.data.get('raw')}", flush=True)
                if self.runtime._state == "watching":
                    if verb == "noop":
                        self._consecutive_watch_noops += 1
                    else:
                        self._consecutive_watch_noops = 0
                if verb != "noop":
                    await self.set_label("Working", detail="Action")
            elif ev.type == "action.result":
                if ev.data.get("verb") not in ("noop", "wait", "done"):
                    timing.mark("action_end", step=ev.data.get("step"), ok=ev.data.get("ok"),
                                simulated=ev.data.get("simulated"), elapsed_ms=ev.data.get("elapsed_ms"))
            elif ev.type == "reflection.started":
                timing.mark("reflect_start", step=ev.data.get("step"))
                await self.set_label("Working", detail="Planning")
            elif ev.type == "history.recalling":
                await self.set_label("Working", detail="Search")
            elif ev.type == "history.recalled":
                print(
                    f"[RECALL step={ev.data.get('step')}] range={ev.data.get('range')} "
                    f"lines={ev.data.get('matched_lines')} frames={ev.data.get('attached_frames')}",
                    flush=True,
                )
                self.append_task_note(f"Memory recall ({ev.data.get('range')}, {ev.data.get('attached_frames')} frames)")
                await self.set_label("Working", detail="Planning")
            elif ev.type == "bash.started":
                await self.set_label("Working", detail="Tool")
            elif ev.type == "bash.result":
                cmd_head = str(ev.data.get("command") or "").strip().splitlines()[0][:60]
                print(
                    f"[BASH step={ev.data.get('step')}] rc={ev.data.get('exit_code')} "
                    f"{ev.data.get('elapsed_ms')}ms cmd={cmd_head!r}",
                    flush=True,
                )
                self.append_task_note(f"Bash (rc={ev.data.get('exit_code')}): {cmd_head}")
                await self.set_label("Working", detail="Planning")
            elif ev.type == "reflection.json":
                timing.mark("reflect_end", step=ev.data.get("step"), elapsed_ms=ev.data.get("elapsed_ms"))
                dec = ev.data.get("decision") or {}
                plan = str(dec.get("next_action_plan") or "").strip()
                print(
                    f"[REFLECT step={ev.data.get('step')}] {ev.data.get('elapsed_ms')}ms "
                    f"done={dec.get('task_completed')} cont={dec.get('should_continue')} "
                    f"plan={plan[:100]!r}",
                    flush=True,
                )
                if plan:
                    self.append_task_note(plan)
                self._step_fast_said = False
                if dec.get("should_continue") and not dec.get("task_completed"):
                    await self.set_label("Working", detail="Action")
            elif ev.type == "task.completed":
                status = str(ev.data.get("status", "completed"))
                timing.mark("task_end", completed=status == "completed", steps=ev.data.get("total_steps"))
                if status in ("early_acted", "early_noop"):
                    if self.runtime._state != "running" and self._asr_in_flight == 0:
                        await self.set_label("Listening" if self.live_on else "Idle")
                    return
                outcome_map = {
                    "completed": "completed",
                    "max_steps": "max_steps",
                    "paused": "paused",
                    "error": "error",
                    "stopped": "cancelled",
                }
                mapped_outcome = outcome_map.get(status, status)
                await self._close_active_tasks(
                    "done" if status == "completed" else "stopped",
                    outcome=mapped_outcome,
                    reason=status,
                )
                await self.set_label("Listening" if self.live_on else "Idle")
            elif ev.type == "task.stopped":
                stop_reason = str(ev.data.get("reason") or "user_stop")
                stop_outcome = (
                    "superseded"
                    if stop_reason in ("superseded_by_new_input", "superseded_by_partial_speech", "superseded_by_instant_partial")
                    else "cancelled"
                )
                await self._close_active_tasks("stopped", outcome=stop_outcome, reason=stop_reason)
                if stop_reason not in ("superseded_by_new_input", "superseded_by_partial_speech"):
                    await self.set_label("Listening" if self.live_on else "Paused")
            elif ev.type == "error":
                stage = str(ev.data.get("stage", "runtime"))
                msg = str(ev.data.get("message") or "Unknown error")[:200]
                print(f"[ERROR] {stage}: {msg}", flush=True)
                await self.emit("error", code=stage, message=msg)
                if ev.data.get("goal") is not None or self.runtime.is_idle:
                    await self._close_active_tasks("stopped", outcome="error", reason=f"{stage}:{msg[:80]}")
                    await self.set_label("Listening" if self.live_on else "Idle")
        except Exception:
            pass

    async def _start_task(self, text: str, *, source: str) -> None:
        goal = text.strip()
        if not goal:
            return
        started = time.monotonic()
        early_wait_ms = frame_wait_ms = 0.0
        self._watch_paused_by_escape = False
        self._consecutive_watch_noops = 0
        # If an early-action preparatory step from THIS utterance is nearly done, let it land cleanly
        # (up to 0.6s) so its newly opened app/frame is ready for the final utterance.
        if (
            self.runtime._state == "early_acting"
            and self.runtime._active_task is not None
            and not self.runtime._active_task.done()
        ):
            try:
                await asyncio.wait_for(asyncio.shield(self.runtime._active_task), timeout=0.6)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                pass
            early_wait_ms = timing.elapsed(started)
        if source != "voice":
            self._pending_asr_elapsed_ms = None
        # Stop any previous active task/watch FIRST so its `task.stopped` closes the OLD task_id, not the new one!
        stopping = time.monotonic()
        if not self.runtime.is_idle and not (
            self.runtime.intent and source == "voice" and self.runtime._state == "idle"
        ):
            await self.runtime.stop_current(reason="superseded_by_new_input")
        await self._close_active_tasks("stopped", outcome="superseded", reason="superseded_by_new_input")
        stop_ms = timing.elapsed(stopping)
        # Never wipe ink that was JUST drawn mid-speech during this exact same voice utterance!
        keep_utterance_ink = (source == "voice" and self._utterance_emitted_ink)
        if self._has_emitted_ink and not keep_utterance_ink and not match_instant_clear(goal):
            await self.emit("ink.draw", shape="clear", params={})
        self._utterance_emitted_ink = False
        # Only wait for App ScreenCaptureKit frame on non-macOS or dry-run; on macOS live drive,
        # local capture_macos_screen grabs the Retina screen in ~70ms without a 1.5s stall!
        if (
            self.latest_app_frame is None
            and (self._resolved_target() not in ("android",) and sys.platform not in ("darwin", "win32") or self.runtime.cfg.agent.dry_run)
            and not match_instant_clear(goal)
        ):
            waiting = time.monotonic()
            try:
                await asyncio.wait_for(self._frame_ready.wait(), timeout=0.4)
            except TimeoutError:
                pass
            frame_wait_ms = timing.elapsed(waiting)
        self._task_serial += 1
        tid = str(self._task_serial)
        self._active_task_id = tid
        rec = {"task_id": tid, "title": goal, "state": "active", "notes": []}
        self._tasks[tid] = rec
        await self.emit("task.updated", **rec)
        await self.set_label("Working", detail="Action")
        timing.mark("task_submit", prepare_ms=timing.elapsed(started), early_wait_ms=early_wait_ms,
                    stop_ms=stop_ms, frame_wait_ms=frame_wait_ms)
        await self.runtime.submit_text(goal, source=source, wait=False)

    def _cancel_partial_asr(self) -> None:
        t = self._partial_asr_task
        if t is not None and not t.done():
            t.cancel()
        self._partial_asr_task = None

    def _cancel_streaming_asr(self, *, close_standby: bool = False) -> None:
        self._asr_stream_queue = None
        t = self._asr_stream_task
        if t is not None and not t.done():
            t.cancel()
        self._asr_stream_task = None
        if close_standby and hasattr(self.runtime.asr, "close_standby"):
            asyncio.create_task(self.runtime.asr.close_standby())  # type: ignore[attr-defined]

    async def _handle_partial_transcript(self, partial: str, elapsed_ms: float, gen: int) -> None:
        if gen != self._utterance_gen or not self.runtime.vad.in_speech:
            return
        partial = partial.strip()
        if not partial or _is_voice_filler(partial) or partial == self._last_partial_text:
            return
        self._last_partial_text = partial
        intent = self.runtime.intent
        if intent and self._voice_id is not None:
            item = intent.pending.get(self._voice_id)
            if item and item.text is None:
                item.partials = [*item.partials[-2:], partial]
        trace = timing.current.get()
        if trace is not None and not trace.first_partial:
            trace.first_partial = True
            timing.mark("first_partial")
        print(f"[ASR PARTIAL] {elapsed_ms:.0f}ms -> {partial!r}", flush=True)
        await self.emit("live.transcript", role="user", text=partial, final=False)
        if intent and (intent.running or self._voice_id not in intent.pending):
            return

        cleaned_len = len(partial.strip("。，！？,.!?…~～、 "))
        cfg_a = self.runtime.cfg.agent
        has_instant = match_instant_partial_prep(partial) is not None
        if (
            cfg_a.early_action_on_partial
            and (
                has_instant
                or (
                    not _is_incomplete_partial_prefix(partial)
                    and cleaned_len >= max(cfg_a.early_action_min_chars, 5 if self._early_attempt_count == 0 else cfg_a.early_action_min_chars)
                    and self._early_acted_count < cfg_a.early_action_max_per_utterance
                    and (self._early_attempt_count == 0 or (cleaned_len - self._last_early_partial_len) >= 4)
                )
            )
        ):
            self._early_attempt_count += 1
            self._last_early_partial_len = cleaned_len
            if self.runtime._state == "running":
                self.runtime.push_live_stream_update(speech=partial, frame=self.latest_app_frame)
            else:
                async def _dispatch_early(p_text: str) -> None:
                    try:
                        if intent and (gen != self._utterance_gen or intent.running or self._voice_id not in intent.pending):
                            return
                        res = await self.runtime.submit_partial_speech(p_text, wait=False)
                        if res.get("status") in ("early_acted", "early_started"):
                            self._early_acted_count += 1
                            print(
                                f"[EARLY ACTION] Speculative step #{self._early_acted_count} ({res.get('status')}) on partial: {p_text!r}",
                                flush=True,
                            )
                    except Exception as exc_e:
                        print(f"[EARLY ACTION WARN] {exc_e}", flush=True)

                # Fire asynchronously so subsequent mid-sentence partial ASR chunks are NEVER blocked by open_app/open_url!
                with timing.bind(trace, partial=True):
                    asyncio.create_task(_dispatch_early(partial))

    async def _handle_final_transcript(
        self, transcript: str, elapsed_ms: float, utterance_id: int | None = None
    ) -> None:
        transcript = transcript.strip()
        accepted = bool(transcript) and not _is_voice_filler(transcript)
        intent = self.runtime.intent
        if intent:
            if intent.closed:
                return
            number = utterance_id if utterance_id is not None else intent.reserve()
            item = intent.pending.get(number)
            if not item or item.text is not None:
                timing.mark("intent_stale", utterance_id=number)
                return
            control = transcript.lower().strip("。，！？,.!?…~～、 ")
            if is_stop(transcript):
                self._watch_paused_by_escape = True
                await self.runtime.stop_current("user_stop")
                return
            if re.fullmatch(r"[嗯啊呃哦唉，、 ]+", control):
                accepted = False
            timing.mark("asr_result", accepted=accepted, engine_elapsed_ms=elapsed_ms, utterance_id=number)
            intent.submit(number, transcript if accepted else "")
            if accepted:
                self._pending_asr_elapsed_ms = float(elapsed_ms)
                await self.emit("live.transcript", role="user", text=transcript, final=True)
            return
        timing.mark("asr_result", accepted=accepted, engine_elapsed_ms=elapsed_ms)
        print(f"[ASR] {elapsed_ms:.0f}ms -> {transcript!r}", flush=True)
        if accepted:
            self._pending_asr_elapsed_ms = float(elapsed_ms)
            await self.emit("live.transcript", role="user", text=transcript, final=True)
            await self._start_task(transcript, source="voice")
        else:
            if transcript:
                print(f"[ASR] Ignored filler noise: {transcript!r}", flush=True)
            self.runtime.set_soft_pause(False)
            await self.set_label("Listening" if self.live_on else "Idle")

    def _start_streaming_asr(self, initial_pcm: bytes, gen: int) -> None:
        """Claim the pre-warmed standby ASR connection and stream this utterance live."""
        intent = self.runtime.intent
        number = self._voice_id
        if not intent or self._asr_stream_queue is not None:
            self._cancel_streaming_asr()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        if initial_pcm:
            queue.put_nowait(initial_pcm)
        self._asr_stream_queue = queue
        self._asr_in_flight += 1

        async def _run_stream() -> None:
            stream: Any = None
            sender_task: asyncio.Task[None] | None = None
            try:
                stream = await self.runtime.asr.open_stream(self.runtime.cfg.vad.sample_rate)  # type: ignore[attr-defined]

                async def _sender() -> None:
                    first = True
                    while True:
                        chunk = await queue.get()
                        if chunk is None:
                            await stream.finish()
                            timing.mark("asr_end_sent")
                            return
                        await stream.send_chunk(chunk)
                        if first:
                            first = False
                            timing.mark("asr_first_chunk", queued_chunks=queue.qsize())

                sender_task = asyncio.create_task(_sender())
                async for text, is_final, elapsed_ms in stream.events():
                    if not is_final:
                        await self._handle_partial_transcript(text, elapsed_ms, gen)
                    else:
                        await self._handle_final_transcript(text, elapsed_ms, number)
                        break
                await sender_task
            except asyncio.CancelledError:
                timing.mark("stream_cancelled")
                if stream is not None:
                    await stream.cancel()
                raise
            except Exception as exc:
                timing.mark("stream_error")
                self.runtime.set_soft_pause(False)
                print(f"[ASR STREAM ERROR] {exc}", flush=True)
                await self.emit(
                    "error",
                    code="audio",
                    message=f"Voice transcription unavailable: {str(exc)[:100]}",
                )
                await self.set_label("Listening" if self.live_on else "Idle")
            finally:
                if sender_task is not None and not sender_task.done():
                    sender_task.cancel()
                    await asyncio.gather(sender_task, return_exceptions=True)
                if self._asr_stream_queue is queue:
                    self._asr_stream_queue = None
                if intent and number in intent.pending and intent.pending[number].text is None:
                    intent.submit(number, "")
                self._asr_in_flight = max(0, self._asr_in_flight - 1)

        t = asyncio.create_task(_run_stream())
        if number in self._continuous_ids:
            self._continuous_ids[number] = t
            t.add_done_callback(lambda _: self._continuous_ids.pop(number, None))
        self._asr_stream_task = t
        self._asr_tasks.add(t)
        t.add_done_callback(self._asr_tasks.discard)

    def _feed_streaming_asr(self, pcm16k: bytes) -> None:
        if self._asr_stream_queue is not None and pcm16k:
            self._asr_stream_queue.put_nowait(pcm16k)

    def _finish_streaming_asr(self) -> bool:
        queue = self._asr_stream_queue
        if queue is None:
            return False
        self._asr_stream_queue = None
        queue.put_nowait(None)
        return True

    def _spawn_partial_asr_job(self, pcm16k: bytes, gen: int) -> None:
        if self._partial_asr_task is not None and not self._partial_asr_task.done():
            return

        async def _run_partial() -> None:
            try:
                asr_ev = await self.runtime.asr.transcribe(pcm16k, 16000)
                await self._handle_partial_transcript(asr_ev.text, asr_ev.elapsed_ms, gen)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[ASR PARTIAL WARN] {exc}", flush=True)

        t = asyncio.create_task(_run_partial())
        self._partial_asr_task = t

    def _spawn_asr_job(self, pcm16k: bytes, number: int | None = None) -> None:
        self._asr_in_flight += 1
        intent = self.runtime.intent
        if intent and number is None:
            number = intent.reserve()

        async def _run() -> None:
            try:
                timing.mark("batch_start")
                asr_ev = await self.runtime.asr.transcribe(pcm16k, 16000)
                await self._handle_final_transcript(asr_ev.text, asr_ev.elapsed_ms, number)
            except asyncio.CancelledError:
                timing.mark("batch_cancelled")
                raise
            except Exception as exc:
                timing.mark("batch_error")
                self.runtime.set_soft_pause(False)
                print(f"[ASR ERROR] {exc}", flush=True)
                await self.emit(
                    "error",
                    code="audio",
                    message=f"Voice transcription unavailable: {str(exc)[:100]}",
                )
                await self.set_label("Listening" if self.live_on else "Idle")
            finally:
                if intent and number in intent.pending and intent.pending[number].text is None:
                    intent.submit(number, "")
                self._asr_in_flight = max(0, self._asr_in_flight - 1)

        t = asyncio.create_task(_run())
        if number in self._continuous_ids:
            self._continuous_ids[number] = t
            t.add_done_callback(lambda _: self._continuous_ids.pop(number, None))
        self._asr_tasks.add(t)
        t.add_done_callback(self._asr_tasks.discard)

    async def handle_binary(self, raw: bytes) -> None:
        if len(raw) < MEDIA_HEADER.size:
            return
        kind, ts, seq = MEDIA_HEADER.unpack_from(raw)
        if not math.isfinite(ts) or ts < 0:
            return
        payload = raw[MEDIA_HEADER.size :]

        if kind == 1:
            # Ignore host desktop App ScreenCaptureKit stream while controlling an Android phone via ADB
            if self._resolved_target() == "android":
                return
            # ScreenCaptureKit JPEG frame
            try:
                with Image.open(BytesIO(payload)) as im:
                    w, h = im.size
            except Exception:
                return
            frame = ScreenFrame(jpeg_bytes=payload, width=w, height=h, seq=seq)
            self._app_frames_by_seq[seq] = frame
            if len(self._app_frames_by_seq) > 64:
                for old_seq in sorted(self._app_frames_by_seq)[:-64]:
                    self._app_frames_by_seq.pop(old_seq, None)
            if seq >= self.latest_app_seq:
                self.latest_app_seq = seq
                self.latest_app_frame = frame
                self._last_app_frame_at = time.monotonic()
            self._frame_ready.set()
            return

        if kind == 2:
            # 24 kHz mono PCM16 from App MicStreamer
            if len(payload) % 2:
                return
            if self.live_on:
                if self.speaker.enabled and not self.speaker.model:
                    return
                pcm16k = resample_pcm16(payload, 24000, self.runtime.cfg.vad.sample_rate)
                if not self._audio_logged_nonzero:
                    from ..audio.vad import rms_dbfs
                    db = rms_dbfs(pcm16k)
                    if db > -90.0:
                        self._audio_logged_nonzero = True
                        print(f"[AUDIO] Live mic stream active (rms={db:.1f} dBFS)", flush=True)
                # Filter before speech_start can pause actions or replace a pending ASR stream.
                interrupting = not self.runtime.is_idle or self._asr_in_flight > 0
                for ev in self.runtime.vad.feed(pcm16k, interrupting=interrupting):
                    if self.speaker.enabled:
                        self._speaker_audio(ev)
                        continue
                    if ev.kind == "speech_start":
                        self._voice_trace = timing.VoiceTrace()
                        with timing.bind(self._voice_trace):
                            if self.runtime.intent:
                                self._voice_id = self.runtime.intent.reserve()
                                self._continuous_ids[self._voice_id] = None
                            timing.mark("vad_start", preroll_ms=ev.duration_ms,
                                        engine=getattr(self.runtime.asr, "name", "").partition(":")[0],
                                        streaming=getattr(self.runtime.asr, "supports_streaming", False),
                                        siada_llm=self.runtime.cfg.llm.source == "siada")
                        self._utterance_gen += 1
                        self._last_partial_text = ""
                        self._early_acted_count = 0
                        self._early_attempt_count = 0
                        self._last_early_partial_len = 0
                        self._utterance_emitted_ink = False
                        self._cancel_partial_asr()
                        print(f"[VAD] speech_start prob={ev.speech_prob}", flush=True)
                        # Instantly soft-pause pending GUI clicks (both user tasks and proactive screen watch!)
                        if not self.runtime.intent and self.runtime._state in ("running", "watching"):
                            self.runtime.set_soft_pause(True)
                        await self.emit("live.activity", who="user", active=True)
                        await self.set_label("Listening")
                        if getattr(self.runtime.asr, "supports_streaming", False):
                            with timing.bind(self._voice_trace):
                                self._start_streaming_asr(ev.pcm, self._utterance_gen)
                    elif ev.kind == "speech_chunk":
                        self._feed_streaming_asr(ev.pcm)
                    elif ev.kind == "speech_partial":
                        if self._asr_stream_queue is None:
                            with timing.bind(self._voice_trace, partial=True):
                                self._spawn_partial_asr_job(ev.pcm, self._utterance_gen)
                    elif ev.kind == "speech_end":
                        trace, self._voice_trace = self._voice_trace, None
                        if trace is not None:
                            trace.end = time.monotonic()
                            with timing.bind(trace):
                                timing.mark("vad_end", audio_ms=ev.duration_ms,
                                            silence_ms=ev.trailing_silence_ms,
                                            queued_chunks=self._asr_stream_queue.qsize() if self._asr_stream_queue else None)
                        self._utterance_gen += 1
                        self._cancel_partial_asr()
                        print(f"[VAD] speech_end duration={ev.duration_ms:.0f}ms bytes={len(ev.pcm)}", flush=True)
                        await self.emit("live.activity", who="user", active=False)
                        if not self._finish_streaming_asr():
                            with timing.bind(trace):
                                self._spawn_asr_job(ev.pcm, self._voice_id)
                        self._voice_id = None
            else:
                if self.runtime.intent and not self._ptt_audio:
                    self._ptt_id = self.runtime.intent.reserve()
                if len(self._ptt_audio) + len(payload) <= 24000 * 2 * 120:
                    self._ptt_audio.extend(payload)

    async def handle_json(self, raw_text: str) -> None:
        try:
            event = json.loads(raw_text)
        except json.JSONDecodeError:
            await self.emit("error", code="protocol", message="invalid JSON")
            return
        etype = event.get("type")
        d = event.get("data")
        if not isinstance(d, dict):
            return

        if etype == "session.create":
            modes = d.get("modes") or []
            displays = d.get("displays") or []
            self.modes = MODES.intersection(modes) | {"drive", "dry-run"}
            self.drive_consent = True
            req_mode = str(d.get("mode") or "drive")
            self.mode = req_mode if req_mode in self.modes else "drive"
            self.runtime.cfg.agent.dry_run = self.mode == "dry-run"
            if self.mode == "dry-run":
                self.runtime.cfg.agent.allow_slow_bash = False
            if displays and isinstance(displays[0], dict) and isinstance(displays[0].get("id"), int):
                self.display_id = displays[0]["id"]
            target = d.get("target_app")
            self.target_app = target.strip() if isinstance(target, str) and target.strip() else None
            caps = d.get("capabilities")
            if isinstance(caps, list):
                self.client_capabilities = {str(c) for c in caps if isinstance(c, str)}
            if isinstance(d.get("live"), bool):
                self.live_on = d["live"]
                if not self.live_on:
                    self.status_label = "Paused"

            preference = d.get("speaker_filter_enabled", self.runtime.cfg.speaker.enabled)
            if type(preference) is not bool:
                await self.emit("error", code="protocol", message="Invalid speaker preference")
                return
            await self.emit(
                "session.created", capabilities=["speaker_filter_v1"],
                session=self.session_id,
                brain="skydive-agent/0.1",
                provider=f"{self.runtime.cfg.llm.dialect}:{self.runtime.cfg.llm.model}",
                decider=f"low-think-json({self.runtime.cfg.llm.reflect_reasoning_effort})",
            )
            await self.emit("computer.label.updated", label=self.status_label)
            if preference or "speaker_filter_v1" in self.client_capabilities or "speaker_filter_enabled" in d:
                await self._configure_speaker(preference, 0)
            return

        if etype in ("speaker.configure", "speaker.reset"):
            request = d.get("request_id")
            reset = etype == "speaker.reset"
            enabled = self.speaker.enabled if reset else d.get("enabled")
            if type(request) is not int or request <= self._speaker_request or type(enabled) is not bool:
                await self.emit("error", code="protocol", message="Invalid speaker request")
                return
            await self._configure_speaker(enabled, request, reset)
            return

        if etype == "media.frame.meta":
            if self._resolved_target() == "android":
                return
            if isinstance(d.get("display"), int):
                self.display_id = d["display"]
            await self._maybe_trigger_screen_watch(d)
            return

        if etype == "media.frame.result":
            req_id = d.get("request_id")
            fut = self._fresh_frame_futures.get(req_id) if isinstance(req_id, str) else None
            if fut is not None and not fut.done():
                seq_num = d.get("seq")
                frame: ScreenFrame | None = None
                if d.get("ok") is True and isinstance(seq_num, int):
                    frame = self._app_frames_by_seq.pop(seq_num, None)
                    if frame is None and self.latest_app_seq == seq_num:
                        frame = self.latest_app_frame
                fut.set_result(frame)
            return

        if etype == "client.state":
            self.client_state.update(d)
            if "drive_consent" in d:
                self.drive_consent = d["drive_consent"] is True
                if not self.drive_consent and self.mode == "drive":
                    await self.runtime.stop_current(reason="drive_consent_revoked")
                    self.mode = "dry-run"
                    self.runtime.cfg.agent.dry_run = True
            return

        if etype == "input.text.append":
            text = str(d.get("text") or "").strip()
            if text:
                await self._start_task(text, source="text")
            return

        if etype == "input.audio.end":
            if not self._ptt_audio:
                return
            trace = timing.VoiceTrace()
            trace.end = trace.start
            pcm24k = bytes(self._ptt_audio)
            self._ptt_audio.clear()
            await self.set_label("Working", detail="Action")
            pcm16k = resample_pcm16(pcm24k, 24000, self.runtime.cfg.vad.sample_rate)
            with timing.bind(trace):
                timing.mark("ptt_end", audio_ms=len(pcm24k) / 48,
                            engine=getattr(self.runtime.asr, "name", "").partition(":")[0])
                self._spawn_asr_job(pcm16k, self._ptt_id)
                self._ptt_id = None
            return

        if etype == "live.start":
            self.live_on = True
            self._watch_paused_by_escape = False
            self.runtime.vad.reset()
            if self.speaker.enabled and self._speaker_reason != "loading":
                self._speaker_changed("resumed" if self.speaker.model else self._speaker_reason)
            if hasattr(self.runtime.asr, "prewarm"):
                asyncio.create_task(self._prewarm_asr())
            asr_label = getattr(self.runtime.asr, "name", self.runtime.cfg.asr.model.split("/")[-1])
            await self.emit(
                "live.state",
                on=True,
                provider=f"skydive:{self.runtime.vad.backend_name}+{asr_label}",
                fps=1.0,
            )
            await self.set_label("Listening")
            return

        if etype == "live.stop":
            self.live_on = False
            self._pause_speaker()
            self._utterance_gen += 1
            self._cancel_partial_asr()
            self._cancel_streaming_asr(close_standby=True)
            self.runtime.vad.reset()
            for t in list(self._asr_tasks):
                t.cancel()
            if self.runtime.intent and self._voice_id in self.runtime.intent.pending:
                self.runtime.intent.submit(self._voice_id, "")
                self._continuous_ids.pop(self._voice_id, None)
                self._voice_id = None
            if d.get("stop_task") is True:
                await self.runtime.stop_current(reason="live_stop")
                await self._close_active_tasks("stopped", outcome="cancelled", reason="live_stop")
            elif self.runtime._state == "watching":
                await self.runtime.stop_current(reason="live_stop")
            await self.emit("live.state", on=False)
            await self.set_label("Idle")
            return

        if etype == "computer.command.results":
            for r in d.get("results") or []:
                if isinstance(r, dict) and isinstance(r.get("cmd_id"), str):
                    self._resolve(r["cmd_id"], r)
            return

        if etype == "confirm.reply":
            if isinstance(d.get("confirm_id"), str):
                self._resolve(d["confirm_id"], d.get("approved") is True)
            return

        if etype == "ax.result":
            if isinstance(d.get("query_id"), str):
                self._resolve(d["query_id"], d)
            return

        if etype == "computer.input.nack":
            scope = str(d.get("scope", "user"))
            self._watch_paused_by_escape = True
            reset_context = scope == "user"
            if reset_context:
                self._utterance_gen += 1
                self._cancel_partial_asr()
                self._cancel_streaming_asr()
                for task in list(self._asr_tasks):
                    task.cancel()
                self.runtime.vad.reset()
                self._voice_trace = None
                if self._voice_id is not None:
                    self._continuous_ids.pop(self._voice_id, None)
                self._voice_id = None
                self._ptt_audio.clear()
                self._ptt_id = None
            await self.runtime.stop_current(reason=f"nack:{scope}", reset_context=reset_context)
            await self._close_active_tasks("stopped", outcome="cancelled", reason=f"nack:{scope}")
            if scope == "escape":
                if self.live_on:
                    self.live_on = False
                    self._pause_speaker()
                    self.runtime.vad.reset()
                    await self.emit("live.state", on=False)
                await self.set_label("Paused")
            else:
                await self.set_label("Listening" if self.live_on else "Idle")
            return

        if etype in ("task.activate", "task.dismiss", "task.finish"):
            tid = str(d.get("task_id", ""))
            rec = self._tasks.get(tid)
            if not rec:
                return
            await self.runtime.stop_current(reason=etype)
            if etype == "task.activate":
                await self._start_task(rec["title"], source="task_reactivate")
            else:
                rec["state"] = "stopped" if etype == "task.dismiss" else "done"
                await self.emit("task.updated", **rec)
            return

    async def _maybe_trigger_screen_watch(
        self,
        meta: dict[str, Any],
        *,
        frame_override: ScreenFrame | None = None,
    ) -> None:
        """Unified visual trigger: streams fast live updates into active loops OR starts reactive inference when idle."""
        ag = self.runtime.cfg.agent
        watch_frame = frame_override or self.latest_app_frame
        if watch_frame is None:
            return

        explicit_ratio = meta.get("change_ratio")
        if isinstance(explicit_ratio, (int, float)):
            ratio = max(0.0, min(1.0, float(explicit_ratio)))
            if ratio <= 0.0:
                return
        else:
            changed_rect = meta.get("changed_rect")
            if not (isinstance(changed_rect, list) and len(changed_rect) == 4):
                return
            w = int(meta.get("width") or watch_frame.width or 0)
            h = int(meta.get("height") or watch_frame.height or 0)
            if w <= 0 or h <= 0:
                return
            cw, ch = max(0, int(changed_rect[2])), max(0, int(changed_rect[3]))
            ratio = (cw * ch) / float(w * h)
        now = time.monotonic()

        # Active task: stream changed live frames at fast cadence (~6.5 FPS) into `wait` wakeup
        # and slow-thinking background frame archival without throttling to idle's slower interval.
        if not self.runtime.is_idle:
            if ratio < ag.active_stream_min_change_ratio:
                return
            if (now - self._last_live_frame_push_at) < ag.active_stream_min_interval_s:
                return
            self._last_live_frame_push_at = now
            self.runtime.push_live_stream_update(frame=watch_frame, change_ratio=ratio)
            return

        # Idle proactive screen watch: keep quiet unless Live is ON and change exceeds idle threshold.
        if not ag.proactive_screen_watch or not self.live_on or self._watch_paused_by_escape:
            return
        # Adaptive idle backoff: stay at full 0.6s/3% responsiveness whenever user recently spoke/typed
        # or live narration is active (`_consecutive_watch_noops < 3`). After repeated idle `noop`s during
        # normal browsing, throttle and then switch to silent zero-LLM HistoryStore archiving so context
        # never bloats to 70K+ tokens while Computer Memory (`recall_history`) retains 100% app history.
        if self._consecutive_watch_noops >= 6:
            if ratio >= 0.18 and (now - self._last_bg_archive_at) >= 5.0:
                self._last_bg_archive_at = now
                compact = SkyDiveRuntime._downscale_frame(watch_frame, ag.watch_max_edge)
                self.runtime._frame_seq += 1
                archived = ScreenFrame(
                    jpeg_bytes=compact.jpeg_bytes,
                    width=compact.width,
                    height=compact.height,
                    seq=self.runtime._frame_seq,
                    ts=compact.ts,
                    mime_type=compact.mime_type,
                )
                await asyncio.to_thread(self.runtime.history.save_frame, archived, "background_observe")
                self.runtime._latest_frame = archived
            return

        eff_min_ratio = max(ag.watch_min_change_ratio, 0.15) if self._consecutive_watch_noops >= 3 else ag.watch_min_change_ratio
        eff_min_interval = max(ag.watch_min_interval_s, 6.0) if self._consecutive_watch_noops >= 3 else ag.watch_min_interval_s
        if ratio < eff_min_ratio:
            return
        if (now - self._last_watch_at) < eff_min_interval:
            return

        # While user is speaking (ASR in flight), partial speech already carries live frames; avoid double-firing.
        if (self.runtime.vad.in_speech and not self.speaker.enabled) or self._asr_in_flight > 0:
            return

        if self.runtime.last_action_finished_at > 0 and (now - self.runtime.last_action_finished_at) < ag.watch_post_action_cooldown_s:
            return

        seq_num = int(meta.get("seq") or self.latest_app_seq)
        self._last_watch_at = now
        print(f"[WATCH] Screen changed {ratio * 100:.1f}% (seq={seq_num}) -> fast check", flush=True)
        await self.runtime.submit_screen_watch(watch_frame, change_ratio=ratio, wait=False)

    @staticmethod
    def _estimate_frame_diff_rect(
        prev_gray: np.ndarray | None,
        jpeg_bytes: bytes,
    ) -> tuple[np.ndarray, list[int], int, int, float]:
        """Compute changed bounding rect `[x, y, w, h]` AND true changed tile ratio `0.0...1.0`
        on a 64x36 grayscale grid while masking out row 0 (menu bar clock) and the bottom-center
        Floating Companion Bar area so MiniSkydive's own reply popups never self-trigger.
        """
        gw, gh = 64, 36
        with Image.open(BytesIO(jpeg_bytes)) as im:
            fw, fh = im.size
            small = np.asarray(im.convert("L").resize((gw, gh), Image.Resampling.BILINEAR), dtype=np.int16)
        if prev_gray is None or prev_gray.shape != small.shape:
            return small, [0, 0, 0, 0], fw, fh, 0.0
        diff = np.abs(small - prev_gray)
        diff[0, :] = 0  # mask top menu-bar clock row
        # Mask bottom-center Floating Bar & popup zone (y >= 76%, 22% <= x <= 78%) against self-triggering
        y_cut = int(gh * 0.76)
        x_lo, x_hi = int(gw * 0.22), int(gw * 0.78)
        diff[y_cut:, x_lo:x_hi] = 0
        ys, xs = np.where(diff >= 15)
        if xs.size == 0:
            return small, [0, 0, 0, 0], fw, fh, 0.0
        true_ratio = float(xs.size) / float((gh - 1) * gw)
        sx = fw / float(gw)
        sy = fh / float(gh)
        rx = max(0, int(math.floor(int(xs.min()) * sx)))
        ry = max(0, int(math.floor(int(ys.min()) * sy)))
        rw = min(fw - rx, max(1, int(math.ceil((int(xs.max()) - int(xs.min()) + 1) * sx))))
        rh = min(fh - ry, max(1, int(math.ceil((int(ys.max()) - int(ys.min()) + 1) * sy))))
        return small, [rx, ry, rw, rh], fw, fh, true_ratio

    @staticmethod
    def _has_macos_screen_permission() -> bool:
        if sys.platform != "darwin":
            return True
        try:
            import Quartz

            if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
                return bool(Quartz.CGPreflightScreenCaptureAccess())
        except Exception:
            pass
        return True

    async def _local_screen_watch_loop(self) -> None:
        """Fallback macOS Quartz screen-change watcher when the Swift App's ScreenCaptureKit stream
        is inactive (e.g. ad-hoc rebuild TCC reset), keeping live video/screen narration 100% active.
        """
        max_edge = max(640, self.runtime.cfg.agent.watch_max_edge)
        quality = getattr(self.runtime.cfg.agent, "jpeg_quality", 55)
        while True:
            await asyncio.sleep(0.65)
            if not self.live_on or self.mode == "dry-run" or self.runtime.cfg.agent.dry_run:
                continue
            # Do not compete with slow-thinking frame recorder; only poll when idle or waiting in fast stream
            if not self.runtime.is_idle and not getattr(self.runtime, "_waiting_for_stream", False):
                continue
            # Sleep silently at 0% CPU whenever Swift ScreenCaptureKit is actively streaming frames
            if self._last_app_frame_at > 0 and (time.monotonic() - self._last_app_frame_at) < 2.2:
                self._local_watch_prev_gray = None
                continue
            # Avoid triggering macOS universalAccessAuthWarn prompts and TCC deny records before Screen Recording is granted.
            if self._resolved_target() == "macos" and not self._has_macos_screen_permission():
                await asyncio.sleep(1.5)
                continue
            try:
                self._local_watch_seq += 1
                seq = self._local_watch_seq
                frame = await asyncio.to_thread(
                    self._capture_local_target,
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
                gray, rect, fw, fh, true_ratio = await asyncio.to_thread(
                    self._estimate_frame_diff_rect,
                    self._local_watch_prev_gray,
                    frame.jpeg_bytes,
                )
                self._local_watch_prev_gray = gray
                if true_ratio > 0.0:
                    await self._maybe_trigger_screen_watch(
                        {"seq": seq, "width": fw, "height": fh, "changed_rect": rect, "change_ratio": true_ratio},
                        frame_override=frame,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(1.0)

    async def _prewarm_asr(self) -> None:
        try:
            await self.runtime.asr.prewarm()  # type: ignore[attr-defined]
        except Exception as exc:
            print(f"[ASR] Background prewarm warning: {exc}", flush=True)

    def _on_global_esc(self, is_double: bool) -> None:
        """Called on the asyncio loop when the user presses physical Esc on macOS."""
        busy = (not self.runtime.is_idle) or (self._asr_in_flight > 0)
        if not busy and not is_double:
            return
        print(f"[ESC] Physical {'double-' if is_double else ''}Esc detected -> stopping immediately", flush=True)
        asyncio.create_task(self._handle_global_esc(is_double))

    async def _handle_global_esc(self, is_double: bool) -> None:
        self._watch_paused_by_escape = True
        self._utterance_gen += 1
        self._cancel_partial_asr()
        self._cancel_streaming_asr(close_standby=is_double)
        for t in list(self._asr_tasks):
            t.cancel()
        await self.runtime.stop_current(reason="user_esc")
        await self._close_active_tasks("stopped", outcome="cancelled", reason="user_double_esc" if is_double else "user_esc")
        if is_double:
            if self.live_on:
                self.live_on = False
                self._pause_speaker()
                self.runtime.vad.reset()
                await self.emit("live.state", on=False)
            await self.set_label("Paused")
        else:
            await self.set_label("Listening" if self.live_on else "Idle")

    async def run(self) -> None:
        await self.ws.accept()
        if not self.base_runtime.cfg.agent.dry_run and (
            sys.platform in ("darwin", "win32") or self._resolved_target() == "android"
        ):
            mon = GlobalEscMonitor(asyncio.get_running_loop(), self._on_global_esc)
            if mon.start():
                self._esc_monitor = mon
                print("[ESC] Global physical Esc monitor active (Esc=stop task, Esc×2=pause 24/7)", flush=True)
            self._local_watch_task = asyncio.create_task(self._local_screen_watch_loop())
        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await self.handle_binary(msg["bytes"])
                elif msg.get("text") is not None:
                    await self.handle_json(msg["text"])
        except WebSocketDisconnect:
            pass
        finally:
            jobs = [c.job for c in self.speaker.queue if c.job]
            self.speaker.reset(False, None)
            if self._speaker_timer:
                self._speaker_timer.cancel()
            if self._speaker_load:
                self._speaker_events.add(self._speaker_load)
            for task in self._speaker_events:
                task.cancel()
            await asyncio.gather(*jobs, *self._speaker_events, return_exceptions=True)
            if self.runtime.intent:
                await self.runtime.aclose()
            if self._local_watch_task is not None:
                self._local_watch_task.cancel()
                await asyncio.gather(self._local_watch_task, return_exceptions=True)
                self._local_watch_task = None
            if self._esc_monitor is not None:
                self._esc_monitor.stop()
                self._esc_monitor = None
            self._utterance_gen += 1
            self._cancel_partial_asr()
            self._cancel_streaming_asr(close_standby=True)
            for t in list(self._asr_tasks):
                t.cancel()
            if self.runtime.intent:
                await asyncio.gather(*self._asr_tasks, return_exceptions=True)
            else:
                await self.runtime.aclose()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_result(None)
            self._pending.clear()
