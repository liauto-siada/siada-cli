"""Tests for cross-restart persistent desktop Computer Memory & legacy session recall."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator

from PIL import Image

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.history_store import HistoryStore, parse_recall_directive
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _jpeg(color: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 200), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_desktop_memory_persists_and_hydrates_across_restarts(tmp_path: Path):
    runs_dir = tmp_path / "runs"

    # Launch #1: record frames, user inputs, and assistant replies in unified `desktop` store
    store1 = HistoryStore(runs_dir, session_id="desktop", include_legacy_sessions=True)
    assert store1.last_frame_seq == 0
    store1.log_user_input("请帮我记下网关端口是 9443", source="voice")
    store1.save_frame(ScreenFrame(jpeg_bytes=_jpeg((20, 60, 120)), width=320, height=200, seq=1), label="initial")
    store1.log_actions(
        1,
        'say "好的，已记住网关端口 9443"\ndone "noted"',
        [
            ActionResult(command=ActionCommand(verb="say", args={"text": "好的，已记住网关端口 9443"}, raw='say "好的，已记住网关端口 9443"'), ok=True),
            ActionResult(command=ActionCommand(verb="done", args={"text": "noted"}, raw='done "noted"'), ok=True),
        ],
    )
    store1.save_frame(ScreenFrame(jpeg_bytes=_jpeg((40, 120, 60)), width=320, height=200, seq=2), label="background_observe")

    # Launch #2 (simulated app restart): new SkyDiveRuntime pointing at same runs_dir
    cfg = AppConfig()
    cfg.context.runs_dir = str(runs_dir)
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    seen_messages: list[list[dict[str, Any]]] = []

    class CaptureLLM:
        last_usage: dict[str, Any] = {}
        last_ttft_ms: float | None = 5.0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            seen_messages.append(messages)
            yield 'say "你上次记下的网关端口是 9443"\ndone "answered"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

        async def aclose(self) -> None:
            return None

    rt2 = SkyDiveRuntime(cfg, llm=CaptureLLM(), asr=MockASR())
    assert rt2.history.session_id == "desktop"
    assert rt2._frame_seq == 2  # continues monotonically instead of overwriting seq_0001
    # Startup digest must already be hydrated into memory before first user query
    init_msgs = rt2.memory.messages()
    assert len(init_msgs) == 3  # system + prior_memory_digest(user) + prior_memory_ack(assistant)
    assert "PERSISTENT COMPUTER MEMORY" in init_msgs[1]["content"]
    assert "9443" in init_msgs[1]["content"]

    # Recall across restart must return both previous text AND original screenshot frames
    recalled = rt2.history.recall_window(keyword="9443")
    assert recalled.total_matched_lines >= 1
    assert len(recalled.frames) >= 1

    # Running a turn in Launch #2 sees the hydrated prior memory in prompt messages
    res = asyncio.run(rt2.submit_text("我上次让你记的端口是多少？"))
    assert res["status"] == "completed"
    assert seen_messages and "9443" in str(seen_messages[0])


def test_unified_desktop_memory_recalls_legacy_sessions_and_dates(tmp_path: Path):
    runs_dir = tmp_path / "runs"

    # Legacy session folder from yesterday
    yesterday = datetime.now() - timedelta(days=1)
    y_ts = yesterday.timestamp()
    legacy = HistoryStore(runs_dir, session_id="s_legacy_prev")
    legacy.log_user_input("帮我在桌面画一个喜羊羊", source="voice", ts=y_ts)
    legacy.save_frame(
        ScreenFrame(jpeg_bytes=_jpeg((200, 80, 80)), width=320, height=200, seq=7, ts=y_ts + 1.0),
        label="initial",
    )
    legacy.log_actions(
        1,
        'say "画好啦，这是喜羊羊～"',
        [ActionResult(command=ActionCommand(verb="say", args={"text": "画好啦，这是喜羊羊～"}, raw='say "画好啦，这是喜羊羊～"'), ok=True)],
    )

    # New unified desktop store must discover & recall legacy session logs + screenshots
    desktop = HistoryStore(runs_dir, session_id="desktop", include_legacy_sessions=True)
    digest = desktop.build_startup_digest()
    assert "喜羊羊" in digest

    # Keyword recall across legacy folders
    rec_kw = desktop.recall_window(keyword="喜羊羊")
    assert rec_kw.total_matched_lines >= 1
    assert len(rec_kw.frames) == 1
    assert rec_kw.frames[0].seq == 7

    # Date / "昨天" directive parsing & recall
    d_req = parse_recall_directive("recall_history 昨天 喜羊羊")
    assert d_req is not None and d_req["keyword"] == "喜羊羊" and d_req["start"] is not None
    rec_yest = desktop.recall_window(d_req["start"], d_req["end"], keyword=d_req["keyword"])
    assert rec_yest.total_matched_lines >= 1 and len(rec_yest.frames) == 1

    # Isolated API session must NOT see legacy or desktop sessions
    isolated = HistoryStore(runs_dir, session_id="alice_isolated", include_legacy_sessions=False)
    assert isolated.recall_window(keyword="喜羊羊").total_matched_lines == 0
