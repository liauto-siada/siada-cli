import asyncio
import io
import json
import math
import struct
from threading import Event
from unittest.mock import AsyncMock, Mock

import httpx
import numpy as np
import pytest
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.executor import normalized_to_logical, resolve_app_name
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession, resample_pcm16, translate_command_to_skydive
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM
from skydive_agent.types import ActionCommand, ScreenFrame


def _make_jpeg(w: int = 800, h: int = 500) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 40, 50)).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def _speech_pcm24k(seconds: float = 0.25, freq: float = 440.0, amp: int = 12000) -> bytes:
    n = int(24000 * seconds)
    t = np.arange(n, dtype=np.float32) / 24000.0
    sig = (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.int16)
    return sig.tobytes()


def _silence_pcm24k(seconds: float = 0.6) -> bytes:
    return np.zeros(int(24000 * seconds), dtype=np.int16).tobytes()


class StubDualModeLLM:
    def __init__(self):
        self.last_usage = {}
        self.last_ttft_ms = 5.0
        self.calls = []

    async def stream_fast_action(self, messages):
        self.calls.append(("fast", messages))
        self.last_usage = {"prompt_tokens": 420}
        yield "click 400 250 left\n"
        yield 'type "hi"\n'
        yield 'done "typed"\n'

    async def reflect_low_thinking(self, messages) -> LLMCallResult:
        self.calls.append(("reflect", messages))
        return LLMCallResult(
            content=json.dumps({
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "Clicked center and typed hi",
                "confidence": 0.95,
            }),
            reasoning_content="looks good",
            elapsed_ms=8.0,
            usage={"prompt_tokens": 550},
        )

    async def aclose(self):
        return None


def test_macos_helpers_and_skydive_command_translation():
    # Retina-safe logical point mapping
    lx, ly = normalized_to_logical(500, 250, bounds=(0.0, 0.0, 1470.0, 956.0))
    assert lx == 735.0 and ly == 239.0
    assert resolve_app_name("微信") == "WeChat"
    assert resolve_app_name("浏览器") == "Google Chrome"

    # Pixel coordinate mapping (exact 1:1 native resolution)
    from skydive_agent.actions.executor import coords_to_logical
    f1470 = ScreenFrame(jpeg_bytes=b"x", width=1470, height=956, seq=1)
    px, py = coords_to_logical(1310, 292, frame=f1470, bounds=(0.0, 0.0, 1470.0, 956.0), coord_space="pixel")
    assert px == 1310.0 and py == 292.0

    frame = ScreenFrame(jpeg_bytes=b"x", width=800, height=500, seq=3)
    line, tgt = translate_command_to_skydive(ActionCommand("click", {"x": 500, "y": 500, "button": "left"}, "click 500 500"), frame, display_id=1)
    assert line == "click 400 250"
    assert tgt == {"x": 400, "y": 250, "display": 1}

    line2, _ = translate_command_to_skydive(ActionCommand("double_click", {"x": 1000, "y": 0}, "double_click 1000 0"), frame)
    assert line2 == "double 799 0"

    line3, _ = translate_command_to_skydive(ActionCommand("right_click", {"x": 250, "y": 500}, "right_click 250 500"), frame)
    assert line3 == "click 200 250 right"

    line4, _ = translate_command_to_skydive(ActionCommand("hotkey", {"keys": ["cmd", "l"]}, "hotkey cmd+l"), frame)
    assert line4 == "press cmd+l"

    # 24kHz -> 16kHz downsampling length check
    pcm24 = _speech_pcm24k(0.1)
    pcm16 = resample_pcm16(pcm24, 24000, 16000)
    assert abs(len(pcm16) - 1600 * 2) <= 4


