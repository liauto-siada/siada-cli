"""Regression tests for GitHub Issues #6, #7, #15, #16, and #17."""
from __future__ import annotations

import asyncio
import io
import json
import math
import sys
import time
import types
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.audio.asr import MockASR, resolve_sensevoice_dir
from skydive_agent.audio.vad import _locate_silero_onnx
from skydive_agent.config import AppConfig, VADConfig, load_config
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from windows.miniskydive_win import MiniSkydiveWindowsClient, _HeadlessTkStub


def _make_jpeg(w: int = 800, h: int = 500, color: tuple[int, int, int] = (30, 40, 50)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def _speech_pcm24k(seconds: float = 0.28, freq: float = 440.0, amp: int = 13000) -> bytes:
    n = int(24000 * seconds)
    t = np.arange(n, dtype=np.float32) / 24000.0
    return (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.int16).tobytes()


def _silence_pcm24k(seconds: float = 0.55) -> bytes:
    return np.zeros(int(24000 * seconds), dtype=np.int16).tobytes()


# ---------------------------------------------------------------------------
# Issue #7: Deleted / inaccessible CWD must never crash config, VAD, or ASR
# ---------------------------------------------------------------------------
def test_issue7_deleted_cwd_does_not_crash_config_vad_or_asr(monkeypatch, tmp_path):
    def _broken_cwd() -> Path:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(Path, "cwd", staticmethod(_broken_cwd))
    monkeypatch.setenv("HOME", str(tmp_path))

    cfg = load_config(None)
    assert Path(cfg.context.runs_dir).is_absolute()

    # Must not raise FileNotFoundError even when CWD is gone
    _ = _locate_silero_onnx()
    _ = resolve_sensevoice_dir("")


# ---------------------------------------------------------------------------
# Issue #15: Backend shutdown ownership & offline settings save error surface
# ---------------------------------------------------------------------------
class _SimpleFastDoneLLM:
    def __init__(self, ttft_ms: float = 42.5) -> None:
        self.last_usage: dict[str, int] = {}
        self.last_ttft_ms = ttft_ms
        self.calls: list[str] = []

    async def stream_fast_action(self, _messages):
        self.calls.append("fast")
        yield "click 500 500 left\n"
        yield 'done "ok"\n'

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        self.calls.append("reflect")
        return LLMCallResult(
            content=json.dumps(
                {
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "done",
                    "confidence": 0.99,
                }
            ),
            reasoning_content="ok",
            elapsed_ms=12.0,
            usage={"prompt_tokens": 120},
        )

    async def aclose(self) -> None:
        return None


def test_issue15_shutdown_respects_other_sessions_and_windows_ownership(tmp_path, monkeypatch):
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=_SimpleFastDoneLLM(), asr=MockASR("hi"), history=HistoryStore(tmp_path, session_id="s15"))
    app = create_app(runtime=rt)
    shutdown_calls: list[bool] = []
    app.state.shutdown_hook = lambda: shutdown_calls.append(True)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws1:
            ws1.send_json({"type": "session.create", "data": {"mode": "drive"}})
            sid1 = ws1.receive_json()["data"]["session"]
            _ = ws1.receive_json()  # label

            with client.websocket_connect("/v1/session") as ws2:
                ws2.send_json({"type": "session.create", "data": {"mode": "drive"}})
                _ = ws2.receive_json()
                _ = ws2.receive_json()

                # While ws2 is still active, ws1 closing must NOT kill the shared backend
                r_conflict = client.post("/v1/shutdown", json={"exclude_session": sid1})
                assert r_conflict.status_code == 409
                assert r_conflict.json()["reason"] == "other_active_sessions"
                assert shutdown_calls == []

            # Once ws2 disconnects, ws1 is the sole owner -> shutdown succeeds cleanly
            r_ok = client.post("/v1/shutdown", json={"exclude_session": sid1})
            assert r_ok.status_code == 200
            assert r_ok.json()["shutting_down"] is True
            assert shutdown_calls == [True]

    # Verify MiniSkydiveWindowsClient Quit ownership + offline Settings feedback
    called_urls: list[str] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self) -> bytes:
            return b'{"ok":true}'

    def _fake_open(req, timeout=1.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        called_urls.append(url)
        if ":1/" in url:
            raise ConnectionRefusedError("WinError 10061: No connection could be made")
        return _FakeResp()

    import windows.miniskydive_win as win_mod

    monkeypatch.setattr(win_mod._NO_PROXY_OPENER, "open", _fake_open)

    shared_client = MiniSkydiveWindowsClient(
        "ws://127.0.0.1:8790/v1/session",
        tk_module=_HeadlessTkStub,
        owns_backend=False,
    )
    shared_client.session_id = "s_shared"
    shared_client._quit_app()
    assert called_urls == []

    owned_client = MiniSkydiveWindowsClient(
        "ws://127.0.0.1:8790/v1/session",
        tk_module=_HeadlessTkStub,
        owns_backend=True,
    )
    owned_client.session_id = "s_owned"
    assert owned_client.clear_btn.get() == "✕"
    owned_client._quit_app()
    assert called_urls == ["http://127.0.0.1:8790/v1/shutdown"]

    offline_client = MiniSkydiveWindowsClient(
        "ws://127.0.0.1:1/v1/session",
        tk_module=_HeadlessTkStub,
        owns_backend=False,
    )
    ok, err_msg = offline_client._push_settings_to_backend({"url": "http://127.0.0.1:8000/v1", "model": "vlm"}, "windows")
    assert ok is False
    assert "offline" in err_msg.lower()
    offline_client._ui_tick()
    assert offline_client.state_lbl.get() == "OFFLINE"
    offline_client._quit_app()


# ---------------------------------------------------------------------------
# Issue #16: Live state sync, physical mic release, and muted reconnect safety
# ---------------------------------------------------------------------------
def test_issue16_windows_live_state_sync_mic_close_and_muted_reconnect(tmp_path, monkeypatch):
    win_client = MiniSkydiveWindowsClient(
        "ws://127.0.0.1:8790/v1/session",
        tk_module=_HeadlessTkStub,
        owns_backend=False,
    )
    assert win_client.live_on is True
    assert win_client.mic_btn.get() == "🎙 Mic ON"

    # Server double-Esc emits `live.state(on=False)` -> Windows UI & state sync immediately
    win_client.ui_queue.put(("live_state", {"on": False, "status_hint": "Paused"}))
    win_client._ui_tick()
    assert win_client.live_on is False
    assert win_client.mic_btn.get() == "🔇 Mic OFF"
    assert win_client.state_lbl.get() == "PAUSED"

    # Verify OS RawInputStream closes immediately when `live_on` turns False and reopens when True
    stream_events: list[str] = []

    class _FakeRawInputStream:
        def __init__(self, **kwargs: Any) -> None:
            self.cb = kwargs.get("callback")

        def __enter__(self):
            stream_events.append("open")
            if callable(self.cb):
                self.cb(b"\x00\x00" * 480, 480, None, None)
            return self

        def __exit__(self, *_a):
            stream_events.append("close")
            return False

    fake_sd = types.SimpleNamespace(
        query_devices=lambda kind="input": {"default_samplerate": 24000},
        RawInputStream=_FakeRawInputStream,
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    async def _exercise_mic_lifecycle() -> None:
        win_client._live_state_event = asyncio.Event()
        win_client.net_loop = asyncio.get_running_loop()
        win_client.live_on = True
        sent_packets: list[bytes] = []

        async def _mini_mic_runner() -> None:
            import sounddevice as sd

            while not win_client.stop_flag.is_set():
                if not win_client.live_on:
                    assert win_client._live_state_event is not None
                    win_client._live_state_event.clear()
                    if not win_client.live_on and not win_client.stop_flag.is_set():
                        try:
                            await asyncio.wait_for(win_client._live_state_event.wait(), timeout=0.2)
                        except TimeoutError:
                            pass
                    continue
                q: asyncio.Queue[bytes] = asyncio.Queue()
                loop = asyncio.get_running_loop()

                def cb(indata, *_a):
                    if win_client.live_on:
                        loop.call_soon_threadsafe(q.put_nowait, bytes(indata))

                with sd.RawInputStream(samplerate=24000, blocksize=960, channels=1, dtype="int16", callback=cb):
                    while win_client.live_on and not win_client.stop_flag.is_set():
                        try:
                            pkt = await asyncio.wait_for(q.get(), timeout=0.05)
                            sent_packets.append(pkt)
                        except TimeoutError:
                            continue

        t = asyncio.create_task(_mini_mic_runner())
        await asyncio.sleep(0.08)
        assert stream_events == ["open"]
        # Mute / double-Esc pause -> stream must exit `with` block and close!
        win_client._apply_live_state(False, status_hint="Paused")
        await asyncio.sleep(0.12)
        assert stream_events == ["open", "close"]
        # Resume Live -> stream reopens cleanly
        win_client._apply_live_state(True, status_hint="Listening")
        await asyncio.sleep(0.08)
        assert stream_events == ["open", "close", "open"]
        win_client.stop_flag.set()
        win_client._wake_live_event()
        await asyncio.wait_for(t, timeout=1.0)
        assert stream_events == ["open", "close", "open", "close"]

    asyncio.run(_exercise_mic_lifecycle())

    # Server-side reconnect while muted (`live=False` + `live.stop`):
    # passive screen watch stays silent, while manual text task + on-demand fresh_frame works!
    llm = _SimpleFastDoneLLM()
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs16")
    cfg.agent.proactive_screen_watch = True
    cfg.agent.watch_min_change_ratio = 0.02
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR("ignored"), history=HistoryStore(tmp_path / "runs16", session_id="s16"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json(
                {
                    "type": "session.create",
                    "data": {
                        "mode": "drive",
                        "live": False,
                        "capabilities": ["fresh_frame"],
                        "displays": [{"id": 1, "width_pt": 800, "height_pt": 500, "scale": 1.0, "origin": [0, 0]}],
                    },
                }
            )
            _ = ws.receive_json()  # session.created
            lbl_ev = ws.receive_json()
            assert lbl_ev["data"]["label"] == "Paused"
            ws.send_json({"type": "live.stop", "data": {}})
            st_ev = ws.receive_json()
            assert st_ev["type"] == "live.state" and st_ev["data"]["on"] is False

            # Upload baseline frame + big change_ratio while paused -> MUST NOT trigger proactive watch LLM call
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _make_jpeg(800, 500, (20, 30, 40)))
            ws.send_json({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "width": 800, "height": 500, "change_ratio": 0.65}})
            time.sleep(0.12)
            assert llm.calls == []

            # Manual text prompt while paused STILL runs with full visual capability + fresh_frame
            ws.send_json({"type": "input.text.append", "data": {"text": "Click center"}})
            saw_fresh_req = False
            completed = False
            for _ in range(40):
                ev = ws.receive_json()
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json(
                            {
                                "type": "computer.command.results",
                                "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "exec_ms": 11.2, "at": time.time()}]},
                            }
                        )
                elif ev["type"] == "media.frame.request":
                    saw_fresh_req = True
                    ws.send_bytes(MEDIA_HEADER.pack(1, 0.3, 2) + _make_jpeg(800, 500, (60, 80, 100)))
                    ws.send_json({"type": "media.frame.result", "data": {"request_id": ev["data"]["request_id"], "ok": True, "seq": 2}})
                elif ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    completed = True
                    break
            assert saw_fresh_req is True
            assert completed is True


# ---------------------------------------------------------------------------
# Issue #17: Honest clock.report measured stages, frame.confirmed, & outcomes
# ---------------------------------------------------------------------------
class _TimedASR:
    name = "timed-mock-asr"

    def __init__(self, text: str, reported_ms: float = 84.6) -> None:
        self.text = text
        self.reported_ms = reported_ms

    async def transcribe(self, _pcm16: bytes, _sample_rate: int = 16000) -> Any:
        await asyncio.sleep(0.01)
        return types.SimpleNamespace(text=self.text, elapsed_ms=self.reported_ms)


class _MultiOutcomeLLM:
    def __init__(self) -> None:
        self.last_usage: dict[str, int] = {}
        self.last_ttft_ms: float = 128.4
        self.mode: str = "normal"

    async def stream_fast_action(self, _messages):
        if self.mode == "error":
            raise RuntimeError("synthetic LLM upstream failure")
        if self.mode == "slow_cancel":
            yield "click 250 250 left\n"
            await asyncio.sleep(0.35)
            yield "wait 500\n"
            return
        if self.mode == "budget":
            yield "click 300 300 left\n"
            return
        yield "click 400 250 left\n"
        yield 'type "ok"\n'
        yield 'done "finished"\n'

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        if self.mode == "budget":
            return LLMCallResult(
                content=json.dumps(
                    {
                        "task_completed": False,
                        "should_continue": True,
                        "next_action_plan": "click 350 350 left",
                        "reason": "still working",
                        "confidence": 0.7,
                    }
                ),
                reasoning_content="need another step",
                elapsed_ms=15.0,
                usage={"prompt_tokens": 140},
            )
        return LLMCallResult(
            content=json.dumps(
                {
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "all done",
                    "confidence": 0.98,
                }
            ),
            reasoning_content="verified",
            elapsed_ms=14.0,
            usage={"prompt_tokens": 150},
        )

    async def aclose(self) -> None:
        return None


def test_issue17_clock_report_measured_stages_frame_confirmed_and_outcomes(tmp_path):
    llm = _MultiOutcomeLLM()
    asr = _TimedASR("Click and type ok", reported_ms=84.6)
    cfg = AppConfig(vad=VADConfig(backend="energy", start_ms=60, hangover_ms=140, speech_dbfs=-32.0))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.early_action_on_partial = False
    rt = SkyDiveRuntime(cfg, llm=llm, asr=asr, history=HistoryStore(tmp_path, session_id="s17"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json(
                {
                    "type": "session.create",
                    "data": {
                        "mode": "drive",
                        "capabilities": ["fresh_frame"],
                        "displays": [{"id": 1, "width_pt": 800, "height_pt": 500, "scale": 1.0, "origin": [0, 0]}],
                    },
                }
            )
            _ = ws.receive_json()  # session.created
            _ = ws.receive_json()  # label
            ws.send_json({"type": "live.start", "data": {}})
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.05, 1) + _make_jpeg(800, 500))

            # 1) Voice-triggered normal completion with distinct measured stage timings
            ws.send_bytes(MEDIA_HEADER.pack(2, 0.10, 1) + _speech_pcm24k(0.28))
            ws.send_bytes(MEDIA_HEADER.pack(2, 0.40, 2) + _silence_pcm24k(0.55))

            clocks: list[dict[str, Any]] = []
            frame_confirms: list[dict[str, Any]] = []
            outcomes: list[dict[str, Any]] = []
            cmd_index = 0
            for _ in range(60):
                ev = ws.receive_json()
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        cmd_index += 1
                        time.sleep(0.055 if cmd_index == 1 else 0.025)
                        ack_item: dict[str, Any] = {"cmd_id": c["cmd_id"], "ok": True, "at": time.time()}
                        if cmd_index == 1:
                            ack_item["exec_ms"] = 18.5
                        ws.send_json({"type": "computer.command.results", "data": {"results": [ack_item]}})
                elif ev["type"] == "media.frame.request":
                    time.sleep(0.035)
                    ws.send_bytes(MEDIA_HEADER.pack(1, 0.8, 2) + _make_jpeg(800, 500, (50, 70, 90)))
                    ws.send_json({"type": "media.frame.result", "data": {"request_id": ev["data"]["request_id"], "ok": True, "seq": 2}})
                elif ev["type"] == "clock.report":
                    clocks.append(ev["data"])
                elif ev["type"] == "frame.confirmed":
                    frame_confirms.append(ev["data"])
                elif ev["type"] == "task.outcome":
                    outcomes.append(ev["data"])
                    if ev["data"]["outcome"] == "completed":
                        break

            assert len(clocks) >= 2
            c1, c2 = clocks[0], clocks[1]
            # First command carries voice ASR timing, LLM TTFT, independent ACK vs client exec_ms, and derived net
            assert c1["asr_ms"] == 84.6
            assert c1["inf"] == 128.4
            assert c1["ack_ms"] >= 45.0
            assert c1["disp"] == c1["ack_ms"]
            assert c1["app"] == 18.5
            assert c1["net"] == round(c1["ack_ms"] - 18.5, 1)
            assert c1["disp"] != c1["app"]
            assert c1["obs"] is None and c1["line"] is None and c1["fb"] is None

            # Second command has no client exec_ms -> `app` and `net` are honestly None, and `asr_ms` is None
            assert c2["asr_ms"] is None
            assert c2["app"] is None
            assert c2["net"] is None
            assert c2["ack_ms"] >= 18.0

            assert len(frame_confirms) >= 1
            assert frame_confirms[0]["ok"] is True
            assert frame_confirms[0]["confirm_frame_ms"] >= 25.0
            assert outcomes[-1]["outcome"] == "completed"
            assert outcomes[-1]["state"] == "done"

        # 2) Budget exhaustion (`max_steps`) vs User cancellation (`cancelled`) vs Runtime failure (`error`)
        with client.websocket_connect("/v1/session") as ws2:
            ws2.send_json({"type": "session.create", "data": {"mode": "drive"}})
            _ = ws2.receive_json()
            _ = ws2.receive_json()
            ws2.send_bytes(MEDIA_HEADER.pack(1, 0.05, 1) + _make_jpeg(800, 500))

            # Locate the active SkydiveAppSession to cap max_steps_per_task = 1 for budget test
            sess_obj = next(iter(app.state.sessions._app_sessions.values()))
            sess_obj.runtime.cfg.agent.max_steps_per_task = 1

            # (a) max_steps
            llm.mode = "budget"
            ws2.send_json({"type": "input.text.append", "data": {"text": "Keep clicking"}})
            budget_outcome = None
            for _ in range(30):
                ev = ws2.receive_json()
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws2.send_json({"type": "computer.command.results", "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True}]}})
                elif ev["type"] == "task.outcome":
                    budget_outcome = ev["data"]
                    break
            assert budget_outcome is not None
            assert budget_outcome["state"] == "stopped"
            assert budget_outcome["outcome"] == "max_steps"

            # (b) cancelled (user Stop / nack)
            sess_obj.runtime.cfg.agent.max_steps_per_task = 6
            llm.mode = "slow_cancel"
            ws2.send_json({"type": "input.text.append", "data": {"text": "Long action"}})
            cancel_outcome = None
            for _ in range(30):
                ev = ws2.receive_json()
                if ev["type"] == "computer.commands":
                    # User clicks Stop mid-flight instead of letting task finish
                    ws2.send_json({"type": "computer.input.nack", "data": {"scope": "user"}})
                elif ev["type"] == "task.outcome" and ev["data"]["outcome"] == "cancelled":
                    cancel_outcome = ev["data"]
                    break
            assert cancel_outcome is not None
            assert cancel_outcome["state"] == "stopped"
            assert cancel_outcome["outcome"] == "cancelled"

            # (c) error
            llm.mode = "error"
            ws2.send_json({"type": "input.text.append", "data": {"text": "Trigger failure"}})
            err_outcome = None
            for _ in range(30):
                ev = ws2.receive_json()
                if ev["type"] == "task.outcome" and ev["data"]["outcome"] == "error":
                    err_outcome = ev["data"]
                    break
            assert err_outcome is not None
            assert err_outcome["state"] == "stopped"
            assert err_outcome["outcome"] == "error"
