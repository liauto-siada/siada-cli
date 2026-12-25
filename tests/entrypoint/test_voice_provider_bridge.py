"""Offline tests for the voice provider bridge."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
from types import SimpleNamespace
from typing import Any, AsyncIterator
from unittest.mock import patch

import pytest

from siada.entrypoint import voice_provider_bridge as bridge
from siada.entrypoint.voice_provider_bridge import (
    VoiceConfigurationError,
    _StreamingASRManager,
    handle_request,
)
from siada.provider.asr import ASRSessionConfig, ASRTranscriptEvent, RealtimeASRProvider, RealtimeASRSession

_TRACE_ID = "0123456789abcdef" * 2


class _Clock:
    ms = 0

    def monotonic(self) -> float:
        return self.ms / 1000


class _FakeASRSession(RealtimeASRSession):
    def __init__(self, events: list[ASRTranscriptEvent]) -> None:
        self._events = events
        self.chunks: list[bytes] = []
        self.finished = False

    async def send_audio(self, pcm_bytes: bytes) -> None:
        self.chunks.append(pcm_bytes)

    async def finish(self) -> None:
        self.finished = True

    async def events(self) -> AsyncIterator[ASRTranscriptEvent]:
        for ev in self._events:
            yield ev

    async def close(self) -> None:
        return None


class _FakeASRProvider(RealtimeASRProvider):
    def __init__(self, *, available: bool = True, events: list[ASRTranscriptEvent] | None = None) -> None:
        self.provider_name = "li"
        self._available = available
        self._events = events or []
        self.last_config: ASRSessionConfig | None = None
        self.last_session: _FakeASRSession | None = None

    def is_available(self, env=None) -> bool:
        return self._available

    @asynccontextmanager
    async def open_session(self, config: ASRSessionConfig, *, env=None) -> AsyncIterator[RealtimeASRSession]:
        self.last_config = config
        self.last_session = _FakeASRSession(self._events)
        yield self.last_session


@pytest.mark.asyncio
async def test_voice_catalogue_and_override_share_visual_models(monkeypatch) -> None:
    from siada.services.model_info_service import ModelInfoService

    text = SimpleNamespace(model_name="text", supports_images=False)
    vision = SimpleNamespace(model_name="vision", supports_images=True)
    chosen = SimpleNamespace(model_name="chosen", supports_images=True)
    configs = {item.model_name: item for item in (text, vision, chosen)}
    monkeypatch.setattr("siada.config.conf_store.get_conf_section",
                        lambda _: {"model": "text", "vision_model": "vision", "provider": "li"})
    monkeypatch.setattr("siada.models.model_base_config.get_model_config", configs.get)
    monkeypatch.setattr(ModelInfoService, "get_selectable_model_names", lambda: list(configs))
    monkeypatch.setattr(ModelInfoService, "get_models_with_images", lambda: [vision, chosen])

    async def fake_completion(*args, **kwargs):
        assert kwargs["model"] == "chosen"
        assert kwargs["provider"] == "li"
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None))

    monkeypatch.setattr("siada.provider.one_shot.stream_one_shot_completion", fake_completion)
    emitted = []
    await handle_request({"type": "model_list"}, emitted.append)
    await handle_request({"type": "status"}, emitted.append)
    await handle_request({"type": "completion", "model": "chosen", "messages": []}, emitted.append)
    with pytest.raises(VoiceConfigurationError, match="视觉模型目录"):
        await handle_request({"type": "status", "model": "text"}, emitted.append)
    assert emitted == [
        {"type": "done", "models": ["vision", "chosen"]},
        {"type": "done", "model": "vision", "provider": "li"},
        {"type": "done", "model": "chosen", "provider": "li", "usage": {}},
    ]


@pytest.mark.asyncio
async def test_asr_status_reports_active_provider() -> None:
    emitted: list[dict[str, Any]] = []
    fake_provider = _FakeASRProvider(available=True)

    with (
        patch("siada.provider.asr.resolve_asr_provider_name", return_value="li"),
        patch("siada.provider.asr.get_asr_provider", return_value=fake_provider),
    ):
        await handle_request({"type": "asr_status"}, emitted.append)

    assert emitted == [{"type": "done", "provider": "li"}]


@pytest.mark.asyncio
async def test_asr_status_raises_when_provider_unavailable() -> None:
    fake_provider = _FakeASRProvider(available=False)

    with (
        patch("siada.provider.asr.resolve_asr_provider_name", return_value="default"),
        patch("siada.provider.asr.get_asr_provider", return_value=fake_provider),
        pytest.raises(VoiceConfigurationError),
    ):
        await handle_request({"type": "asr_status"}, lambda _: None)


@pytest.mark.asyncio
async def test_transcribe_streams_pcm_and_collects_final_text() -> None:
    emitted: list[dict[str, Any]] = []
    fake_provider = _FakeASRProvider(
        available=True,
        events=[
            ASRTranscriptEvent(text="打开", is_final=False),
            ASRTranscriptEvent(text="打开设置", is_final=True),
        ],
    )
    pcm = b"\x01\x02" * 2000  # 4000 bytes -> 2 chunks (3200 + 800)

    with (
        patch("siada.provider.asr.resolve_asr_provider_name", return_value="li"),
        patch("siada.provider.asr.get_asr_provider", return_value=fake_provider),
    ):
        await handle_request(
            {
                "type": "transcribe",
                "audio_b64": base64.b64encode(pcm).decode("ascii"),
                "sample_rate": 16000,
                "language": "zh",
            },
            emitted.append,
        )

    assert emitted == [{"type": "done", "text": "打开设置", "provider": "li"}]
    assert fake_provider.last_config == ASRSessionConfig(audio_format="pcm", sample_rate=16000, language="zh")
    assert fake_provider.last_session is not None
    assert b"".join(fake_provider.last_session.chunks) == pcm
    assert fake_provider.last_session.finished is True


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_id", [None, _TRACE_ID, _TRACE_ID.upper(), _TRACE_ID + "\n", 123])
async def test_transcribe_falls_back_to_latest_text_when_no_final_flag(trace_id: Any) -> None:
    emitted: list[dict[str, Any]] = []
    fake_provider = _FakeASRProvider(
        available=True,
        events=[
            ASRTranscriptEvent(text="你好", is_final=False),
            ASRTranscriptEvent(text="你好世界", is_final=False),
        ],
    )
    pcm = b"\x00\x01" * 500

    with (
        patch("siada.provider.asr.resolve_asr_provider_name", return_value="li"),
        patch("siada.provider.asr.get_asr_provider", return_value=fake_provider),
    ):
        request = {"type": "transcribe", "audio_b64": base64.b64encode(pcm).decode("ascii")}
        if trace_id is not None:
            request["trace_id"] = trace_id
        await handle_request(request, emitted.append)

    if trace_id == _TRACE_ID:
        timing = emitted[0].pop("timing")
        assert timing["session_source"] == "fresh"
        assert timing["has_final"] is False
        assert 0 <= timing["session_acquire_ms"] <= timing["first_event_ms"] <= timing["first_text_ms"]
        assert timing["first_text_ms"] <= timing["total_ms"]
        assert "first_packet_ms" not in timing
        assert "finish_to_upstream_end_ms" not in timing  # This fake ends before the send task runs.
    assert emitted == [{"type": "done", "text": "你好世界", "provider": "li"}]


@pytest.mark.asyncio
async def test_transcribe_short_audio_returns_empty_without_opening_session() -> None:
    emitted: list[dict[str, Any]] = []
    fake_provider = _FakeASRProvider(available=True)

    with (
        patch("siada.provider.asr.resolve_asr_provider_name", return_value="li"),
        patch("siada.provider.asr.get_asr_provider", return_value=fake_provider),
    ):
        await handle_request(
            {"type": "transcribe", "audio_b64": base64.b64encode(b"\x00" * 100).decode("ascii")},
            emitted.append,
        )

    assert emitted == [{"type": "done", "text": "", "provider": "li"}]
    assert fake_provider.last_session is None


@pytest.mark.asyncio
async def test_streaming_asr_manager_uses_prewarmed_standby_and_refills() -> None:
    class _LiveSession(RealtimeASRSession):
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.chunks: list[bytes] = []
            self.finished = False
            self.closed = False
            self._events_q: asyncio.Queue[ASRTranscriptEvent | None] = asyncio.Queue()

        async def send_audio(self, pcm_bytes: bytes) -> None:
            self.chunks.append(pcm_bytes)
            if len(self.chunks) == 1:
                self._events_q.put_nowait(ASRTranscriptEvent(text=f"s{self.idx}:打开", is_final=False))

        async def finish(self) -> None:
            self.finished = True
            self._events_q.put_nowait(ASRTranscriptEvent(text=f"s{self.idx}:打开设置", is_final=True))
            self._events_q.put_nowait(None)

        async def events(self) -> AsyncIterator[ASRTranscriptEvent]:
            while (ev := await self._events_q.get()) is not None:
                yield ev

        async def close(self) -> None:
            self.closed = True

    sessions: list[_LiveSession] = []

    class _LiveProvider(RealtimeASRProvider):
        provider_name = "li"

        def is_available(self, env=None) -> bool:
            return True

        @asynccontextmanager
        async def open_session(self, config: ASRSessionConfig, *, env=None) -> AsyncIterator[RealtimeASRSession]:
            sess = _LiveSession(len(sessions) + 1)
            sessions.append(sess)
            try:
                yield sess
            finally:
                await sess.close()

    emitted: list[dict[str, Any]] = []
    done_ev = asyncio.Event()

    def _emit(payload: dict[str, Any]) -> None:
        emitted.append(payload)
        if payload.get("type") == "asr_done":
            done_ev.set()

    manager = _StreamingASRManager(_emit)
    with (
        patch("siada.provider.asr.resolve_asr_provider_name", return_value="li"),
        patch("siada.provider.asr.get_asr_provider", return_value=_LiveProvider()),
    ):
        # 1. Prewarm opens session #1 ahead of speech.
        manager.schedule_prewarm(sample_rate=16000, language="zh")
        for _ in range(50):
            if manager._standby is not None:
                break
            await asyncio.sleep(0.01)
        assert len(sessions) == 1

        # 2. First utterance claims prewarmed session #1 without reconnecting.
        await manager.start(1, sample_rate=16000, language="zh")
        manager.feed(1, base64.b64encode(b"\x01\x02" * 500).decode("ascii"))
        manager.finish(1)
        await asyncio.wait_for(done_ev.wait(), timeout=2.0)

        # 3. Finishing utterance #1 immediately prewarms session #2 in background.
        for _ in range(50):
            if manager._standby is not None:
                break
            await asyncio.sleep(0.01)
        assert len(sessions) == 2
        assert sessions[0].finished is True
        assert sessions[0].closed is True
        assert sessions[1].closed is False

        # 4. Closing standby (user paused) cleanly closes session #2.
        await manager.cancel(close_standby=True)
        assert sessions[1].closed is True

    assert emitted == [
        {"type": "asr_partial", "stream_id": 1, "text": "s1:打开", "is_final": False},
        {"type": "asr_partial", "stream_id": 1, "text": "s1:打开设置", "is_final": True},
        {"type": "asr_done", "stream_id": 1, "text": "s1:打开设置", "provider": "li"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source,acquire_ms", [("fresh", 30), ("warm", 0), ("wait", 26)])
async def test_streaming_asr_timing_uses_actual_acquire_and_wire_boundaries(
    monkeypatch, source: str, acquire_ms: int,
) -> None:
    from siada.internal.provider.li import asr as li_asr

    clock = _Clock()
    monkeypatch.setattr(bridge, "time", clock)
    monkeypatch.setattr(li_asr, "monotonic", clock.monotonic)
    auth_started = asyncio.Event()
    allow_auth = asyncio.Event()
    auth_count = 0

    async def fake_headers(*args, **kwargs) -> dict[str, str]:
        nonlocal auth_count
        auth_count += 1
        if auth_count > 1:
            await asyncio.Future()  # Refill must not advance the utterance's test clock.
        clock.ms += 4
        auth_started.set()
        await allow_auth.wait()
        clock.ms += 6
        return {}

    frames: asyncio.Queue[tuple[int, str | None]] = asyncio.Queue()

    class Upstream:
        async def send(self, data: bytes | str) -> None:
            if isinstance(data, bytes):
                frames.put_nowait((2, "{}"))
                frames.put_nowait((3, '{"result":{"text":""}}'))
                frames.put_nowait((5, '{"result":{"text":"打开"}}'))
            else:
                assert data == "FILE_END"
                clock.ms += 7
                frames.put_nowait((4, '{"is_final":true}'))  # No text to normalize.
                frames.put_nowait((8, None))

        async def __aiter__(self) -> AsyncIterator[str]:
            while True:
                elapsed, frame = await frames.get()
                clock.ms += elapsed
                if frame is None:
                    return
                yield frame

    @asynccontextmanager
    async def connector():
        clock.ms += 15
        yield Upstream()

    async def fake_connect(url, headers):
        clock.ms += 5
        return connector()

    monkeypatch.setattr(li_asr, "build_li_asr_headers", fake_headers)
    provider = li_asr.LiRealtimeASRProvider(
        upstream_connect=fake_connect, default_stream_url="wss://asr.example.test/ws",
    )
    monkeypatch.setattr(bridge, "resolve_voice_asr", lambda: ("li", provider))
    partial = asyncio.Event()
    emitted = []

    def emit(packet):
        emitted.append(packet)
        if packet["type"] == "asr_partial":
            partial.set()

    manager = _StreamingASRManager(emit)
    try:
        if source != "fresh":
            manager.schedule_prewarm()
            await asyncio.wait_for(auth_started.wait(), timeout=1)
        if source != "wait":
            allow_auth.set()
        if source == "warm":
            await asyncio.wait_for(manager._prewarm_task, timeout=1)
            clock.ms += 40  # Idle standby age is not acquisition time.
        timing = bridge._request_timing("asr_start", _TRACE_ID)
        await manager.start(1, timing=timing)
        if source == "wait":
            await asyncio.sleep(0)  # Let acquisition enter the pending-prewarm branch.
            allow_auth.set()
        manager.feed(1, base64.b64encode(b"\x00" * 320).decode("ascii"))
        await asyncio.wait_for(partial.wait(), timeout=1)
        clock.ms += 10
        task = manager._task
        manager.finish(1)
        await asyncio.wait_for(task, timeout=1)
    finally:
        await manager.cancel(close_standby=True)

    timing = emitted[-1].pop("timing")
    assert emitted == [
        {"type": "asr_partial", "stream_id": 1, "text": "打开", "is_final": False},
        {"type": "asr_done", "stream_id": 1, "text": "打开", "provider": "li"},
    ]
    assert timing.pop("session_source") == source
    assert timing.pop("has_final") is True
    expected = {
        "session_acquire_ms": acquire_ms,
        "first_packet_ms": acquire_ms + 2,
        "first_event_ms": acquire_ms + 5,
        "first_text_ms": acquire_ms + 10,
        "asr_end_to_finish_ms": 7,
        "finish_to_upstream_end_ms": 12,
        "tail_after_text_ms": 12,
        "total_ms": acquire_ms + 39,
    }
    if source == "fresh":
        expected.update(auth_ms=10, connect_ms=20)
    else:
        expected.update(prewarm_open_ms=30, prewarm_auth_ms=10, prewarm_connect_ms=20)
    assert timing == pytest.approx(expected)


@pytest.mark.asyncio
async def test_streaming_asr_error_keeps_timing_when_connect_fails(monkeypatch) -> None:
    from siada.internal.provider.li import asr as li_asr

    clock = _Clock()
    monkeypatch.setattr(bridge, "time", clock)
    monkeypatch.setattr(li_asr, "monotonic", clock.monotonic)

    async def fake_headers(*args, **kwargs):
        clock.ms += 3
        return {}

    async def fake_connect(url, headers):
        clock.ms += 8
        raise RuntimeError("sensitive upstream message")

    monkeypatch.setattr(li_asr, "build_li_asr_headers", fake_headers)
    provider = li_asr.LiRealtimeASRProvider(upstream_connect=fake_connect)
    monkeypatch.setattr(bridge, "resolve_voice_asr", lambda: ("li", provider))
    emitted = []
    manager = _StreamingASRManager(emitted.append)
    await manager.start(1, timing=bridge._request_timing("asr_start", _TRACE_ID))
    try:
        await asyncio.wait_for(manager._task, timeout=1)
    finally:
        await manager.cancel(close_standby=True)
    timing = emitted[0].pop("timing")
    assert emitted == [{
        "type": "asr_error", "stream_id": 1, "message": "Siada 语音识别请求失败 (RuntimeError)",
    }]
    assert timing.pop("has_final") is False
    assert timing == pytest.approx({"auth_ms": 3, "connect_ms": 8, "total_ms": 11})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,traced", [(False, True), (True, True), (False, False)])
async def test_completion_timing_on_existing_stdio_terminal(
    monkeypatch, failure: bool, traced: bool,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(bridge, "time", clock)
    closed_in = []

    def resolve_model():
        clock.ms += 10
        return "gpt-4o", "default", {}

    async def fake_completion(*args, **kwargs):
        try:
            clock.ms += 20
            yield SimpleNamespace(type="response.created")
            clock.ms += 30
            yield SimpleNamespace(type="response.output_text.delta", delta="回答")
            clock.ms += 40
            if failure:
                yield SimpleNamespace(type="response.failed")
            else:
                yield SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None))
        finally:
            closed_in.append(asyncio.current_task())

    @asynccontextmanager
    async def fake_runtime():
        yield

    completion = {"type": "completion", "messages": []}
    if traced:
        completion["trace_id"] = _TRACE_ID
    requests = [
        completion,
        {"type": "transcribe", "audio_b64": "!", "trace_id": _TRACE_ID},
        {"type": "asr_start", "sample_rate": "invalid", "trace_id": _TRACE_ID},
        {"type": "transcribe", "audio_b64": "!", "trace_id": _TRACE_ID.upper()},
    ]
    monkeypatch.setattr(bridge.sys, "stdin", io.StringIO("\n".join(map(json.dumps, requests))))
    monkeypatch.setattr(bridge, "resolve_voice_model", resolve_model)
    monkeypatch.setattr("siada.provider.provider_factory.provider_runtime", fake_runtime)
    monkeypatch.setattr("siada.provider.one_shot.stream_one_shot_completion", fake_completion)
    emitted = []
    await bridge.serve(emitted.append)

    assert closed_in == [asyncio.current_task()]
    assert len(emitted) == 6
    assert emitted[:2] == [
        {"type": "ready", "version": 1, "capabilities": ["model_selection"]},
        {"type": "delta", "text": "回答"},
    ]
    if traced:
        assert emitted[2].pop("timing") == pytest.approx({
            "model_start_ms": 10,
            "model_resolve_ms": 10,
            "model_settings_ms": 0,
            "model_first_event_ms": 20,
            "model_first_text_ms": 50,
            "model_total_ms": 90,
            "total_ms": 100,
        })
    if failure:
        assert emitted[2] == {"type": "error", "message": "Siada provider 请求失败 (RuntimeError)"}
    else:
        assert emitted[2] == {"type": "done", "model": "gpt-4o", "provider": "default", "usage": {}}
    assert emitted[3] == emitted[4] == {
        "type": "error", "message": "Siada provider 请求失败 (ValueError)",
        "timing": {"has_final": False, "total_ms": 0.0},
    }
    assert emitted[5] == {"type": "error", "message": "Siada provider 请求失败 (ValueError)"}