@pytest.mark.parametrize("state", ["running", "watching"])
def test_background_speech_does_not_pause_actions_or_start_asr(tmp_path, state):
    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy", speech_dbfs=-50))
        cfg.context.runs_dir = str(tmp_path)
        asr = MockASR("")
        base = SkyDiveRuntime(cfg, llm=StubDualModeLLM(), asr=asr)
        ws = AsyncMock()
        session = SkydiveAppSession(ws, base)
        session.runtime._state = state
        header = MEDIA_HEADER.pack(2, 0.1, 1)
        try:
            for _ in range(20):
                await session.handle_binary(header + _speech_pcm24k(0.04, amp=400))
            await session.handle_binary(header + _silence_pcm24k())
            assert session.runtime._resume_event.is_set()
            ws.send_text.assert_not_called()
            assert session._asr_in_flight == asr.calls == 0

            for _ in range(3):
                await session.handle_binary(header + _speech_pcm24k(0.04))
            assert not session.runtime._resume_event.is_set()
            assert json.loads(ws.send_text.call_args.args[0])["type"] == "live.activity"
            await session.handle_binary(header + _silence_pcm24k())
            await asyncio.gather(*session._asr_tasks)
            assert asr.calls == 1
            assert session.runtime._resume_event.is_set()
        finally:
            await session.runtime.aclose()
            await base.aclose()

    asyncio.run(run())


def test_background_speech_does_not_replace_pending_stream(tmp_path):
    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy", speech_dbfs=-50))
        cfg.context.runs_dir = str(tmp_path)
        finished = asyncio.Event()
        release = asyncio.Event()

        async def events():
            await release.wait()
            yield "", True, 1.0

        stream = AsyncMock()
        stream.events = Mock(side_effect=events)
        stream.finish.side_effect = finished.set
        asr = AsyncMock(supports_streaming=True, name="test_asr")
        asr.name = "mock"
        asr.open_stream.return_value = stream
        base = SkyDiveRuntime(cfg, llm=StubDualModeLLM(), asr=asr)
        session = SkydiveAppSession(AsyncMock(), base)
        header = MEDIA_HEADER.pack(2, 0.1, 1)
        try:
            await session.handle_binary(header + _speech_pcm24k())
            await session.handle_binary(header + _silence_pcm24k())
            await asyncio.wait_for(finished.wait(), timeout=1)
            assert session.runtime.is_idle and session._asr_in_flight == 1
            await session.handle_binary(header + _speech_pcm24k(amp=400))
            await session.handle_binary(header + _silence_pcm24k())
            release.set()
            await asyncio.gather(*session._asr_tasks)
            asr.open_stream.assert_awaited_once_with(16000)
            stream.cancel.assert_not_called()
        finally:
            release.set()
            await session.runtime.aclose()
            await base.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("intent_enabled", [False, True])
