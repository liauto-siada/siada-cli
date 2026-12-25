"""Regression tests for stale post-action screenshots (pause/play toggle loop)."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from typing import Any, AsyncIterator

from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _last_image_b64(messages: list[dict[str, Any]]) -> str:
    """Extract the last attached screenshot data-URL payload from the final user message."""
    content = messages[-1]["content"]
    assert isinstance(content, list), "expected multimodal user message with an image"
    for part in reversed(content):
        if isinstance(part, dict) and part.get("type") == "image_url":
            url = str(part["image_url"]["url"])
            return url.split(",", 1)[1]
    raise AssertionError("no image_url part attached")


def _prompt_text(messages: list[dict[str, Any]]) -> str:
    content = messages[-1]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))


class _ToggleLLM:
    """Fast model emits one `press space` then finishes after seeing the updated screenshot."""

    def __init__(self) -> None:
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms = 1.0
        self.fast_messages: list[list[dict[str, Any]]] = []
        self.reflect_calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_messages.append(list(messages))
        if len(self.fast_messages) == 1:
            yield "press space\n"
        else:
            yield 'done "paused"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls += 1
        return LLMCallResult(
            content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
            elapsed_ms=2.0,
        )

    async def aclose(self) -> None:
        return None


def test_post_action_capture_waits_for_fresh_frame_instead_of_reusing_stale_cache(tmp_path):
    old_jpg = _jpeg((20, 30, 40))
    new_jpg = _jpeg((230, 180, 40))
    old_ts = time.time() - 1.0
    release_at = {"t": 0.0}

    def provider(seq: int) -> ScreenFrame:
        # Simulates a cached ScreenCaptureKit "latest frame": the same old bytes/timestamp are returned
        # until the throttled stream catches up, after which a genuinely fresh frame becomes available.
        if release_at["t"] > 0 and time.monotonic() >= release_at["t"]:
            return ScreenFrame(jpeg_bytes=new_jpg, width=320, height=180, seq=seq, ts=time.time())
        return ScreenFrame(jpeg_bytes=old_jpg, width=320, height=180, seq=seq, ts=old_ts)

    async def execute(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        if cmd.verb == "press":
            # Action succeeded immediately, but the screen stream lags ~120ms behind it.
            release_at["t"] = time.monotonic() + 0.12
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.post_action_fresh_timeout_ms = 600
    llm = _ToggleLLM()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="fresh-wait"),
        frame_provider=provider,
    )

    t0 = time.monotonic()
    res = asyncio.run(rt.submit_text("暂停视频", wait=True))
    elapsed = time.monotonic() - t0

    assert res["status"] == "completed"
    assert len(llm.fast_messages) == 2
    # The second fast step must see the fresh paused frame, never the stale pre-action frame.
    shown_b64 = _last_image_b64(llm.fast_messages[1])
    assert shown_b64 == base64.b64encode(new_jpg).decode("ascii")
    assert shown_b64 != base64.b64encode(old_jpg).decode("ascii")
    assert "could NOT be confirmed as fresh" not in _prompt_text(llm.fast_messages[1])
    # It waited for the fresh frame (>=120ms) without hitting the timeout fallback.
    assert elapsed >= 0.12
    assert elapsed < 1.5


def test_post_action_capture_timeout_fallback_warns_model_not_to_retry_toggle(tmp_path):
    old_jpg = _jpeg((15, 25, 35))
    old_ts = time.time() - 2.0

    def provider(seq: int) -> ScreenFrame:
        return ScreenFrame(jpeg_bytes=old_jpg, width=320, height=180, seq=seq, ts=old_ts)

    async def execute(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.post_action_fresh_timeout_ms = 80
    llm = _ToggleLLM()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="fresh-timeout"),
        frame_provider=provider,
    )

    t0 = time.monotonic()
    res = asyncio.run(rt.submit_text("暂停视频", wait=True))
    elapsed = time.monotonic() - t0

    assert res["status"] == "completed"
    assert len(llm.fast_messages) == 2
    second_prompt = _prompt_text(llm.fast_messages[1])
    # Fallback frame is still attached, but the model is explicitly warned that it may predate the action.
    assert "could NOT be confirmed as fresh" in second_prompt
    assert "press space" in second_prompt
    assert elapsed >= 0.08
    assert elapsed < 1.5


def test_app_session_requests_on_demand_fresh_frame_after_action(tmp_path):
    old_jpg = _jpeg((10, 10, 10))
    new_jpg = _jpeg((240, 230, 60))

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.post_action_settle_ms = 0
    llm = _ToggleLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=HistoryStore(tmp_path, session_id="ff-base"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "c1",
                "ts": 0.0,
                "data": {
                    "client": "Skydive-Agent.app/0.3",
                    "displays": [{"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0, "origin": [0, 0]}],
                    "modes": ["drive", "dry-run"],
                    "mode": "drive",
                    "drive_consent": True,
                    "capabilities": ["fresh_frame"],
                },
            })
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["type"] == "computer.label.updated"

            # Initial cached ScreenCaptureKit frame (playing video).
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + old_jpg)
            ws.send_json({"type": "input.text.append", "id": "t1", "ts": 0.2, "data": {"text": "暂停视频"}})

            fresh_request_seen = False
            for _ in range(80):
                ev = ws.receive_json()
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.3,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                        })
                elif ev["type"] == "media.frame.request":
                    fresh_request_seen = True
                    req_id = ev["data"]["request_id"]
                    # App answers with a freshly captured paused frame.
                    ws.send_bytes(MEDIA_HEADER.pack(1, 0.4, 9) + new_jpg)
                    ws.send_json({
                        "type": "media.frame.result",
                        "id": "fr_result",
                        "ts": 0.41,
                        "data": {"request_id": req_id, "ok": True, "seq": 9},
                    })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert fresh_request_seen
            assert len(llm.fast_messages) == 2
            shown_b64 = _last_image_b64(llm.fast_messages[1])
            assert shown_b64 == base64.b64encode(new_jpg).decode("ascii")
            assert "could NOT be confirmed as fresh" not in _prompt_text(llm.fast_messages[1])


def test_post_action_frame_preserved_when_newer_motion_frames_arrive(tmp_path):
    """When live motion frames stream in right after `pending_fast_frame`, both the immediate
    post-action frame AND newer motion frames must be attached in chronological order."""
    init_jpg = _jpeg((10, 20, 30))
    post_click_jpg = _jpeg((220, 180, 20))
    later_motion_jpg = _jpeg((40, 210, 90))

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.auto_capture_screen = False
    cfg.agent.post_action_settle_ms = 0
    llm = _ToggleLLM()
    rt_holder: dict[str, SkyDiveRuntime] = {}

    def fresh_prov(seq: int) -> ScreenFrame:
        fr = ScreenFrame(jpeg_bytes=post_click_jpg, width=320, height=180, seq=seq, ts=time.time())
        # Simulate a fast animation frame arriving immediately after the post-action confirmation capture
        later = ScreenFrame(jpeg_bytes=later_motion_jpg, width=320, height=180, seq=seq + 100, ts=fr.ts + 0.05)
        rt_holder["rt"].push_live_stream_update(frame=later, change_ratio=0.25)
        return fr

    async def execute(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="motion-preserve"),
        fresh_frame_provider=fresh_prov,
    )
    rt_holder["rt"] = rt
    rt.update_frame(init_jpg, 320, 180)

    res = asyncio.run(rt.submit_text("点击开始", wait=True))
    assert res["status"] == "completed"
    assert len(llm.fast_messages) == 2
    img_parts = [p for p in llm.fast_messages[1][-1]["content"] if isinstance(p, dict) and p.get("type") == "image_url"]
    assert len(img_parts) == 2, f"Expected both post-click frame and newer motion frame, got {len(img_parts)}"
    assert "Motion sequence attached (2 chronological frames" in _prompt_text(llm.fast_messages[1])
