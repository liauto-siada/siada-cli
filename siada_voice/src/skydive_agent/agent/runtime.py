"""7x24 always-on streaming runtime with:
a) No-CoT fast streaming model -> actions execute IMMEDIATELY line-by-line while tokens are still streaming.
b) Post-action low-thinking model -> strict JSON deciding `task_completed`, `should_continue`, and `next_action_plan`.
c) Shared 32K KV-cache memory (immutable system prompt + append-only timestamped screenshots/actions)
   + persistent `history.txt` & `frames/` archive.
"""
from __future__ import annotations

import asyncio
import copy
from contextlib import aclosing
import inspect
import io
import math
import time
from typing import Any, Awaitable, Callable

from PIL import Image, ImageDraw

from ..actions.bash_tool import parse_bash_directive, run_safe_bash
from .. import voice_timing as timing
from ..actions.executor import (
    ActionExecutor,
    DryRunExecutor,
    MacOSExecutor,
    _catmull_rom_smooth,
    capture_macos_screen,
    capture_platform_screen,
    check_macos_permissions,
    check_platform_permissions,
    make_platform_executor,
    normalize_device_target,
)
from ..actions.parser import LineActionParser, match_instant_clear, match_instant_partial_prep, parse_action_line
from ..audio.asr import FastASR, make_asr
from ..audio.vad import StreamingVAD, make_vad
from ..config import AppConfig
from ..context.history_store import HistoryStore, parse_recall_directive
from ..context.memory import SharedKVCacheMemory32K
from ..llm.client import DualModeLLM, UnifiedDualModeLLM
from ..types import ActionCommand, ActionResult, EngineEvent, ReflectionDecision, ScreenFrame, format_ts
from .prompts import SHARED_SYSTEM_PROMPT
from .handoff import DispatchChanged, Handoff, is_replay
from .intent import IntentScheduler, is_stop
from .reflector import PostActionReflector

EventCallback = Callable[[EngineEvent], Awaitable[None] | None]
_OVERLAY_VERBS = frozenset({"pen", "marker", "label", "caption", "clear"})
# A visible reply may proceed during classification. Completion and input still wait.
_INTENT_NONBLOCKING = _OVERLAY_VERBS | {"say", "wait", "noop", "move", "scroll"}
_EARLY_PARTIAL_SAFE_VERBS = _OVERLAY_VERBS | frozenset({
    "say", "open_app", "open_url", "move", "click", "double_click", "scroll", "wait", "noop",
})
_FAST_OUTPUT = (
    "Emit exactly one GUI command, or stream the full sequence of screen overlay lines followed by done, "
    'or reply with `say "..."` + `done` (never output `noop` to a direct user request). No thinking or prose.'
)