def test_stop_rebuilds_next_model_request_on_same_websocket(tmp_path, intent_enabled):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.intent_enabled = intent_enabled
    cfg.llm.base_url = "http://127.0.0.1:8000/v1"
    history = HistoryStore(tmp_path, session_id=cfg.context.desktop_memory_id)
    history.log_user_input("Remember the blue search button", source="voice")
    old_frame = ScreenFrame(_make_jpeg(320, 200), 320, 200, seq=1)
    archived = history.save_frame(old_frame, label="initial")
    new_frame = ScreenFrame(_make_jpeg(480, 300), 480, 300, seq=2)
    requests = []
    request_started = Event()
    request_cancelled = Event()

    async def model(request):
        if request.url.path == "/_dedup_health":
            return httpx.Response(404)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        assert request.url.path == "/v1/chat/completions"
        requests.append((request.headers["X-SkyDive-Session-Id"], json.loads(request.content)["messages"]))
        if len(requests) == 1:
            request_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                request_cancelled.set()
        delta = {"choices": [{"delta": {"content": 'say "New answer"\ndone "answered"\n'}}]}
        return httpx.Response(200, text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n\n")

    http = httpx.AsyncClient(transport=httpx.MockTransport(model))
    llm = UnifiedDualModeLLM(cfg.llm, http_client=http)
    runtime = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(""))
    app = create_app(runtime=runtime)

    def wait_for_state(ws, state):
        for _ in range(25):
            event = ws.receive_json()
            if event["type"] == "computer.commands":
                assert state == "done"
                command, = event["data"]["cmds"]
                assert command["line"] == 'done "answered"'
                ws.send_json({
                    "type": "computer.command.results",
                    "data": {"results": [{"cmd_id": command["cmd_id"], "ok": True}]},
                })
            if event["type"] == "task.updated" and event["data"]["state"] == state:
                return event["data"]
        pytest.fail(f"No task reached {state}")

    try:
        with TestClient(app) as client, client.websocket_connect("/v1/session") as ws:
            ws.send_json({"type": "session.create", "data": {"mode": "dry-run"}})
            assert ws.receive_json()["type"] == "session.created"
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + old_frame.jpeg_bytes)
            ws.send_json({"type": "input.text.append", "data": {"text": "Start the old task"}})
            old_task = wait_for_state(ws, "active")
            assert request_started.wait(timeout=2)

            ws.send_json({"type": "computer.input.nack", "data": {"scope": "user"}})
            stopped = wait_for_state(ws, "stopped")
            assert stopped["task_id"] == old_task["task_id"]
            assert request_cancelled.is_set()

            ws.send_bytes(MEDIA_HEADER.pack(1, 0.2, 2) + new_frame.jpeg_bytes)
            ws.send_json({"type": "input.text.append", "data": {"text": "Describe the current screen"}})
            done = wait_for_state(ws, "done")
            assert done["task_id"] != old_task["task_id"]
    finally:
        asyncio.run(http.aclose())

    assert len(requests) == 2
    (old_session, old_messages), (new_session, messages) = requests
    assert old_session == new_session
    assert any(
        part.get("image_url", {}).get("url") == old_frame.data_url()
        for message in old_messages if isinstance(message["content"], list)
        for part in message["content"]
    )
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert "PERSISTENT COMPUTER MEMORY" in messages[1]["content"]
    assert "Remember the blue search button" in messages[1]["content"]
    assert "[USER STOPPED TASK (nack:user)]" in messages[1]["content"]
    assert "Describe the current screen" in messages[-1]["content"][0]["text"]
    assert [part["image_url"]["url"] for part in messages[-1]["content"] if part["type"] == "image_url"] == [
        new_frame.data_url()
    ]
    recalled = history.recall_window(keyword="Remember the blue search button")
    assert recalled.total_matched_lines > 0
    assert any(frame.saved_path == archived.saved_path for frame in recalled.frames)


def test_skydive_session_text_and_live_vad_asr_roundtrip(tmp_path, capsys):
    llm = StubDualModeLLM()
    asr = MockASR("Click center and type test")
    cfg = AppConfig(vad=VADConfig(backend="energy", start_ms=60, hangover_ms=150, speech_dbfs=-30.0))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=llm, asr=asr, history=HistoryStore(tmp_path, session_id="ff-base"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            # 1. Handshake
            ws.send_json({
                "type": "session.create",
                "id": "e1",
                "ts": 0.0,
                "data": {
                    "client": "Skydive-Agent.app/0.2",
                    "displays": [{"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0, "origin": [0, 0]}],
                    "modes": ["dry-run", "background", "drive"],
                    "mode": "drive",
                    "drive_consent": True,
                    "input_backend": "quartz",
                },
            })
            created = ws.receive_json()
            assert created["type"] == "session.created"
            assert created["data"]["brain"] == "skydive-agent/0.1"
            label = ws.receive_json()
            assert label["type"] == "computer.label.updated"

            # 2. Push binary ScreenCaptureKit JPEG frame (800x500)
            jpg = _make_jpeg(800, 500)
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 7) + jpg)

            # 3. Send text task and acknowledge streamed computer.commands
            ws.send_json({"type": "input.text.append", "id": "e2", "ts": 0.2, "data": {"text": "Click center and type hi"}})

            seen_cmds = []
            seen_types = []
            for _ in range(30):
                ev = ws.receive_json()
                seen_types.append(ev["type"])
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        seen_cmds.append(c["line"])
                        assert c["mode"] == "drive"
                        assert c["frame_seq"] == 7
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.3,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert seen_cmds == ["click 400 250", 'type "hi"', 'done "typed"']
            assert "clock.report" in seen_types
            assert "[VOICE_TIMING]" not in capsys.readouterr().out

            # Verify 100% KV-cache prefix equality between fast call and reflect call!
            assert len(llm.calls) == 2
            fast_msgs = llm.calls[0][1]
            reflect_msgs = llm.calls[1][1]
            assert reflect_msgs[: len(fast_msgs)] == fast_msgs

            # 4. Live mode: 24kHz PCM16 -> local VAD -> remote ASR -> live.transcript + auto task
            ws.send_json({"type": "live.start", "id": "e3", "ts": 1.0, "data": {"provider": "skydive:silero-vad+qwen3-asr"}})
            live_on = None
            for _ in range(5):
                ev = ws.receive_json()
                if ev["type"] == "live.state":
                    live_on = ev
                    break
            assert live_on is not None and live_on["data"]["on"] is True
            # Drain label update if emitted
            ws.send_bytes(MEDIA_HEADER.pack(2, 1.1, 1) + _speech_pcm24k(0.25))
            ws.send_bytes(MEDIA_HEADER.pack(2, 1.4, 2) + _silence_pcm24k(0.35))

            got_transcript = False
            trace_id = None
            for _ in range(30):
                ev = ws.receive_json()
                if ev["type"] == "live.transcript" and ev["data"]["text"] == "Click center and type test":
                    got_transcript = True
                    trace_id = ev["trace_id"]
                    assert len(trace_id) == 32 and ev["sent_mono_ns"] > 0
                if ev["type"] == "computer.commands":
                    assert ev["trace_id"] == trace_id
                    for c in ev["data"]["cmds"]:
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack2_" + c["cmd_id"],
                            "ts": 1.6,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 1.6, "exec_ms": 0.1}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done" and ev["data"]["task_id"] == "2":
                    break

            assert got_transcript is True
            assert asr.calls == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[VOICE_TIMING] ")]
    assert not any("Click center" in line or "typed" in line for line in lines)
    events = [json.loads(line.split(" ", 1)[1]) for line in lines]
    assert {event["trace_id"] for event in events} == {trace_id}
    by_stage = {event["stage"]: event for event in events}
    assert by_stage["vad_end"]["silence_ms"] == 350
    assert by_stage["command_result"]["client_exec_ms"] == 0.1
    assert by_stage["fast_first_text"]["ttft_ms"] >= 0
    offsets = [by_stage[key]["after_end_ms"] for key in ("asr_result", "task_submit", "action_start", "task_end")]
    assert offsets == sorted(offsets)


def test_assistant_popup_say_reply_without_gui_clicks(tmp_path):
    class SayOnlyLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 3.0

        async def stream_fast_action(self, messages):
            self.last_usage = {"prompt_tokens": 300}
            yield 'say "The screen shows a blue Search Box and Search Button."\n'
            yield 'done "answered"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "Answered user question directly.",
                    "reply": "",
                    "confidence": 0.99,
                }),
                elapsed_ms=5.0,
                usage={"prompt_tokens": 410},
            )

        async def aclose(self):
            return None

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=SayOnlyLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="say-test"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "s1",
                "ts": 0.0,
                "data": {"client": "Skydive-Agent.app/0.2", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True},
            })
            ws.receive_json()
            ws.receive_json()
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _make_jpeg(800, 500))
            ws.send_json({"type": "input.text.append", "id": "s2", "ts": 0.2, "data": {"text": "What is on my screen?"}})

            said_texts = []
            gui_cmds = []
            for _ in range(25):
                ev = ws.receive_json()
                if ev["type"] == "say":
                    said_texts.append(ev["data"]["text"])
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        gui_cmds.append(c["line"])
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.3,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert said_texts == ["The screen shows a blue Search Box and Search Button."]
            assert gui_cmds == ['done "answered"']