class SkyDiveRuntime:
    def __init__(
        self,
        cfg: AppConfig | None = None,
        *,
        llm: DualModeLLM | None = None,
        asr: FastASR | None = None,
        executor: ActionExecutor | None = None,
        history: HistoryStore | None = None,
        frame_provider: Callable[[int], ScreenFrame] | None = None,
        fresh_frame_provider: Callable[[int], ScreenFrame | Awaitable[ScreenFrame] | None] | None = None,
    ):
        self.cfg = cfg or AppConfig()
        if history is not None:
            self.history: HistoryStore = history
        elif self.cfg.context.persistent_desktop_memory:
            self.history = HistoryStore(
                self.cfg.context.runs_dir,
                session_id=self.cfg.context.desktop_memory_id,
                include_legacy_sessions=True,
            )
        else:
            self.history = HistoryStore(self.cfg.context.runs_dir)
        self._owns_llm = llm is None
        self._owns_asr = asr is None
        self.llm: DualModeLLM = llm or UnifiedDualModeLLM(self.cfg.llm, session_id=self.history.session_id)
        self.asr: FastASR = asr or make_asr(self.cfg.asr)
        self._custom_executor = executor is not None
        self.executor: ActionExecutor = executor or self._build_default_executor()
        self.vad: StreamingVAD = make_vad(self.cfg.vad)
        self.memory = SharedKVCacheMemory32K(SHARED_SYSTEM_PROMPT, self.cfg.context)
        self.reflector = PostActionReflector(self.llm)
        self._frame_provider = frame_provider
        self._fresh_frame_provider = fresh_frame_provider

        self._latest_frame: ScreenFrame | None = None
        self._initial_frame_recorded: bool = False
        self._frame_seq: int = getattr(self.history, "last_frame_seq", 0)
        self._restore_recent_memory()
        self._subscribers: set[asyncio.Queue[EngineEvent]] = set()
        self._callbacks: list[EventCallback] = []

        self._active_task: asyncio.Task[dict[str, Any]] | None = None
        self._prefill_task: asyncio.Task[None] | None = None
        self._server_len_checked: bool = False
        self._current_goal: str | None = None
        self._state: str = "idle"
        self._cancel_event = asyncio.Event()
        self._resume_event = asyncio.Event()
        self._resume_event.set()  # set = running; cleared = soft-paused while user is speaking
        self._last_reflection: ReflectionDecision | None = None
        self._started_at = time.time()
        self._tasks_processed = 0
        self._user_request_count = 0
        self._active_watch_items: list[str] = []
        self.last_action_finished_at: float = 0.0
        self._pending_partial_text: tuple[str, timing.VoiceTrace | None] | None = None
        self._early_instant_history: set[str] = set()
        self._last_visual_seq_seen: int = -1
        self._live_stream_notes: list[str] = []
        self._live_stream_frames: list[ScreenFrame] = []
        self._live_stream_event = asyncio.Event()
        self._live_speech_event = asyncio.Event()
        self.intent = IntentScheduler(self) if self.cfg.agent.intent_enabled else None
        self._desktop_owner: Callable[[], SkyDiveRuntime | None] = lambda: None
        self._audio_id: int | None = None

    def _restore_recent_memory(self, *, cancelled_notice: str = "") -> None:
        digest = ""
        if self.cfg.context.restore_recent_memory and hasattr(self.history, "build_startup_digest"):
            digest = self.history.build_startup_digest()
        if not digest and not cancelled_notice:
            return
        if cancelled_notice:
            digest = f"{digest}\n\n{cancelled_notice}" if digest else cancelled_notice
        self.memory.append_user(digest, frame=None, tag="prior_memory_digest")
        acknowledgment = (
            "Understood — stopped and will not resume the cancelled task."
            if cancelled_notice else "Understood — prior persistent computer memory loaded."
        )
        self.memory.append_assistant(acknowledgment, tag="prior_memory_ack")

    @property
    def session_id(self) -> str:
        return self.history.session_id

    @property
    def is_idle(self) -> bool:
        if self.intent and (self.intent.running or self.intent.pending):
            return False
        return self._state == "idle" and (self._active_task is None or self._active_task.done())

    @staticmethod
    def _annotate_pointer_marker(
        frame: ScreenFrame | None,
        step_results: list[ActionResult],
        *,
        coord_space: str = "pixel",
    ) -> tuple[ScreenFrame | None, tuple[int, int] | None]:
        """Draw a crisp red crosshair at the last pointer target and mirror desktop overlay ink strokes
        so closed-loop verification sees `OverlayPanel` drawings excluded from ScreenCaptureKit."""
        if frame is None:
            return None, None
        pt: tuple[int, int] | None = None
        for r in reversed(step_results):
            v = r.command.verb.lower()
            a = r.command.args
            if v in ("click", "double_click", "right_click", "move", "scroll") and "x" in a and "y" in a:
                pt = (int(a["x"]), int(a["y"]))
                break
            if v == "drag" and "x2" in a and "y2" in a:
                pt = (int(a["x2"]), int(a["y2"]))
                break
        ink_cmds = [r.command for r in step_results if r.ok and r.command.verb.lower() in ("circle", "ellipse", "stroke")]
        if pt is None and not ink_cmds:
            return frame, None
        try:
            with Image.open(io.BytesIO(frame.jpeg_bytes)) as raw_im:
                im = raw_im.convert("RGB")
                w, h = im.size
                draw = ImageDraw.Draw(im)

                def _map_xy(x: float, y: float) -> tuple[float, float]:
                    if coord_space == "pixel":
                        return (max(0.0, min(float(w - 1), float(x))), max(0.0, min(float(h - 1), float(y))))
                    return (
                        max(0.0, min(1000.0, float(x))) / 1000.0 * max(1, w - 1),
                        max(0.0, min(1000.0, float(y))) / 1000.0 * max(1, h - 1),
                    )

                for cmd in ink_cmds:
                    cv = cmd.verb.lower()
                    ca = cmd.args
                    if cv == "circle":
                        cx_f, cy_f = _map_xy(float(ca["cx"]), float(ca["cy"]))
                        rx_f, _ = _map_xy(float(ca["cx"]) + float(ca["r"]), float(ca["cy"]))
                        rad_f = max(2.0, abs(rx_f - cx_f))
                        segs = max(16, min(72, int(ca.get("segments", 36))))
                        pts = [(cx_f + rad_f * math.cos(2.0 * math.pi * i / segs), cy_f + rad_f * math.sin(2.0 * math.pi * i / segs)) for i in range(segs + 1)]
                        draw.line(pts, fill=(252, 199, 46), width=5)
                    elif cv == "ellipse":
                        cx_f, cy_f = _map_xy(float(ca["cx"]), float(ca["cy"]))
                        rx_f, _ = _map_xy(float(ca["cx"]) + float(ca["rx"]), float(ca["cy"]))
                        _, ry_f = _map_xy(float(ca["cx"]), float(ca["cy"]) + float(ca["ry"]))
                        rx_v, ry_v = max(2.0, abs(rx_f - cx_f)), max(2.0, abs(ry_f - cy_f))
                        ang = math.radians(float(ca.get("angle", 0.0)))
                        cs, sn = math.cos(ang), math.sin(ang)
                        segs = max(16, min(72, int(ca.get("segments", 36))))
                        pts = []
                        for i in range(segs + 1):
                            th = 2.0 * math.pi * i / segs
                            lx, ly = rx_v * math.cos(th), ry_v * math.sin(th)
                            pts.append((cx_f + lx * cs - ly * sn, cy_f + lx * sn + ly * cs))
                        col = (46, 209, 122) if (cy_f > h * 0.56 and max(rx_v, ry_v) < min(w, h) * 0.11) else (245, 76, 138)
                        draw.line(pts, fill=col, width=5)
                    elif cv == "stroke":
                        raw_pts = [_map_xy(float(p[0]), float(p[1])) for p in (ca.get("points") or []) if len(p) >= 2]
                        smooth = _catmull_rom_smooth(raw_pts)
                        if len(smooth) >= 2:
                            dx = abs(raw_pts[-1][0] - raw_pts[0][0])
                            dy = raw_pts[-1][1] - raw_pts[0][1]
                            col = (46, 209, 122) if dy > max(40.0, dx * 1.1) else (56, 189, 248)
                            draw.line(smooth, fill=col, width=5)

                if pt is not None:
                    cx_i, cy_i = int(round(_map_xy(pt[0], pt[1])[0])), int(round(_map_xy(pt[0], pt[1])[1]))
                    rad = 14
                    draw.ellipse((cx_i - rad - 1, cy_i - rad - 1, cx_i + rad + 1, cy_i + rad + 1), outline=(255, 255, 255), width=2)
                    draw.ellipse((cx_i - rad, cy_i - rad, cx_i + rad, cy_i + rad), outline=(255, 32, 32), width=3)
                    draw.line((cx_i - rad - 7, cy_i, cx_i + rad + 7, cy_i), fill=(255, 32, 32), width=2)
                    draw.line((cx_i, cy_i - rad - 7, cx_i, cy_i + rad + 7), fill=(255, 32, 32), width=2)
                    draw.ellipse((cx_i - 3, cy_i - 3, cx_i + 3, cy_i + 3), fill=(255, 32, 32))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=65)
                return ScreenFrame(
                    jpeg_bytes=buf.getvalue(),
                    width=w,
                    height=h,
                    seq=frame.seq,
                    ts=frame.ts,
                    mime_type="image/jpeg",
                ), pt
        except Exception:
            return frame, pt

    @staticmethod
    def _downscale_frame(frame: ScreenFrame, max_edge: int, jpeg_quality: int = 65) -> ScreenFrame:
        if max_edge <= 0 or max(frame.width, frame.height) <= max_edge:
            return frame
        try:
            with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
                im = im.convert("RGB")
                w, h = im.size
                if max(w, h) <= max_edge:
                    return frame
                scale = max_edge / float(max(w, h))
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=jpeg_quality)
                return ScreenFrame(
                    jpeg_bytes=buf.getvalue(),
                    width=im.width,
                    height=im.height,
                    seq=frame.seq,
                    ts=frame.ts,
                    mime_type="image/jpeg",
                )
        except Exception:
            return frame

    # ----------------------------------------------------------------- events
    def subscribe(self) -> asyncio.Queue[EngineEvent]:
        q: asyncio.Queue[EngineEvent] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[EngineEvent]) -> None:
        self._subscribers.discard(q)

    def on_event(self, cb: EventCallback) -> None:
        self._callbacks.append(cb)

    async def _emit(self, kind: str, **data: Any) -> None:
        ev = EngineEvent(kind, data)  # type: ignore[arg-type]
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(ev)
        for cb in list(self._callbacks):
            r = cb(ev)
            if asyncio.iscoroutine(r):
                await r

    # ------------------------------------------------------------------ state
    def status(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "uptime_s": round(time.time() - self._started_at, 1),
            "session_id": self.history.session_id,
            "history_file": str(self.history.history_path),
            "current_goal": self._current_goal,
            "tasks_processed": self._tasks_processed,
            "has_frame": self._latest_frame is not None,
            "frame_seq": self._frame_seq,
            "dialect": self.cfg.llm.dialect,
            "model": self.cfg.llm.model,
            "llm_base_url": self.cfg.llm.base_url,
            "vad_backend": self.vad.backend_name,
            "asr_mode": self.cfg.asr.mode,
            "asr_endpoint": self.cfg.asr.endpoint,
            "asr_model": self.cfg.asr.model,
            "dry_run": self.cfg.agent.dry_run,
            "auto_capture_screen": self.cfg.agent.auto_capture_screen,
            "device_target": normalize_device_target(self.cfg.agent.device_target),
            "executor": type(self.executor).__name__,
            "permissions": self._check_permissions(),
            "context": self.memory.stats(),
            "last_reflection": self._last_reflection.model_dump() if self._last_reflection else None,
        }

    def _resolved_target(self) -> str:
        return normalize_device_target(self.cfg.agent.device_target)

    def _build_default_executor(self) -> ActionExecutor:
        if self.cfg.agent.dry_run:
            return DryRunExecutor()
        target = self._resolved_target()
        if target == "macos":
            return MacOSExecutor(coord_space=self.cfg.agent.coord_space)
        return make_platform_executor(
            target=target,
            dry_run=False,
            coord_space=self.cfg.agent.coord_space,
            adb_serial=self.cfg.agent.adb_serial,
            adb_path=self.cfg.agent.adb_path,
        )

    def _check_permissions(self) -> dict[str, Any]:
        target = self._resolved_target()
        if target == "macos":
            return check_macos_permissions()
        return check_platform_permissions(
            target=target,
            adb_serial=self.cfg.agent.adb_serial,
            adb_path=self.cfg.agent.adb_path,
        )

    def _capture_native_screen(self, *, max_edge: int, jpeg_quality: int, seq: int) -> ScreenFrame:
        target = self._resolved_target()
        if target == "macos":
            return capture_macos_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
        return capture_platform_screen(
            target=target,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            seq=seq,
            adb_serial=self.cfg.agent.adb_serial,
            adb_path=self.cfg.agent.adb_path,
        )

    @property
    def latest_frame(self) -> ScreenFrame | None:
        return self._latest_frame

    def set_mode(self, *, dry_run: bool | None = None, auto_capture_screen: bool | None = None) -> dict[str, Any]:
        if dry_run is not None:
            self.cfg.agent.dry_run = bool(dry_run)
            if not self._custom_executor:
                self.executor = self._build_default_executor()
        if auto_capture_screen is not None:
            self.cfg.agent.auto_capture_screen = bool(auto_capture_screen)
        return {
            "dry_run": self.cfg.agent.dry_run,
            "auto_capture_screen": self.cfg.agent.auto_capture_screen,
            "executor": type(self.executor).__name__,
        }

    def capture_now(self, label: str = "manual_capture") -> ScreenFrame:
        if self._frame_provider is not None:
            self._frame_seq += 1
            f = self._frame_provider(self._frame_seq)
        else:
            self._frame_seq += 1
            f = self._capture_native_screen(
                max_edge=self.cfg.agent.watch_max_edge,
                jpeg_quality=self.cfg.agent.jpeg_quality,
                seq=self._frame_seq,
            )
        saved = self.history.save_frame(f, label=label)
        self._latest_frame = saved
        self._notify_frame_sync(saved, label)
        return saved

    def _notify_frame_sync(self, frame: ScreenFrame, label: str) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self._emit(
                    "frame.captured",
                    seq=frame.seq,
                    width=frame.width,
                    height=frame.height,
                    label=label,
                    saved_path=frame.saved_path,
                )
            )
        except RuntimeError:
            pass

    def update_frame(
        self,
        jpeg_bytes: bytes,
        width: int,
        height: int,
        *,
        mime_type: str = "image/jpeg",
        label: str = "screen",
    ) -> ScreenFrame:
        self._frame_seq += 1
        raw_frame = ScreenFrame(
            jpeg_bytes=jpeg_bytes,
            width=width,
            height=height,
            seq=self._frame_seq,
            mime_type=mime_type,
        )
        saved = self.history.save_frame(raw_frame, label=label)
        self._latest_frame = saved
        self._notify_frame_sync(saved, label)
        return saved

    def _capture_if_enabled(self, label: str) -> ScreenFrame | None:
        if self._frame_provider is not None:
            self._frame_seq += 1
            f = self._frame_provider(self._frame_seq)
            saved = self.history.save_frame(f, label=label)
            self._latest_frame = saved
            self._notify_frame_sync(saved, label)
            return saved
        if self.cfg.agent.auto_capture_screen:
            try:
                self._frame_seq += 1
                f = self._capture_native_screen(
                    max_edge=self.cfg.agent.watch_max_edge,
                    jpeg_quality=self.cfg.agent.jpeg_quality,
                    seq=self._frame_seq,
                )
                saved = self.history.save_frame(f, label=label)
                self._latest_frame = saved
                self._notify_frame_sync(saved, label)
                return saved
            except Exception:
                return self._latest_frame
        return self._latest_frame

    def _store_captured_frame(self, frame: ScreenFrame, label: str) -> ScreenFrame:
        """Sequence, archive, and publish a frame obtained from a pull/fresh capture source."""
        self._frame_seq += 1
        sequenced = ScreenFrame(
            jpeg_bytes=frame.jpeg_bytes,
            width=frame.width,
            height=frame.height,
            seq=self._frame_seq,
            ts=frame.ts,
            mime_type=frame.mime_type,
        )
        saved = self.history.save_frame(sequenced, label=label)
        self._latest_frame = saved
        self._notify_frame_sync(saved, label)
        return saved

    async def _capture_post_action_frame(
        self,
        label: str,
        *,
        fresh_after: float,
    ) -> tuple[ScreenFrame | None, bool]:
        """Obtain a post-action confirmation frame that is guaranteed to postdate `fresh_after`.

        The streaming ScreenCaptureKit path can lag behind an action by up to ~2s (emission throttle,
        change-gated emit, heartbeat), and cached "latest frame" providers keep returning pre-action
        bytes/seq. Pulling a fresh frame (on-demand app capture, or waiting for a frame with a newer
        timestamp) prevents the model from verifying a toggle action against an old screenshot.
        Returns `(frame, is_fresh)` where `is_fresh=False` marks a timeout fallback.
        """
        if self._fresh_frame_provider is not None:
            try:
                cand = self._fresh_frame_provider(self._frame_seq + 1)
                if inspect.isawaitable(cand):
                    cand = await cand
                if cand is not None and cand.ts > fresh_after:
                    return self._store_captured_frame(cand, label), True
            except Exception as exc:
                print(f"[SCREEN] Fresh post-action capture failed ({label}): {exc}", flush=True)

        if self._frame_provider is not None:
            timeout_s = max(0.0, self.cfg.agent.post_action_fresh_timeout_ms / 1000.0)
            deadline = time.monotonic() + timeout_s
            last: ScreenFrame | None = None
            while True:
                try:
                    cand = await asyncio.to_thread(self._frame_provider, self._frame_seq + 1)
                except Exception:
                    cand = None
                if cand is not None:
                    last = cand
                    if cand.ts > fresh_after:
                        return self._store_captured_frame(cand, label), True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.04, remaining))
            if last is not None:
                return self._store_captured_frame(last, label), False

        if self.cfg.agent.auto_capture_screen:
            try:
                self._frame_seq += 1
                f = await asyncio.to_thread(
                    self._capture_native_screen,
                    max_edge=self.cfg.agent.watch_max_edge,
                    jpeg_quality=self.cfg.agent.jpeg_quality,
                    seq=self._frame_seq,
                )
                saved = self.history.save_frame(f, label=label)
                self._latest_frame = saved
                self._notify_frame_sync(saved, label)
                return saved, True
            except Exception:
                return self._latest_frame, False
        return self._latest_frame, True

    # ----------------------------------------------------------------- intake
    async def feed_audio_pcm(self, pcm16: bytes, sample_rate: int | None = None) -> list[dict[str, Any]]:
        rate = sample_rate or self.cfg.vad.sample_rate
        triggered: list[dict[str, Any]] = []
        for ev in self.vad.feed(pcm16, interrupting=not self.is_idle):
            if ev.kind == "speech_start":
                if self.intent:
                    self._audio_id = self.intent.reserve()
                await self._emit("vad.speech_start", duration_ms=round(ev.duration_ms, 1), prob=ev.speech_prob)
            elif ev.kind == "speech_end":
                if self.intent:
                    triggered.extend(await self._finish_audio(ev, rate))
                    continue
                await self._emit("vad.speech_end", duration_ms=round(ev.duration_ms, 1))
                try:
                    asr_ev = await self.asr.transcribe(ev.pcm, rate)
                except Exception as exc:
                    await self._emit("error", stage="asr", message=f"ASR failed ({self.cfg.asr.endpoint}): {exc}")
                    continue
                await self._emit("asr.final", text=asr_ev.text, elapsed_ms=round(asr_ev.elapsed_ms, 1))
                if asr_ev.text.strip():
                    info = await self.submit_text(asr_ev.text, source="voice", wait=False)
                    triggered.append({"text": asr_ev.text, **info})
        return triggered

    async def flush_audio(self, sample_rate: int | None = None) -> list[dict[str, Any]]:
        rate = sample_rate or self.cfg.vad.sample_rate
        triggered: list[dict[str, Any]] = []
        for ev in self.vad.flush():
            if ev.kind == "speech_end":
                if self.intent:
                    triggered.extend(await self._finish_audio(ev, rate))
                    continue
                await self._emit("vad.speech_end", duration_ms=round(ev.duration_ms, 1))
                try:
                    asr_ev = await self.asr.transcribe(ev.pcm, rate)
                except Exception as exc:
                    await self._emit("error", stage="asr", message=f"ASR failed ({self.cfg.asr.endpoint}): {exc}")
                    continue
                await self._emit("asr.final", text=asr_ev.text, elapsed_ms=round(asr_ev.elapsed_ms, 1))
                if asr_ev.text.strip():
                    info = await self.submit_text(asr_ev.text, source="voice", wait=False)
                    triggered.append({"text": asr_ev.text, **info})
        return triggered

    async def _finish_audio(self, event: Any, rate: int) -> list[dict[str, Any]]:
        number, self._audio_id = self._audio_id, None
        if number is None or number not in self.intent.pending:
            return []
        await self._emit("vad.speech_end", duration_ms=round(event.duration_ms, 1))
        try:
            result = await self.asr.transcribe(event.pcm, rate)
        except Exception as exc:
            self.intent.submit(number, "")
            await self._emit("error", stage="asr", message=f"ASR failed: {exc}")
            return []
        if number not in self.intent.pending:
            return []
        if is_stop(result.text):
            await self.stop_current()
            return []
        self.intent.submit(number, result.text)
        await self._emit("asr.final", text=result.text, elapsed_ms=result.elapsed_ms)
        return [{"text": result.text, "status": "queued"}] if result.text.strip() else []

    def set_soft_pause(self, paused: bool) -> None:
        """Pause/resume action dispatch immediately when user starts speaking (barge-in) without losing KV cache."""
        if paused:
            self._resume_event.clear()
        else:
            self._resume_event.set()

    async def stop_current(self, reason: str = "user_stop", *, reset_context: bool = False) -> None:
        handoff = self.intent.handoff if self.intent else None
        consumer = self.intent.revoke(reason) if self.intent else None
        self._cancel_event.set()
        self._resume_event.set()  # unblock any paused worker so cancellation finishes immediately
        prefill = None
        if reset_context:
            self._pending_partial_text = None
            prefill, self._prefill_task = self._prefill_task, None
            if prefill is not None:
                prefill.cancel()
        task = self._active_task
        if task is not None and not task.done():
            self._state = "stopping"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if consumer:
            await asyncio.gather(consumer, return_exceptions=True)
        if self.intent:
            await self.intent.close_handoff(handoff)
        if prefill is not None:
            await asyncio.gather(prefill, return_exceptions=True)
        self._active_task = None
        self._current_goal = None
        user_cancelled = reason in ("user_esc", "user_stop") or reason.startswith("nack:")
        if user_cancelled:
            self._active_watch_items.clear()
        if reset_context or user_cancelled:
            cancelled_notice = (
                f"[USER STOPPED TASK ({reason})] The user explicitly cancelled the previous task. "
                "Do NOT resume, retry, or repeat it."
            )
            if reset_context:
                self.memory.clear()
                self._last_reflection = None
                # Let the next task ground itself against the current capture stream.
                self._last_visual_seq_seen = -1
                self._restore_recent_memory(cancelled_notice=cancelled_notice)
            else:
                self.memory.append_user(cancelled_notice, frame=None, tag="user_cancelled_notice")
                self.memory.append_assistant(
                    "Understood — stopped and will not resume the cancelled task.", tag="user_cancelled_ack"
                )
        self._state = "idle"
        self._cancel_event.clear()
        self.last_action_finished_at = time.monotonic()
        await self._emit("task.stopped", reason=reason)

    async def submit_text(
        self,
        text: str,
        *,
        source: str = "text",
        wait: bool = True,
    ) -> dict[str, Any]:
        goal = text.strip()
        if not goal:
            raise ValueError("empty input text")
        if self.intent and self.intent.closed:
            return {"status": "stopped"}
        if self.intent and source == "voice" and is_stop(goal):
            await self.stop_current()
            return {"status": "stopped"}
        if self.intent and source == "voice" and self.intent.running:
            self.intent.submit(self.intent.reserve(), goal)
            return {"status": "queued"}
        if self.intent and source != "voice" and self.intent.pending:
            await self.stop_current("superseded_by_new_input")

        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()
            await asyncio.gather(self._prefill_task, return_exceptions=True)
            self._prefill_task = None
        if self._active_task is not None and not self._active_task.done():
            await self.stop_current(reason="superseded_by_new_input")

        self._cancel_event.clear()
        self._resume_event.set()
        self._pending_partial_text = None
        self._early_instant_history.clear()
        self._live_stream_notes.clear()
        self._live_stream_frames.clear()
        self._live_stream_event.clear()
        self._live_speech_event.clear()
        self._current_goal = goal
        self._state = "running"
        if self.intent:
            self.intent.begin(goal)
            self._last_reflection = None
            epoch = self.intent.execution_epoch
            self._live_speech_event.clear()
            self._live_stream_event.clear()
        self.history.log_user_input(goal, source=source)
        await self._emit("input.accepted", source=source, text=goal)
        if self.intent:
            self.intent.check(epoch)
        self._active_task = asyncio.create_task(
            self.intent.execute(goal, source) if self.intent else self._run_goal(goal, source=source)
        )
        if wait:
            return await self._active_task
        return {"status": "started", "goal": goal, "source": source}

    async def submit_partial_speech(
        self,
        partial_text: str,
        *,
        wait: bool = False,
        allow_instant_match: bool = True,
    ) -> dict[str, Any]:
        """Speculatively run 1 safe preparatory action while the user is still speaking.

        1) Zero-LLM instant fast-path for unambiguous overlay clears and app/site opens.
        2) Otherwise runs a fast LLM speculative step (reusing fresh cached frame to avoid re-upload).
        3) If an earlier LLM partial is still running, queues the newest partial instead of dropping it.
        """
        text = partial_text.strip()
        if self.intent:
            epoch = self.intent.execution_epoch
            # Superseding a watch or an earlier partial revokes the pending final
            # transcript too. Only speculate when no task owns the executor.
            if self.intent.running or self.intent.closed or self._state != "idle":
                return {"status": "skipped", "reason": "busy"}
        if not self.cfg.agent.early_action_on_partial or not text:
            return {"status": "skipped", "reason": "disabled_or_empty"}

        # 1. Immediate overlay clear or app/site open.
        instant_cmd = match_instant_partial_prep(text) if allow_instant_match else None
        if instant_cmd is not None:
            sig = instant_cmd.raw.lower()
            if sig in self._early_instant_history:
                reason = "already_cleared" if instant_cmd.verb == "clear" else "already_opened"
                return {"status": "early_noop", "partial": text, "reason": reason}
            self._early_instant_history.add(sig)
            self._pending_partial_text = None
            if self._active_task is not None and not self._active_task.done() and self._state == "early_acting":
                await self.stop_current(reason="superseded_by_instant_partial")
            self.history.log_user_input(text, source="voice_partial")
            await self._emit("action.emit", step=1, raw=instant_cmd.raw, verb=instant_cmd.verb, args=instant_cmd.args)
            if self.intent and (self.intent.running or epoch != self.intent.execution_epoch):
                return {"status": "skipped", "reason": "stale"}
            res = await self.executor.execute(instant_cmd, self._latest_frame)
            await self._emit("action.result", step=1, **res.to_dict())
            self.history.log_actions(1, instant_cmd.raw, [res])
            evicted = self.memory.append_user(
                f"[MODE: FAST_ACTION]\nTrigger: partial_speech (instant action)\n"
                f"Partial user speech: {text}",
                frame=None,
                tag="fast_partial_instant",
            )
            if evicted:
                st = self.memory.stats()
                self.history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])
            self.memory.append_assistant(instant_cmd.raw, tag="fast_partial_instant_reply")
            self.last_action_finished_at = time.monotonic()
            print(f"[EARLY INSTANT] {res.elapsed_ms:.1f}ms -> {instant_cmd.raw}", flush=True)
            return {"status": "early_acted", "partial": text, "instant": True, "actions": [res.to_dict()]}

        # 2. If an earlier LLM partial is still in-flight, queue the newest partial so it fires right after
        if self._state == "early_acting" and self._active_task is not None and not self._active_task.done():
            self._pending_partial_text = (text, timing.current.get())
            return {"status": "queued", "partial": text}

        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()
            await asyncio.gather(self._prefill_task, return_exceptions=True)
            self._prefill_task = None
        if self.intent and (self.intent.running or epoch != self.intent.execution_epoch):
            return {"status": "skipped", "reason": "stale"}
        if self._active_task is not None and not self._active_task.done():
            if self.intent:
                return {"status": "skipped", "reason": "busy"}
            await self.stop_current(reason="superseded_by_partial_speech")

        self._cancel_event.clear()
        self._resume_event.set()
        self._pending_partial_text = None
        self._current_goal = f"[partial] {text}"
        self._state = "early_acting"
        self.history.log_user_input(text, source="voice_partial")
        self._active_task = asyncio.create_task(
            self._run_goal(text, source="voice_partial", early_partial=True)
        )
        if wait:
            return await self._active_task
        return {"status": "early_started", "partial": text}

    def _ingest_live_frame(self, frame: ScreenFrame, *, label: str) -> ScreenFrame:
        """Downscale, deduplicate, sequence, and archive a live stream frame consistently."""
        compact = self._downscale_frame(frame, self.cfg.agent.watch_max_edge)
        if self._latest_frame is not None and compact.jpeg_bytes == self._latest_frame.jpeg_bytes:
            return self._latest_frame
        self._frame_seq += 1
        sequenced = ScreenFrame(
            jpeg_bytes=compact.jpeg_bytes,
            width=compact.width,
            height=compact.height,
            seq=self._frame_seq,
            ts=compact.ts,
            mime_type=compact.mime_type,
        )
        saved = self.history.save_frame(sequenced, label=label)
        self._latest_frame = saved
        return saved

    def _drain_live_frames(self, *, label: str, min_ts: float | None = None) -> list[ScreenFrame]:
        """Archive and return all distinct queued live frames in chronological order."""
        if not self._live_stream_frames:
            return []
        raw_list = list(self._live_stream_frames)
        self._live_stream_frames.clear()
        if min_ts is not None:
            raw_list = [raw for raw in raw_list if raw.ts >= min_ts]
        archived: list[ScreenFrame] = []
        for raw in raw_list:
            prev_seq = self._frame_seq
            saved = self._ingest_live_frame(raw, label=label)
            if saved.seq != prev_seq or not archived:
                if not archived or saved.seq != archived[-1].seq:
                    archived.append(saved)
        return archived

    @classmethod
    def _sample_motion_frames(
        cls,
        frames: list[ScreenFrame],
        max_frames: int = 5,
    ) -> tuple[ScreenFrame | None, list[ScreenFrame]]:
        """Select up to `max_frames` chronological frames (`primary`, `extras`) for temporal motion grounding.

        Intermediate trajectory frames are compacted to 768px max-edge to minimize token overhead while
        keeping the final live frame at full resolution for exact pixel coordinate grounding.
        """
        if not frames:
            return None, []
        if len(frames) == 1 or max_frames <= 1:
            return frames[-1], []
        if len(frames) <= max_frames:
            picked = list(frames)
        else:
            indices = [round(i * (len(frames) - 1) / (max_frames - 1)) for i in range(max_frames)]
            seen: set[int] = set()
            picked = []
            for idx in indices:
                if idx not in seen:
                    seen.add(idx)
                    picked.append(frames[idx])
        # Compact intermediate trajectory frames to 640px max-edge (~4x fewer tokens & bytes)
        # while keeping the final live frame at full resolution for exact pixel coordinate grounding.
        compacted: list[ScreenFrame] = []
        for fr in picked[:-1]:
            c = cls._downscale_frame(fr, 640, jpeg_quality=50)
            compacted.append(
                ScreenFrame(
                    jpeg_bytes=c.jpeg_bytes,
                    width=c.width,
                    height=c.height,
                    seq=fr.seq,
                    ts=fr.ts,
                    mime_type=c.mime_type,
                    saved_path=fr.saved_path,
                )
            )
        compacted.append(picked[-1])
        return compacted[0], compacted[1:]

    def push_live_stream_update(
        self,
        *,
        speech: str | None = None,
        frame: ScreenFrame | None = None,
        change_ratio: float = 0.0,
    ) -> None:
        """Feed live incremental speech or visual screen changes directly into an active inference loop."""
        updated = False
        if speech and speech.strip():
            self._live_stream_notes.append(f"Live partial speech: {speech.strip()}")
            self._live_speech_event.set()
            updated = True
        if frame is not None:
            if not self._live_stream_frames or frame.jpeg_bytes != self._live_stream_frames[-1].jpeg_bytes:
                self._live_stream_frames.append(frame)
                if len(self._live_stream_frames) > 24:
                    self._live_stream_frames = self._live_stream_frames[-24:]
            if change_ratio > 0:
                self._live_stream_notes.append(f"Live screen changed ({change_ratio * 100:.1f}%, seq={frame.seq})")
            updated = True
        if len(self._live_stream_notes) > 8:
            self._live_stream_notes = self._live_stream_notes[-8:]
        if updated:
            self._live_stream_event.set()

    async def submit_screen_watch(
        self,
        frame: ScreenFrame,
        *,
        change_ratio: float = 0.0,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Proactively inspect a significant screen change ONLY when idle and user is silent."""
        if not self.is_idle or (self.vad.in_speech and not getattr(self.vad, "candidate_only", False)):
            return {"status": "skipped", "reason": "busy_or_speaking"}

        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()
            await asyncio.gather(self._prefill_task, return_exceptions=True)
            self._prefill_task = None

        if self.intent and (not self.is_idle or self.intent.closed):
            return {"status": "skipped", "reason": "stale"}
        self._cancel_event.clear()
        self._resume_event.set()
        self._current_goal = "[proactive screen watch]"
        self._state = "watching"
        self._active_task = asyncio.create_task(
            self._run_goal(
                "Observe screen change and assist proactively only if needed",
                source="screen_watch",
                proactive_watch=True,
                watch_frame=frame,
                change_ratio=change_ratio,
            )
        )
        if wait:
            return await self._active_task
        return {"status": "watching", "change_ratio": round(change_ratio, 4)}

    def _schedule_background_prefill(self) -> None:
        """After model output finishes & window rolled over, warm-prefill the new compacted prefix in background."""
        if not self.cfg.context.prefill_on_rollover or not self.memory.needs_prefill:
            return
        if not hasattr(self.llm, "prefill_cache"):
            return
        if self._prefill_task is not None and not self._prefill_task.done():
            return

        async def _run_prefill() -> None:
            try:
                msgs = self.memory.messages()
                elapsed_ms = await self.llm.prefill_cache(msgs)  # type: ignore[attr-defined]
                self.memory.mark_prefilled(elapsed_ms)
                st = self.memory.stats()
                print(
                    f"[PREFILL] Warmed rolled-over prefix ({st['estimated_tokens']} est tokens, "
                    f"epoch={st['prefix_epoch']}) in {elapsed_ms:.1f}ms",
                    flush=True,
                )
                await self._emit("context.prefilled", elapsed_ms=round(elapsed_ms, 1), **st)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[PREFILL WARN] {exc}", flush=True)

        self._prefill_task = asyncio.create_task(_run_prefill())

    @staticmethod
    def _visual_diff_ratio(prev_jpg: bytes | None, curr_jpg: bytes) -> float:
        """True changed-tile fraction (0.0..1.0) masking macOS menu bar & bottom Floating Bar."""
        if prev_jpg is None:
            return 1.0
        if prev_jpg == curr_jpg:
            return 0.0
        try:
            import numpy as np
            with Image.open(io.BytesIO(prev_jpg)) as im_a, Image.open(io.BytesIO(curr_jpg)) as im_b:
                a = np.asarray(im_a.convert("L").resize((64, 36), Image.Resampling.BILINEAR), dtype=np.int16)
                b = np.asarray(im_b.convert("L").resize((64, 36), Image.Resampling.BILINEAR), dtype=np.int16)
            diff = np.abs(a - b)
            diff[0, :] = 0  # mask menu-bar clock / network meter
            diff[int(36 * 0.76):, int(64 * 0.22):int(64 * 0.78)] = 0  # mask floating bar
            return float(np.count_nonzero(diff >= 15)) / float(35 * 64)
        except Exception:
            return 1.0

    # ------------------------------------------------------------ core loop
    async def _run_goal(
        self,
        goal: str,
        *,
        source: str,
        proactive_watch: bool = False,
        watch_frame: ScreenFrame | None = None,
        change_ratio: float = 0.0,
        early_partial: bool = False,
        handoff: Handoff | None = None,
    ) -> dict[str, Any]:
        scheduler = self.intent
        intent = scheduler if not (early_partial or proactive_watch) else None
        epoch = scheduler.execution_epoch if scheduler else 0
        revision = intent.goal_revision if intent else 0

        def check_owner() -> None:
            if scheduler:
                scheduler.check(epoch)
                if self._cancel_event.is_set():
                    raise asyncio.CancelledError

        async def capture_initial() -> ScreenFrame | None:
            if not scheduler:
                return await asyncio.to_thread(self._capture_if_enabled, "initial")
            if self._frame_provider:
                frame = await asyncio.to_thread(self._frame_provider, self._frame_seq + 1)
            elif self.cfg.agent.auto_capture_screen:
                frame = await asyncio.to_thread(
                    self._capture_native_screen, max_edge=self.cfg.agent.watch_max_edge,
                    jpeg_quality=self.cfg.agent.jpeg_quality, seq=self._frame_seq + 1,
                )
            else:
                return self._latest_frame
            check_owner()
            return self._store_captured_frame(frame, "initial")

        # Short utterances often reach final ASR without an intermediate partial.
        # Use the same clear grammar without needing a frame or model request.
        instant_clear = None if proactive_watch or early_partial or handoff else match_instant_clear(goal)
        if not instant_clear and not self._server_len_checked:
            self._server_len_checked = True
            if hasattr(self.llm, "detect_max_model_len"):
                srv_len = await self.llm.detect_max_model_len()  # type: ignore[attr-defined]
                eff = self.memory.set_server_max_model_len(srv_len)
                if srv_len is not None:
                    print(
                        f"[CONTEXT] Configured={self.cfg.context.max_tokens}, "
                        f"server_max_model_len={srv_len} -> effective_window={eff}",
                        flush=True,
                    )

        if not proactive_watch and not early_partial:
            self._tasks_processed += 1
            self._user_request_count += 1
            await self._emit("task.started", goal=goal, source=source)

        # Capture/prepare initial screenshot for this turn
        frame_started = time.monotonic()
        if instant_clear:
            initial_frame = None
        elif proactive_watch and watch_frame is not None:
            compact = self._downscale_frame(watch_frame, self.cfg.agent.watch_max_edge)
            self._frame_seq += 1
            compact = ScreenFrame(
                jpeg_bytes=compact.jpeg_bytes,
                width=compact.width,
                height=compact.height,
                seq=self._frame_seq,
                ts=compact.ts,
                mime_type=compact.mime_type,
            )
            initial_frame = self.history.save_frame(compact, label="watch")
            self._latest_frame = initial_frame
        elif early_partial:
            # Reuse the fresh cached frame (< 3.0s old) for zero synchronous capture latency and 100% KV-cache hit!
            # Only refresh when no frame exists yet or the cached frame is stale.
            fresh_needed = (
                self._latest_frame is None
                or (time.time() - self._latest_frame.ts) >= 3.0
            )
            initial_frame = self._latest_frame if not fresh_needed else await capture_initial()
        elif self._frame_provider is not None or self.cfg.agent.auto_capture_screen or self._latest_frame is None:
            # If the user just had a fresh frame recorded (< 2.0s ago, e.g. from partial speech or live stream)
            # and the screen has NOT visually changed, reuse it to hit 100% KV cache without re-uploading a 200KB JPEG.
            if (
                source == "voice"
                and self._latest_frame is not None
                and self._last_visual_seq_seen == self._latest_frame.seq
                and (time.time() - self._latest_frame.ts) < 2.0
                and self._frame_provider is not None
            ):
                cand = await asyncio.to_thread(self._frame_provider, self._frame_seq + 1)
                if cand is not None and self._visual_diff_ratio(self._latest_frame.jpeg_bytes, cand.jpeg_bytes) < 0.015:
                    initial_frame = self._latest_frame
                else:
                    initial_frame = await capture_initial()
            else:
                initial_frame = await capture_initial()
        else:
            initial_frame = self._latest_frame

        check_owner()
        timing.mark("initial_frame", elapsed_ms=timing.elapsed(frame_started), available=initial_frame is not None)
        step = 0
        burst_steps = 0
        all_steps: list[dict[str, Any]] = []
        burst_action_results: list[ActionResult] = []
        any_gui_executed_in_task = False
        any_overlay_executed_in_task = False
        active_plan = ""
        recalled_history = ""
        pending_fast_frame: ScreenFrame | None = None
        pending_fast_summary = ""
        post_action_stale_note = ""
        recent_signatures: list[str] = []
        consecutive_waits = 0
        from_reflect = False
        post_think_frames: list[ScreenFrame] = []
        final_status = "max_steps"
        acted_any = (not proactive_watch) and (not early_partial)

        def _detect_cycle(sigs: list[str]) -> int:
            """Return cycle length (1, 2, or 3) if recent actions are repeating/oscillating, else 0."""
            for k in (1, 2, 3):
                if len(sigs) >= 2 * k and sigs[-k:] == sigs[-2 * k : -k]:
                    return k
            return 0

        try:
            while step < self.cfg.agent.max_steps_per_task:
                check_owner()
                if handoff and step == 0:
                    await intent.settle(epoch)
                    check_owner()
                if intent:
                    if revision != intent.goal_revision:
                        active_plan = ""
                    revision, goal = intent.plan()
                if self._cancel_event.is_set():
                    final_status = "stopped"
                    break
                step += 1
                burst_steps += 1

                # ============================================================
                # (a) FAST NO-COT ACTION PHASE (Closed Loop):
                #     Appends a user turn onto the shared append-only 128K memory
                #     -> 100% KV-cache prefix hit in the `chat` tree.
                #     Streams tokens & executes actions line-by-line immediately,
                #     then receives the updated screenshot directly until it
                #     stops outputting actions (`done`/`noop`/empty) or hits
                #     `fast_burst_max_steps`!
                # ============================================================
                attach_frame: ScreenFrame | None = None
                attach_extra_frames: list[ScreenFrame] = []
                had_live_motion = False
                pin_turn = False

                def _res_note(fr: ScreenFrame | None) -> str:
                    if fr is None:
                        return ""
                    if self.cfg.agent.coord_space == "pixel":
                        return f"Screenshot resolution: {fr.width}x{fr.height} pixels (X in 0..{fr.width}, Y in 0..{fr.height}).\n"
                    return "Coordinates: normalized 0..1000.\n"

                if step == 1 and instant_clear:
                    fast_user_text = f"[MODE: FAST_ACTION]\nUser request ({source}): {goal}"
                elif step == 1 and early_partial:
                    attach_frame = initial_frame
                    pin_turn = False
                    fast_user_text = (
                        f"[MODE: FAST_ACTION]\n"
                        f"Timestamp: {format_ts()}\n"
                        f"Trigger: partial_speech (live streaming audio + screen — user is still speaking)\n"
                        f"Partial utterance so far: {goal}\n"
                        f"{_res_note(attach_frame)}"
                        "Evaluate the live partial speech together with the current screen and ongoing conversation. "
                        "If an immediate response is warranted right now, emit ONE safe action (`say \"...\"` for a timely reply, "
                        "or a reversible prep action like `open_app`, `open_url`, `scroll`, `click`). "
                        "Emit `noop` if still incomplete, nothing needs action yet, or the intent is destructive/irreversible."
                    )
                elif step == 1 and proactive_watch:
                    attach_frame = initial_frame
                    pin_turn = False
                    active_watch_block = (
                        "Active pending watches/tasks (keep monitoring these; do NOT repeat already-resolved alerts):\n"
                        + "\n".join(f"- {item}" for item in self._active_watch_items)
                        + "\n"
                        if self._active_watch_items
                        else ""
                    )
                    fast_user_text = (
                        f"[MODE: FAST_ACTION]\n"
                        f"Timestamp: {format_ts()}\n"
                        f"Trigger: proactive_screen_change (changed_area={change_ratio * 100:.1f}%)\n"
                        f"{_res_note(attach_frame)}"
                        f"{active_watch_block}"
                        "The screen visually changed while you are observing live. Compare this new screenshot against the previous screenshot(s) in the conversation.\n"
                        "If the user asked you to monitor, watch, or report/narrate screen changes (or if an active interaction/condition calls for a response), immediately report what changed via `say \"...\"` (plus `done`) or take ONE action; output `noop` ONLY when no watch/narration is active and no proactive assistance is needed."
                    )
                elif step == 1 and not self._initial_frame_recorded:
                    attach_frame = initial_frame
                    pin_turn = True
                    self._initial_frame_recorded = True
                    frame_info = (
                        f"Initial screenshot seq={attach_frame.seq} captured at {attach_frame.ts_str} "
                        f"(archived in {self.history.history_path})."
                        if attach_frame is not None
                        else f"History archived in {self.history.history_path}."
                    )
                    fast_user_text = (
                        f"[MODE: FAST_ACTION]\n"
                        f"Timestamp: {format_ts()}\n"
                        f"User request ({source}): {goal}\n"
                        f"{frame_info}\n"
                        f"{_res_note(attach_frame)}"
                        f"Step: {step}/{self.cfg.agent.max_steps_per_task}\n"
                        + _FAST_OUTPUT
                    )
                elif step == 1:
                    attach_frame = initial_frame
                    fast_user_text = (
                        f"[MODE: FAST_ACTION]\n"
                        f"Timestamp: {format_ts()}\n"
                        f"New user request ({source}): {goal}\n"
                        f"{_res_note(attach_frame)}"
                        f"Step: {step}/{self.cfg.agent.max_steps_per_task}\n"
                        + _FAST_OUTPUT
                    )
                elif not from_reflect:
                    # Fast closed-loop continuation: feed the freshly captured post-action screenshot
                    # AND any chronological motion frames + live audio updates that arrived AFTER it!
                    live_frames = self._drain_live_frames(
                        label=f"live_step_{step}",
                        min_ts=pending_fast_frame.ts if pending_fast_frame is not None else None,
                    )
                    if pending_fast_frame is not None:
                        live_frames = [fr for fr in live_frames if fr.seq != pending_fast_frame.seq]
                        live_frames.append(pending_fast_frame)
                        live_frames.sort(key=lambda fr: (fr.ts, fr.seq))
                    pending_fast_frame = None
                    motion_note = ""
                    if len(live_frames) >= 2:
                        had_live_motion = True
                        attach_frame, attach_extra_frames = self._sample_motion_frames(live_frames, max_frames=5)
                        shown_frames = ([attach_frame] if attach_frame else []) + attach_extra_frames
                        seq_desc = " -> ".join(f"seq={f.seq}@{f.ts_str}" for f in shown_frames)
                        motion_note = (
                            f"Motion sequence attached ({len(shown_frames)} chronological frames: {seq_desc}; "
                            "the last attached image is the current live screen).\n"
                        )
                    elif len(live_frames) == 1:
                        attach_frame = live_frames[0]
                    else:
                        attach_frame = None
                    stream_notes = ""
                    if self._live_stream_notes:
                        stream_notes = "Live stream updates:\n- " + "\n- ".join(self._live_stream_notes) + "\n"
                        self._live_stream_notes.clear()
                    self._live_speech_event.clear()
                    plan_line = f"Active plan from planner: {active_plan}\n" if active_plan else ""
                    res_frame = attach_extra_frames[-1] if attach_extra_frames else attach_frame
                    fast_user_text = (
                        f"[MODE: FAST_ACTION]\n"
                        f"Timestamp: {format_ts()}\n"
                        f"Goal: {goal}\n"
                        f"{_res_note(res_frame)}"
                        f"Step: {step}/{self.cfg.agent.max_steps_per_task} (fast {burst_steps}/{self.cfg.agent.fast_burst_max_steps})\n"
                        f"Previous action: {pending_fast_summary}\n"
                        f"{motion_note}"
                        f"{post_action_stale_note}{stream_notes}"
                        f"{plan_line}"
                        "Inspect the latest screenshot and stream updates. If complete, emit `done \"brief summary\"`. "
                        + _FAST_OUTPUT
                    )
                    pending_fast_summary = ""
                else:
                    # Previous reflect turn already appended the pre-think screenshot & JSON plan.
                    # If the screen kept changing in real time while planning, attach up to 3 chronological
                    # post-think frames ending with the freshest live frame!
                    from_reflect = False
                    for fresh in self._drain_live_frames(label=f"after_think_{step}"):
                        if not post_think_frames or fresh.seq != post_think_frames[-1].seq:
                            post_think_frames.append(fresh)
                    think_update_note = ""
                    if post_think_frames:
                        had_live_motion = len(post_think_frames) >= 2
                        attach_frame, attach_extra_frames = self._sample_motion_frames(post_think_frames, max_frames=5)
                        seq_span = (
                            f"seq={post_think_frames[0].seq}..{post_think_frames[-1].seq}"
                            if len(post_think_frames) > 1
                            else f"seq={post_think_frames[-1].seq}"
                        )
                        think_update_note = (
                            f"Live screen updated while planning ({len(post_think_frames)} frame(s) archived: {seq_span}). "
                            "Verify the latest live screenshot below before acting (re-ground coordinates or adapt if the scene moved).\n"
                        )
                        post_think_frames = []
                    stream_notes = ""
                    if self._live_stream_notes:
                        stream_notes = "Live stream updates during planning:\n- " + "\n- ".join(self._live_stream_notes) + "\n"
                        self._live_stream_notes.clear()
                    self._live_speech_event.clear()
                    recall_block = (
                        f"\nRecalled excerpts from {self.history.history_path}:\n{recalled_history}\n"
                        if recalled_history
                        else "\n"
                    )
                    res_frame = attach_extra_frames[-1] if attach_extra_frames else attach_frame
                    fast_user_text = (
                        f"[MODE: FAST_ACTION]\n"
                        f"Timestamp: {format_ts()}\n"
                        f"Goal: {goal}\n"
                        f"{_res_note(res_frame)}"
                        f"Step: {step}/{self.cfg.agent.max_steps_per_task}\n"
                        f"{think_update_note}"
                        f"{post_action_stale_note}{stream_notes}"
                        f"Execute the planner's next_action_plan: {active_plan}"
                        f"{recall_block}"
                        + _FAST_OUTPUT
                    )
                    recalled_history = ""

                latest_attached = attach_extra_frames[-1] if attach_extra_frames else attach_frame
                if latest_attached is not None:
                    self._last_visual_seq_seen = latest_attached.seq
                post_action_stale_note = ""
                ephemeral_probe = step == 1 and (proactive_watch or early_partial or handoff is not None)

                def _commit_ephemeral_user() -> None:
                    if self.memory.append_user(
                        fast_user_text, frame=attach_frame, extra_frames=attach_extra_frames or None, tag=f"fast_prompt_step_{step}"
                    ):
                        st = self.memory.stats()
                        self.history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])

                if ephemeral_probe:
                    action_messages = self.memory.messages_with_ephemeral_user(
                        fast_user_text, frame=attach_frame, extra_frames=attach_extra_frames or None
                    )
                else:
                    evicted_fast = self.memory.append_user(
                        fast_user_text,
                        frame=attach_frame,
                        extra_frames=attach_extra_frames or None,
                        tag="initial_fast_action" if pin_turn else f"fast_prompt_step_{step}",
                        pinned=pin_turn,
                    )
                    if evicted_fast:
                        st = self.memory.stats()
                        self.history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])
                    action_messages = self.memory.messages()

                parser = LineActionParser()
                raw_chunks: list[str] = []
                step_results: list[ActionResult] = []
                cmd_queue: asyncio.Queue[ActionCommand | None] = asyncio.Queue()
                transfer = handoff if step == 1 else None
                dispatched = 0
                rejected = ""
                independent = False

                def valid_dispatch(cmd: ActionCommand) -> bool:
                    nonlocal rejected
                    check_owner()
                    if not transfer:
                        return True
                    if interrupted_stream:
                        return False
                    reason = transfer.validate(intent.basis(), cmd, dispatched)
                    if reason == "basis_match" or (independent and reason == "independent_action"):
                        return True
                    rejected = reason
                    return False

                async def executor_worker() -> None:
                    nonlocal dispatched, rejected
                    while True:
                        cmd = await cmd_queue.get()
                        if cmd is None:
                            return
                        check_owner()
                        if intent and (transfer or cmd.verb not in _INTENT_NONBLOCKING):
                            await intent.settle(epoch)
                            if is_replay(cmd, intent.no_replay):
                                raise RuntimeError("Action already dispatched. Check the result before retrying.")
                        if not self._resume_event.is_set():
                            paused = time.monotonic()
                            try:
                                await asyncio.wait_for(self._resume_event.wait(), timeout=6.0)
                            except TimeoutError:
                                self._resume_event.set()
                            timing.mark("action_resumed", step=step, pause_ms=timing.elapsed(paused))
                        if self._cancel_event.is_set():
                            continue
                        if early_partial and cmd.verb.lower() not in _EARLY_PARTIAL_SAFE_VERBS:
                            res = ActionResult(
                                command=cmd,
                                ok=True,
                                error="deferred_until_final_speech",
                                elapsed_ms=0.0,
                                simulated=True,
                            )
                            step_results.append(res)
                            continue
                        if not valid_dispatch(cmd):
                            return
                        await self._emit("action.emit", step=step, raw=cmd.raw, verb=cmd.verb, args=cmd.args)
                        if transfer:
                            await intent.settle(epoch)
                            if not valid_dispatch(cmd):
                                return
                        if cmd.verb == "wait":
                            # Event-driven interruptible wait:
                            # - Wakes immediately (<1ms) when live speech arrives.
                            # - For visual animations, collects a compact multi-frame motion burst rather than aborting on 1 frame.
                            t_w0 = time.perf_counter()
                            wait_ms = max(50, min(int(cmd.args.get("ms", 500)), 2500))
                            if not self._live_speech_event.is_set() and not self._cancel_event.is_set():
                                if not self._live_stream_frames and not self._live_stream_notes:
                                    self._live_stream_event.clear()
                                    try:
                                        await asyncio.wait_for(self._live_stream_event.wait(), timeout=wait_ms / 1000.0)
                                    except TimeoutError:
                                        pass
                                    # If woken by visual motion (not speech), allow up to 180ms coalesce to capture trajectory frames
                                    rem_s = (wait_ms / 1000.0) - (time.perf_counter() - t_w0)
                                    if not self._live_speech_event.is_set() and self._live_stream_frames and rem_s > 0.04:
                                        try:
                                            await asyncio.wait_for(self._live_speech_event.wait(), timeout=min(0.18, rem_s))
                                        except TimeoutError:
                                            pass
                                elif self._live_stream_frames:
                                    # Ongoing continuous animation: observe up to min(wait_ms, 550ms), waking instantly on speech
                                    try:
                                        await asyncio.wait_for(self._live_speech_event.wait(), timeout=min(wait_ms, 550) / 1000.0)
                                    except TimeoutError:
                                        pass
                            res = ActionResult(
                                command=cmd,
                                ok=True,
                                elapsed_ms=(time.perf_counter() - t_w0) * 1000.0,
                            )
                        else:
                            check_owner()
                            if intent:
                                if not transfer and cmd.verb not in _INTENT_NONBLOCKING:
                                    await intent.settle(epoch)
                                check_owner()
                                intent.action_id += 1
                                dispatched += 1
                                intent.inflight = cmd.raw
                                if transfer:
                                    intent.dispatch_basis = (intent.basis(), independent)
                                timing.mark("action_dispatch", epoch=epoch, action_id=intent.action_id, verb=cmd.verb,
                                            frame=self._latest_frame.seq if self._latest_frame else 0)
                            try:
                                res = await self.executor.execute(cmd, self._latest_frame)
                            except DispatchChanged as exc:
                                rejected = str(exc)
                                return
                            except Exception:
                                if intent:
                                    intent.unknown_result = True
                                    intent.no_replay.add(cmd.raw)
                                    intent.progress.append(f"{cmd.raw} -> unknown, verify before proceeding")
                                raise
                            finally:
                                if intent:
                                    intent.inflight = ""
                                    intent.dispatch_basis = None
                            if intent and cmd.verb not in {"done", "noop"}:
                                if res.ok and cmd.verb not in {"escalate", "clear", "label"}:
                                    intent.confirm_start(epoch, "START_ACCEPTED")
                                intent.progress.append(f"{cmd.raw} -> {'ok' if res.ok else res.error or 'unknown'}")
                                if not res.ok and res.error in (None, "no acknowledgement"):
                                    intent.unknown_result = True
                                    intent.no_replay.add(cmd.raw)
                                    step_results.append(res)
                                    if transfer:
                                        rejected = "unknown_result"
                                        return
                                    raise RuntimeError("Action outcome unknown. Check the screen before continuing.")
                        step_results.append(res)
                        check_owner()
                        await self._emit("action.result", step=step, **res.to_dict())
                        if cmd.verb == "say" and str(cmd.args.get("text", "")).strip():
                            await self._emit("assistant.reply", step=step, source="fast", text=str(cmd.args["text"]).strip())

                interrupted_stream = False

                async def fast_stream():
                    check_owner()
                    async with aclosing(self.llm.stream_fast_action(action_messages)) as stream:
                        async for chunk in stream:
                            yield chunk

                def enqueue(cmd: ActionCommand) -> bool:
                    check_owner()
                    if rejected:
                        return False
                    raw_chunks.append(cmd.raw + "\n")
                    cmd_queue.put_nowait(cmd)
                    return True

                worker = asyncio.create_task(executor_worker())
                try:
                    if transfer:
                        reason = transfer.validate(intent.basis())
                        candidate = None
                        try:
                            if reason in ("basis_match", "screen_dependent"):
                                reason, candidate = await transfer.read(
                                    intent.timeout, reason == "screen_dependent", enqueue, check_owner,
                                )
                                interrupted_stream = reason in ("timeout", "stream_disconnected")
                        finally:
                            await intent.close_handoff(transfer)
                        await intent.settle(epoch)
                        check_owner()
                        if candidate:
                            reason = transfer.validate(intent.basis(), candidate)
                            independent = reason == "independent_action"
                            if independent or reason == "basis_match":
                                enqueue(candidate)
                        if interrupted_stream:
                            timing.mark("handoff_disconnected", epoch=epoch, reason=reason)
                    elif step == 1 and instant_clear:
                        raw_chunks.append(instant_clear.raw)
                        cmd_queue.put_nowait(instant_clear)
                    else:
                        timing.mark("fast_start", step=step)
                        fast_started = time.monotonic()
                        output = fast_stream() if scheduler else self.llm.stream_fast_action(action_messages)
                        async for delta in output:
                            check_owner()
                            if self._cancel_event.is_set():
                                break
                            if not raw_chunks:
                                timing.mark("fast_first_text", step=step, ttft_ms=timing.elapsed(fast_started))
                            raw_chunks.append(delta)
                            for cmd in parser.feed(delta):
                                cmd_queue.put_nowait(cmd)
                        if not self._cancel_event.is_set() and not interrupted_stream:
                            for cmd in parser.flush():
                                cmd_queue.put_nowait(cmd)
                            if parser.invalid_blocks or parser.incomplete_blocks:
                                timing.mark(
                                    "dsml_rejected", step=step, invalid=parser.invalid_blocks,
                                    incomplete=parser.incomplete_blocks, length=sum(map(len, raw_chunks)),
                                )
                            timing.mark("fast_end", step=step, elapsed_ms=timing.elapsed(fast_started))
                    cmd_queue.put_nowait(None)
                    if intent:
                        await asyncio.shield(worker)
                    else:
                        await worker
                except BaseException as exc:
                    if transfer and isinstance(exc, asyncio.CancelledError):
                        timing.mark("handoff_stale", epoch=epoch,
                                    reason="stopped" if intent.basis().stopped else "epoch_changed")
                    if intent and intent.inflight and not self._cancel_event.is_set():
                        cmd_queue.put_nowait(None)
                    else:
                        worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                    if scheduler and scheduler.execution_epoch != epoch:
                        if step_results:
                            self.history.log_actions(step, "\n".join(r.command.raw for r in step_results), step_results)
                        raise
                    # Lossless interrupt commit: record already-executed lines so KV cache & action state stay intact!
                    executed_lines = [r.command.raw for r in step_results if r.command.verb != "noop"]
                    partial_reply = (
                        "\n".join(executed_lines) + "\n# interrupted by user"
                        if executed_lines
                        else "# interrupted by user before any action executed"
                    )
                    self.history.log_actions(step, partial_reply, step_results, ttft_ms=self.llm.last_ttft_ms)
                    if not ephemeral_probe or executed_lines:
                        if ephemeral_probe:
                            _commit_ephemeral_user()
                        self.memory.append_assistant(partial_reply, tag=f"fast_interrupted_step_{step}")
                    raise

                check_owner()
                if transfer:
                    reason = rejected or reason
                    reused = reason in ("basis_match", "independent_action")
                    timing.mark("handoff_reused" if reused else "handoff_stale", epoch=epoch,
                                reason=reason, action_id=intent.action_id, revision=revision)
                    if not step_results:
                        # Rebuild the prompt once from the latest plan, outside the transferred stream.
                        handoff = None
                        step = burst_steps = 0
                        initial_frame = await capture_initial()
                        await intent.settle(epoch)
                        continue
                    interrupted_stream |= bool(rejected)
                    if independent:
                        intent.no_replay.update(r.command.raw for r in step_results)
                if self._cancel_event.is_set():
                    final_status = "stopped"
                    break

                fast_usage = {} if instant_clear and step == 1 else dict(self.llm.last_usage)
                ttft_ms = 0.0 if instant_clear and step == 1 else self.llm.last_ttft_ms
                self.memory.record_usage(fast_usage)
                raw_action_text = "".join(raw_chunks).strip() or "noop"
                if interrupted_stream:
                    raw_action_text = "\n".join(r.command.raw for r in step_results) or "noop"
                    intent.no_replay.update(r.command.raw for r in step_results if r.command.verb not in {"done", "noop"})
                self.history.log_actions(step, raw_action_text, step_results, ttft_ms=ttft_ms)

                # Early partial-speech speculative step: execute at most 1 safe prep action,
                # capture the updated post-action frame, and return immediately without slow reflection.
                if early_partial:
                    executed_safe = [
                        r for r in step_results
                        if r.command.verb.lower() in _EARLY_PARTIAL_SAFE_VERBS
                        and r.command.verb.lower() != "noop"
                        and not r.error
                    ]
                    if executed_safe:
                        _commit_ephemeral_user()
                        self.memory.append_assistant(raw_action_text, tag=f"fast_reply_step_{step}")
                        acted_any = True
                        if any(r.command.verb not in _OVERLAY_VERBS for r in executed_safe):
                            if self.cfg.agent.post_action_settle_ms > 0 and not self.cfg.agent.dry_run:
                                await asyncio.sleep(self.cfg.agent.post_action_settle_ms / 1000.0)
                            if all(r.command.verb == "wait" for r in executed_safe):
                                self._capture_if_enabled("after_early_action")
                            else:
                                await self._capture_post_action_frame(
                                    "after_early_action",
                                    fresh_after=time.time(),
                                )
                        final_status = "early_acted"
                    else:
                        final_status = "early_noop"
                    all_steps.append({
                        "step": step,
                        "fast_ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                        "fast_usage": fast_usage,
                        "actions": [r.to_dict() for r in step_results],
                        "reflection": None,
                    })
                    break

                # Proactive screen watch returning `noop` keeps rolling memory 100% unpolluted (Design 3):
                # frame is still archived on disk in HistoryStore, while KV-cache prefix stays untouched!
                has_real_action = any(r.command.verb != "noop" for r in step_results)
                if proactive_watch and step == 1 and not has_real_action:
                    final_status = "noop"
                    all_steps.append({
                        "step": step,
                        "fast_ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                        "fast_usage": fast_usage,
                        "actions": [r.to_dict() for r in step_results],
                        "reflection": None,
                    })
                    break

                if ephemeral_probe:
                    _commit_ephemeral_user()
                self.memory.append_assistant(raw_action_text, tag=f"fast_reply_step_{step}")

                if proactive_watch and step == 1 and has_real_action:
                    acted_any = True
                    self._state = "running"
                    self._tasks_processed += 1
                    first_summary = next((r.command.raw for r in step_results if r.command.verb != "noop"), "Proactive assist")
                    await self._emit("task.started", goal=f"[Proactive] {first_summary[:80]}", source="screen_watch")

                had_gui_action = any(
                    r.command.verb not in ("say", "done", "noop", "escalate", *_OVERLAY_VERBS) for r in step_results
                )
                had_overlay = any(r.command.verb in _OVERLAY_VERBS for r in step_results)
                any_overlay_executed_in_task |= had_overlay
                is_pure_wait = bool(step_results) and all(r.command.verb == "wait" for r in step_results)
                fast_escalated = any(r.command.verb == "escalate" for r in step_results)
                if had_gui_action:
                    any_gui_executed_in_task = True
                if had_gui_action and not is_pure_wait and self.cfg.agent.post_action_settle_ms > 0 and not self.cfg.agent.dry_run:
                    settling = time.monotonic()
                    await asyncio.sleep(self.cfg.agent.post_action_settle_ms / 1000.0)
                    timing.mark("settled", step=step, elapsed_ms=timing.elapsed(settling))

                post_frame: ScreenFrame | None = None
                post_frame_fresh = True
                if had_gui_action and not (is_pure_wait and self._live_stream_frames):
                    capture_started = time.monotonic()
                    if is_pure_wait:
                        post_frame = self._capture_if_enabled(f"after_step_{step}")
                    else:
                        post_frame, post_frame_fresh = await self._capture_post_action_frame(
                            f"after_step_{step}",
                            fresh_after=time.time(),
                        )
                    timing.mark("post_frame", step=step, elapsed_ms=timing.elapsed(capture_started),
                                available=post_frame is not None, fresh=post_frame_fresh)
                if had_gui_action and not is_pure_wait and not post_frame_fresh:
                    post_action_stale_note = (
                        "IMPORTANT: the post-action screenshot above could NOT be confirmed as fresh "
                        "(screen stream lagged behind your last action). Do NOT blindly repeat a toggle action "
                        "such as pressing space or clicking play/pause; emit `wait 600` and re-check first.\n"
                    )
                marker_pt: tuple[int, int] | None = None
                if post_frame is not None and had_gui_action and not is_pure_wait:
                    post_frame, marker_pt = self._annotate_pointer_marker(
                        post_frame,
                        step_results,
                        coord_space=self.cfg.agent.coord_space,
                    )
                burst_action_results.extend(step_results)
                if transfer and interrupted_stream:
                    check_owner()
                    await intent.settle(epoch)
                    pending_fast_frame = post_frame or initial_frame
                    pending_fast_summary = "Stream interrupted. Verify the screen and continue without replay."
                    continue

                step_signature = "|".join(r.command.raw.strip().lower() for r in step_results)
                if is_pure_wait:
                    # Consecutive `wait` steps are normal when observing live motion; allow extended fast observation
                    # while frames are actively changing so slow reflection never interrupts mid-animation.
                    consecutive_waits += 1
                    cycle_len = 0
                    active_motion_now = had_live_motion or bool(self._live_stream_frames) or (attach_frame is not None and step > 1)
                    wait_cap = 16 if (had_live_motion or bool(self._live_stream_frames)) else 8
                    repeated_same_action = consecutive_waits >= wait_cap
                    if active_motion_now and burst_steps >= self.cfg.agent.fast_burst_max_steps - 1 and consecutive_waits < wait_cap:
                        burst_steps = max(1, self.cfg.agent.fast_burst_max_steps - 2)
                else:
                    consecutive_waits = 0
                    if had_gui_action and step_signature:
                        recent_signatures.append(step_signature)
                        if len(recent_signatures) > 8:
                            recent_signatures = recent_signatures[-8:]
                    cycle_len = _detect_cycle(recent_signatures) if had_gui_action else 0
                    repeated_same_action = cycle_len > 0

                fast_emitted_done = any(r.command.verb == "done" for r in step_results)
                fast_stopped = (
                    (not step_results)
                    or fast_emitted_done
                    or fast_escalated
                    or (not had_gui_action)
                    or repeated_same_action
                    or (burst_steps >= max(1, self.cfg.agent.fast_burst_max_steps))
                    or (step >= self.cfg.agent.max_steps_per_task)
                )

                if not fast_stopped:
                    # Keep running in the ultra-fast no-CoT closed loop until Fast finishes, loops, or hits burst cap!
                    pending_fast_frame = post_frame
                    summary = "; ".join(
                        f"{r.command.raw} -> {'OK' if r.ok else f'ERR({r.error})'}" for r in step_results
                    )
                    if marker_pt is not None:
                        summary += f" (red crosshair marks exact landing point {marker_pt[0]}, {marker_pt[1]})"
                    pending_fast_summary = summary
                    from_reflect = False
                    all_steps.append({
                        "step": step,
                        "fast_ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                        "fast_usage": fast_usage,
                        "actions": [r.to_dict() for r in step_results],
                        "reflection": None,
                    })
                    continue

                # Smart reflection policy:
                #   - A successful overlay-only turn is complete even in always-reflect mode.
                #   - For ANY task that executed GUI actions (or had errors/loops/empty stop), ALWAYS call
                #     the Slow Planner/Verifier once the fast loop stops so complex tasks never end prematurely!
                had_error = any(not r.ok for r in burst_action_results)
                hit_burst_cap = (burst_steps >= max(1, self.cfg.agent.fast_burst_max_steps)) and not fast_emitted_done
                empty_stop = not step_results
                fast_gave_up_noop = (not has_real_action) and (not proactive_watch)
                needs_reflect = (
                    self.cfg.agent.reflect_mode.lower() == "always"
                    or any_gui_executed_in_task
                    or fast_escalated
                    or fast_gave_up_noop
                    or had_error
                    or repeated_same_action
                    or hit_burst_cap
                    or empty_stop
                )

                # ScreenCaptureKit excludes our HUD, so the reflector cannot verify it visually.
                if (
                    any_overlay_executed_in_task
                    and not any_gui_executed_in_task
                    and not had_error
                    and not fast_escalated
                    and (fast_emitted_done or (not had_gui_action and had_overlay))
                ):
                    needs_reflect = False

                # Proactive screen-watch pure commentary/alert (`say` without GUI clicks/errors/escalate):
                # `say "..."` already streamed immediately to the user (0ms added alert latency).
                # Design 2: when the user has prior active requests in this session, run low-think System 2
                # state cleanup right after speaking to remove ONLY the fulfilled alert while preserving
                # every unfinished outer/nested watch task verbatim!
                if (
                    proactive_watch
                    and has_real_action
                    and not any_gui_executed_in_task
                    and not had_error
                    and not fast_escalated
                ):
                    spoken_lines = [
                        str(r.command.args.get("text", "")).strip()
                        for r in step_results
                        if r.command.verb == "say" and str(r.command.args.get("text", "")).strip()
                    ]
                    if spoken_lines and self._user_request_count > 0 and not self._cancel_event.is_set():
                        snapshot = copy.deepcopy(self.memory) if scheduler else self.memory
                        cleanup = await self.reflector.cleanup_proactive_state(
                            spoken_summary="\n".join(spoken_lines),
                            current_watches=list(self._active_watch_items),
                            memory=snapshot,
                            step=step,
                        )
                        check_owner()
                        self.memory = snapshot
                        self._active_watch_items = (
                            list(cleanup.remaining_active_watches) if cleanup.should_keep_watching else []
                        )
                        await self._emit(
                            "reflection.state_cleanup",
                            step=step,
                            resolved_items=cleanup.resolved_items,
                            remaining_active_watches=list(self._active_watch_items),
                            should_keep_watching=cleanup.should_keep_watching,
                            elapsed_ms=round(cleanup.elapsed_ms, 1),
                        )
                    needs_reflect = False

                if not needs_reflect:
                    all_steps.append({
                        "step": step,
                        "fast_ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                        "fast_usage": fast_usage,
                        "actions": [r.to_dict() for r in step_results],
                        "reflection": None,
                    })
                    if intent and not await intent.finish(epoch, revision, True):
                        pending_fast_frame = post_frame
                        continue
                    final_status = "completed"
                    break

                # ============================================================
                # (b) POST-BURST LOW-THINK PLANNER & VERIFIER PHASE:
                #     Verifies completion quality and produces an ordered
                #     milestone plan that persists across the next fast burst!
                #     Records changed live frames in background while thinking
                #     so real-time dynamic apps/games have ZERO visual blind spots.
                # ============================================================
                if cycle_len > 0:
                    loop_note = (
                        f"Fast executor entered a {cycle_len}-step repeating loop ({' -> '.join(recent_signatures[-cycle_len:])}). "
                        "Abandon this failing sequence and choose a completely different strategy toward the main goal."
                    )
                elif consecutive_waits >= 6:
                    loop_note = (
                        f"Fast executor waited {consecutive_waits} consecutive steps without acting. "
                        "Check the latest screen state and decide whether to act now or conclude."
                    )
                elif fast_gave_up_noop:
                    loop_note = (
                        "Fast executor emitted `noop` without answering or acting on the user's direct request. "
                        "Do not leave a user request unanswered: set task_completed=false, should_continue=true, and instruct the fast executor to reply via `say \"...\"` + `done` or perform the requested action."
                    )
                else:
                    loop_note = ""

                if post_frame is None and self._live_stream_frames:
                    drained_pre_reflect = self._drain_live_frames(label=f"pre_reflect_{step}")
                    if drained_pre_reflect:
                        post_frame = drained_pre_reflect[-1]

                think_captured_frames: list[ScreenFrame] = []
                think_stop = asyncio.Event()

                async def _record_frames_during_think() -> None:
                    interval_s = max(0.18, self.cfg.agent.think_frame_interval_ms / 1000.0)
                    last_raw_bytes: bytes | None = self._latest_frame.jpeg_bytes if self._latest_frame is not None else None
                    while not think_stop.is_set() and not self._cancel_event.is_set():
                        if not self._live_stream_frames:
                            self._live_stream_event.clear()
                            try:
                                await asyncio.wait_for(self._live_stream_event.wait(), timeout=interval_s)
                            except TimeoutError:
                                pass
                        if think_stop.is_set() or self._cancel_event.is_set():
                            break
                        candidates: list[ScreenFrame] = []
                        if self._live_stream_frames:
                            candidates.extend(self._live_stream_frames)
                            self._live_stream_frames.clear()
                        elif self._frame_provider is not None:
                            try:
                                cand = await asyncio.to_thread(self._frame_provider, self._frame_seq + 1)
                                if cand is not None:
                                    candidates.append(cand)
                            except Exception:
                                pass
                        for cand in candidates:
                            if cand.jpeg_bytes == last_raw_bytes:
                                continue
                            ratio = await asyncio.to_thread(self._visual_diff_ratio, last_raw_bytes, cand.jpeg_bytes)
                            if ratio < 0.015:
                                continue
                            last_raw_bytes = cand.jpeg_bytes
                            prev_seq = self._frame_seq
                            saved = self._ingest_live_frame(cand, label="during_think")
                            if saved.seq != prev_seq:
                                think_captured_frames.append(saved)

                think_recorder = asyncio.create_task(_record_frames_during_think())
                try:
                    await self._emit("reflection.started", step=step)
                    check_owner()
                    if intent and revision != intent.goal_revision:
                        pending_fast_frame = post_frame
                        continue
                    snapshot = copy.deepcopy(self.memory) if scheduler else self.memory
                    report = await self.reflector.evaluate(
                        goal=goal,
                        step=step,
                        action_results=burst_action_results,
                        memory=snapshot,
                        post_action_frame=post_frame,
                        history_path=str(self.history.history_path),
                        loop_note=loop_note,
                        frame_warning=post_action_stale_note,
                        history_bounds=self.history.time_bounds(),
                        session_index=self.history.session_index(),
                    )
                    check_owner()
                    self.memory = snapshot
                    burst_action_results = []
                    burst_steps = 0
                    recent_signatures.clear()
                    consecutive_waits = 0
                    from_reflect = True
                    if report.evicted_before_call:
                        st = self.memory.stats()
                        self.history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])

                    decision = report.decision
                    self._last_reflection = decision
                    self.history.log_reflection(
                        step,
                        decision,
                        elapsed_ms=report.elapsed_ms,
                        reasoning_preview=report.reasoning_content,
                    )

                    # Slow-model tool loop: supports BOTH interval history recall (actions + screenshots)
                    # AND controlled local bash execution (`run_bash ...`), strictly Append-Only for 100% KV hit.
                    tool_rounds = 0
                    max_tool_rounds = max(1, int(self.cfg.agent.slow_max_tool_rounds))
                    while decision.should_continue and tool_rounds < max_tool_rounds:
                        check_owner()
                        if intent and revision != intent.goal_revision:
                            break
                        recall_req = parse_recall_directive(decision.next_action_plan)
                        bash_cmd = (
                            parse_bash_directive(decision.next_action_plan)
                            if (recall_req is None and self.cfg.agent.allow_slow_bash)
                            else None
                        )
                        if recall_req is None and bash_cmd is None:
                            break
                        tool_rounds += 1
                        if recall_req is not None:
                            await self._emit("history.recalling", step=step, request=decision.next_action_plan[:80])
                            check_owner()
                            recalled = self.history.recall_window(
                                recall_req["start"],
                                recall_req["end"],
                                last_seconds=recall_req["last_seconds"],
                                keyword=recall_req["keyword"],
                                range_kind=recall_req.get("range_kind"),
                                range_start=recall_req.get("range_start"),
                                range_end=recall_req.get("range_end"),
                            )
                            self.history.log_recall(recalled)
                            await self._emit(
                                "history.recalled",
                                step=step,
                                range=recalled.range_desc or f"{recalled.start_ts_str}..{recalled.end_ts_str}",
                                keyword=recalled.keyword,
                                matched_lines=recalled.total_matched_lines,
                                attached_frames=len(recalled.frames),
                            )
                            check_owner()
                            snapshot = copy.deepcopy(self.memory) if scheduler else self.memory
                            report = await self.reflector.evaluate_with_recall(
                                goal=goal,
                                step=step,
                                memory=snapshot,
                                recalled=recalled,
                                history_path=str(self.history.history_path),
                                recall_index=tool_rounds,
                            )
                        else:
                            assert bash_cmd is not None
                            await self._emit("bash.started", step=step, command=bash_cmd)
                            if intent:
                                await intent.settle(epoch)
                                if revision != intent.goal_revision:
                                    break
                            check_owner()
                            bash_res = await run_safe_bash(
                                bash_cmd,
                                cwd=self.history.session_dir,
                                timeout_s=self.cfg.agent.slow_bash_timeout_s,
                            )
                            self.history.log_bash(
                                bash_res.command,
                                exit_code=bash_res.exit_code,
                                elapsed_ms=bash_res.elapsed_ms,
                                stdout=bash_res.stdout,
                                stderr=bash_res.stderr,
                                blocked=bash_res.blocked,
                            )
                            await self._emit(
                                "bash.result",
                                step=step,
                                command=bash_res.command,
                                exit_code=bash_res.exit_code,
                                blocked=bash_res.blocked,
                                timed_out=bash_res.timed_out,
                                elapsed_ms=round(bash_res.elapsed_ms, 1),
                            )
                            check_owner()
                            snapshot = copy.deepcopy(self.memory) if scheduler else self.memory
                            report = await self.reflector.evaluate_with_bash(
                                goal=goal,
                                step=step,
                                memory=snapshot,
                                bash_result=bash_res,
                                tool_index=tool_rounds,
                            )
                        check_owner()
                        self.memory = snapshot
                        if report.evicted_before_call:
                            st = self.memory.stats()
                            self.history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])
                        decision = report.decision
                        self._last_reflection = decision
                        self.history.log_reflection(
                            step,
                            decision,
                            elapsed_ms=report.elapsed_ms,
                            reasoning_preview=report.reasoning_content,
                        )
                finally:
                    think_stop.set()
                    think_recorder.cancel()
                    await asyncio.gather(think_recorder, return_exceptions=True)

                # Grab any final post-think frames if the screen actually changed meaningfully while thinking
                if self._live_stream_frames:
                    for saved_end in self._drain_live_frames(label="during_think"):
                        if not think_captured_frames or saved_end.seq != think_captured_frames[-1].seq:
                            think_captured_frames.append(saved_end)
                elif self._frame_provider is not None and not decision.task_completed and decision.should_continue:
                    try:
                        end_cand = await asyncio.to_thread(self._frame_provider, self._frame_seq + 1)
                    except Exception:
                        end_cand = None
                    if end_cand is not None:
                        prev_b = (think_captured_frames[-1] if think_captured_frames else self._latest_frame)
                        ratio = await asyncio.to_thread(
                            self._visual_diff_ratio,
                            prev_b.jpeg_bytes if prev_b is not None else None,
                            end_cand.jpeg_bytes,
                        )
                        if ratio >= 0.015:
                            prev_seq = self._frame_seq
                            saved_end = self._ingest_live_frame(end_cand, label="during_think")
                            if saved_end.seq != prev_seq:
                                think_captured_frames.append(saved_end)
                post_think_frames = think_captured_frames
                check_owner()
                if intent and revision != intent.goal_revision:
                    if decision.task_completed:
                        intent.completed_revision = revision
                    active_plan = ""
                    continue

                ctx_stats = self.memory.stats()
                await self._emit(
                    "reflection.json",
                    step=step,
                    decision=decision.model_dump(),
                    elapsed_ms=round(report.elapsed_ms, 1),
                    usage=report.usage,
                    has_reasoning=bool(report.reasoning_content),
                )
                await self._emit("context.stats", **ctx_stats)

                all_steps.append({
                    "step": step,
                    "fast_ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                    "fast_usage": fast_usage,
                    "actions": [r.to_dict() for r in step_results],
                    "reflection": decision.model_dump(),
                    "reflection_elapsed_ms": round(report.elapsed_ms, 1),
                    "reflection_usage": report.usage,
                })

                if decision.task_completed:
                    if intent:
                        await intent.settle(epoch)
                        if revision != intent.goal_revision:
                            intent.completed_revision = revision
                            continue
                    # If the slow model returned `task_completed=true` WITH a user-facing `say "..."` in
                    # `next_action_plan` (e.g. right after `run_bash` or `recall_history`), deliver that
                    # bubble directly to the user so the answer is never silently dropped!
                    plan_txt = (decision.next_action_plan or "").strip()
                    if plan_txt:
                        say_cmd = parse_action_line(plan_txt.splitlines()[0])
                        if say_cmd is not None and say_cmd.verb == "say" and say_cmd.args.get("text"):
                            say_text = str(say_cmd.args["text"])
                            await self._emit("assistant.reply", step=step, text=say_text)
                            await self._emit("action.emit", step=step, raw=say_cmd.raw, verb=say_cmd.verb, args=say_cmd.args)
                            check_owner()
                            say_res = await self.executor.execute(say_cmd, post_frame or initial_frame)
                            await self._emit("action.result", step=step, **say_res.to_dict())
                            self.history.log_actions(step, say_cmd.raw, [say_res])
                    if intent and not await intent.finish(epoch, revision, True):
                        continue
                    final_status = "completed"
                    break
                if not decision.should_continue:
                    if intent and not await intent.finish(epoch, revision, False):
                        continue
                    final_status = "paused"
                    break
                active_plan = decision.next_action_plan

            if intent and final_status == "max_steps":
                await intent.settle(epoch)
                intent.running = False
                await self._emit("error", stage="intent", message="执行达到上限，剩余目标 " + intent.summary())
            # Once model output stops, proactively rollover if >= idle watermark & warm-prefill KV cache!
            if final_status != "stopped":
                llm_url = getattr(getattr(self.llm, "cfg", None), "base_url", "") or ""
                is_public_wan = bool(llm_url) and not llm_url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))
                if (
                    is_public_wan
                    and not getattr(self.llm, "_dedup_enabled", False)
                    and not early_partial
                    and not proactive_watch
                    and self.memory.stats()["attached_images"] > 6
                ):
                    self.memory.prune_old_images(keep_recent_frames=3)
                if self.memory.should_idle_rollover():
                    if self.memory.rollover_for_prefill():
                        st = self.memory.stats()
                        self.history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])
                self._schedule_background_prefill()

            result = {
                "status": final_status,
                "goal": goal,
                "history_file": str(self.history.history_path),
                "steps": all_steps,
                "last_reflection": self._last_reflection.model_dump() if self._last_reflection else None,
                "context": self.memory.stats(),
            }
            if acted_any:
                await self._emit("task.completed", status=final_status, goal=goal, total_steps=step)
            return result
        except asyncio.CancelledError:
            timing.mark("task_cancelled", step=step)
            raise
        except Exception as exc:
            timing.mark("task_error", step=step)
            check_owner()
            if intent:
                await intent.settle(epoch)
                intent.running = False
                await self._emit("error", stage="intent", message="未完成目标 " + intent.summary())
            await self._emit("error", message=str(exc), goal=goal, step=step)
            if acted_any:
                await self._emit("task.completed", status="error", goal=goal, total_steps=step)
            return {
                "status": "error",
                "goal": goal,
                "error": str(exc),
                "history_file": str(self.history.history_path),
                "steps": all_steps,
                "context": self.memory.stats(),
            }
        finally:
            if acted_any:
                self.last_action_finished_at = time.monotonic()
            if not scheduler or scheduler.execution_epoch == epoch:
                self._state = "idle"
                self._current_goal = None
            queued = self._pending_partial_text
            if early_partial and queued and not self._cancel_event.is_set():
                self._pending_partial_text = None
                text, trace = queued
                with timing.bind(trace, partial=True):
                    asyncio.create_task(self.submit_partial_speech(text, wait=False))

    async def aclose(self) -> None:
        if self.intent:
            await self.stop_current(reason="shutdown")
        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()
            await asyncio.gather(self._prefill_task, return_exceptions=True)
            self._prefill_task = None
        if not self.intent:
            await self.stop_current(reason="shutdown")
        if self.intent:
            if self.intent.secondary is not self.intent.primary:
                await self.intent.secondary.aclose()
            self.llm = self.intent.primary
        if self._owns_llm:
            if hasattr(self.llm, "aclose"):
                await self.llm.aclose()
        elif hasattr(self.llm, "release_remote_session"):
            await self.llm.release_remote_session()  # type: ignore[attr-defined]
        if self._owns_asr and hasattr(self.asr, "aclose"):
            await self.asr.aclose()  # type: ignore[attr-defined]