def test_parser_robustness_and_fresh_frame_per_task(tmp_path):
    from skydive_agent.actions.parser import parse_action_line

    # Bug regression: contractions, smart quotes, and backticks must NEVER be dropped
    c1 = parse_action_line("say It's all done!")
    assert c1 is not None and c1.verb == "say" and c1.args["text"] == "It's all done!"
    c2 = parse_action_line("say “浏览器已经打开了”")
    assert c2 is not None and c2.verb == "say" and c2.args["text"] == "浏览器已经打开了"
    c3 = parse_action_line('`open_url "https://github.com"`')
    assert c3 is not None and c3.verb == "open_url" and c3.args["text"] == "https://github.com"
    c4 = parse_action_line("click (166, 547)")
    assert c4 is not None and c4.verb == "click" and c4.args == {"x": 166, "y": 547}
    c5 = parse_action_line("click 0.52 0.38")
    assert c5 is not None and c5.verb == "click" and c5.args == {"x": 520, "y": 380}

    # Bug regression: Task #2 must fetch a FRESH screenshot from frame_provider (never stale Task #1 frame)
    seen_seqs = []

    def provider(seq: int) -> ScreenFrame:
        seen_seqs.append(seq)
        return ScreenFrame(jpeg_bytes=_make_jpeg(), width=800, height=500, seq=seq)

    class TwoTaskLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            yield 'say "ok"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=2.0,
            )

        async def aclose(self):
            return None

    async def _run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.agent.auto_capture_screen = False
        rt = SkyDiveRuntime(
            cfg,
            llm=TwoTaskLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="fresh-frame"),
            frame_provider=provider,
        )
        await rt.submit_text("task 1", wait=True)
        count_after_1 = len(seen_seqs)
        assert count_after_1 == 1  # say-only skips redundant duplicate post-action screenshot
        await rt.submit_text("task 2", wait=True)
        assert len(seen_seqs) == count_after_1 + 1  # Task 2 still fetched its own fresh initial frame!
        await rt.aclose()

    asyncio.run(_run())


def test_translate_command_to_skydive_scales_downscaled_pixel_frame() -> None:
    """Pixel coordinates emitted on a downscaled model frame must scale cleanly to the App's capture frame."""
    from skydive_agent.actions.parser import parse_action_line

    app_frame = ScreenFrame(jpeg_bytes=b"x", width=1280, height=800, seq=10)
    model_frame = ScreenFrame(jpeg_bytes=b"y", width=640, height=400, seq=10)
    cmd = parse_action_line("click 320 200")
    assert cmd is not None
    wire, target = translate_command_to_skydive(
        cmd,
        app_frame,
        display_id=1,
        coord_space="pixel",
        model_frame=model_frame,
    )
    assert wire == "click 640 400"
    assert target == {"x": 640, "y": 400, "display": 1}


def test_build_ink_stroke_generates_smooth_overlay_paths() -> None:
    """Drawing primitives must produce smooth desktop overlay ink polylines for live 60 FPS stroke rendering."""
    from skydive_agent.actions.parser import parse_action_line
    from skydive_agent.api.skydive_session import _build_ink_stroke

    frame = ScreenFrame(jpeg_bytes=b"x", width=1470, height=956, seq=1)
    c_cmd = parse_action_line("circle 735 400 45")
    e_cmd = parse_action_line("ellipse 735 280 35 75 30")
    s_cmd = parse_action_line("stroke 735 450 730 620 720 780")
    assert c_cmd and e_cmd and s_cmd

    c_pts, c_col, fw, fh = _build_ink_stroke(c_cmd, frame, "pixel")
    e_pts, e_col, _, _ = _build_ink_stroke(e_cmd, frame, "pixel")
    s_pts, s_col, _, _ = _build_ink_stroke(s_cmd, frame, "pixel")

    assert (fw, fh) == (1470, 956)
    assert len(c_pts) >= 30 and c_col == "gold"
    assert len(e_pts) >= 30 and e_col == "rose"
    assert len(s_pts) >= 10 and s_col == "emerald"
