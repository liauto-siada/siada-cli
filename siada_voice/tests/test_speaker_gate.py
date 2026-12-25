import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from skydive_agent.audio.speaker import Thresholds, load_model, unit
from skydive_agent.audio.speaker_gate import SpeakerGate
from skydive_agent.audio.asr import ASREvent
from skydive_agent.audio.vad import SileroVAD, VADEvent
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.config import SpeakerConfig, load_config
from test_voice_intent import make_session, until


class Model:
    thresholds = Thresholds(.2, .6, .9)
    model_id = "fixture"

    def extract(self, pcm):
        return unit([1, 0] if pcm[0] == 1 else [0, 1])


def test_profile():
    now = [0]
    gate = SpeakerGate("a", SpeakerConfig(), clock=lambda: now[0])
    gate.reset(True, Model())
    owner = unit([1, 0])
    gate.learn(owner, "IGNORE")
    gate.learn(owner, "FAILED")
    assert gate.state == "empty"
    gate.learn(owner, "START_ACCEPTED")
    assert gate.state == "provisional"
    now[0] = 61
    gate.expire(True)
    assert gate.state == "empty"
    gate.learn(owner, "START_ACCEPTED")
    for _ in range(6):
        gate.learn(unit([1, .4]), "APPEND_COMMITTED")
    assert gate.state == "active" and len(gate.recent) == 4
    assert gate.classify(unit([0, 1])) == "reject"
    assert gate.classify(unit([1, 2])) == "uncertain"
    assert gate.classify(None) == "uncertain"
    now[0] += 301
    gate.learn(unit([1, 1]), "INTERRUPT_COMMITTED")
    gate.expire(True)
    assert np.array_equal(gate.anchor, owner)
    gate.expire(False)
    assert gate.state == "empty"


def test_invalid_model(tmp_path):
    for bad in ([0, 0], [np.nan, 1], [[1]]):
        assert unit(bad) is None
    path = tmp_path / "manifest.json"
    (tmp_path / "model.onnx").write_bytes(b"invalid")
    path.write_text(json.dumps(dict(model="model.onnx", version="1", sample_rate=16000,
                                    sha256="0"*64, calibrated=True, reject=.2, accept=.6, update=.9)))
    with pytest.raises(ValueError, match="hash"):
        load_model(path)
    config = tmp_path / "config.toml"
    config.write_text("[speaker]\nmin_verify_ms = -1")
    with pytest.raises(ValueError):
        load_config(config)


def session_with_gate(path, stage="action"):
    session, fake = make_session(path, stage)
    session.live_on = True
    session.runtime.vad = SileroVAD(session.runtime.cfg.vad, prob_fn=lambda pcm: 1)
    session.speaker.reset(True, Model())
    session.runtime.asr = SimpleNamespace(name="local", transcribe=AsyncMock(return_value=ASREvent("打开日历")))
    return session, fake


def utterance(session, speaker=1, ms=1300):
    pcm = bytes([speaker, 20]) * (16 * ms)
    session._speaker_audio(VADEvent("speech_start", pcm, ms, voiced_bytes=len(pcm)))
    candidate = session.speaker.current
    session._speaker_audio(VADEvent("speech_end", pcm, ms))
    return candidate


@pytest.mark.parametrize("label", ["IGNORE", "APPEND", "INTERRUPT"])
def test_real_intent_outcomes(tmp_path, label):
    async def run():
        session, fake = session_with_gate(tmp_path)
        gate, intent = session.speaker, session.runtime.intent
        first = utterance(session)
        await fake.blocked.wait()
        assert gate.state == "empty"
        fake.release.set()
        await first.job
        assert gate.state == "provisional"
        await until(lambda: not intent.running)
        fake.stage = "fast"
        fake.prompts.clear()
        fake.blocked.clear()
        fake.release.clear()
        await session._start_task("测试", source="text")
        await fake.blocked.wait()
        fake.responses = [[label + "\n", 'done "ok"\n']]
        fake.allow.set()
        before = intent.goal_revision
        await utterance(session).job
        assert len(fake.intent_prompts) == 1
        assert gate.state == ("provisional" if label == "IGNORE" else "active")
        assert intent.goal_revision == before + int(label != "IGNORE")
        fake.release.set()
        await session.runtime.aclose()
    asyncio.run(asyncio.wait_for(run(), 4))


@pytest.mark.parametrize("route", ["local", "http", "siada"])
def test_bystander_and_short_stop(tmp_path, route):
    async def run():
        session, fake = session_with_gate(tmp_path)
        gate, rt = session.speaker, session.runtime
        gate.learn(unit([1, 0]), "START_ACCEPTED")
        rt.intent.begin("test")
        rt.asr.name = route
        rt.asr.supports_streaming = route == "siada"
        rt.asr.open_stream = AsyncMock()
        rt.asr.transcribe.return_value = ASREvent("停止")
        await utterance(session, 2).job
        assert rt.intent.running and not rt.intent.pending and rt.intent.serial == 0
        rt.asr.transcribe.return_value = ASREvent("继续")
        await utterance(session, 1, 300).job
        assert rt.intent.running and rt.intent.serial == 0
        rt.asr.transcribe.return_value = ASREvent("停")
        await utterance(session, 1, 300).job
        assert rt.intent.running == (route != "local")
        if route != "local":
            rt.asr.transcribe.assert_not_called()
            rt.asr.open_stream.assert_not_called()
        assert not fake.actions and not fake.intent_prompts and not gate.queue
        await rt.aclose()
    asyncio.run(asyncio.wait_for(run(), 3))


def test_order_and_reset(tmp_path):
    async def run():
        session, fake = session_with_gate(tmp_path)
        gate = session.speaker
        barrier = asyncio.Event()

        async def transcribe(pcm, rate):
            if pcm[0] == 1:
                await barrier.wait()
            return ASREvent("打开日历")

        session.runtime.asr.transcribe = transcribe
        a, b, c = (utterance(session, i) for i in (1, 2, 2))
        assert utterance(session) is None
        await asyncio.sleep(.02)
        assert session.runtime.intent.ready.is_set() and not b.job.done()
        barrier.set()
        fake.release.set()
        await asyncio.gather(a.job, b.job, c.job)
        assert session.runtime.intent.serial == 1 and not gate.queue
        barrier.clear()
        old = utterance(session)
        await session.handle_json(json.dumps(dict(type="speaker.reset", data=dict(request_id=2))))
        await asyncio.gather(old.job, return_exceptions=True)
        assert gate.state == "empty" and not old.pcm and not old.audio
        await session.handle_json(json.dumps(dict(type="speaker.configure", data=dict(request_id=3, enabled=False))))
        assert gate.state == "off"
        await session.runtime.aclose()
    asyncio.run(asyncio.wait_for(run(), 4))


def test_silero_counts_only_voiced_frames():
    vad = SileroVAD(prob_fn=lambda pcm: float(bool(pcm[0])))
    events = vad.feed(b"\x01\x40" * (512 * 42) + bytes(1024 * 40))
    assert events[-1].kind == "speech_end"
    assert sum(e.voiced_bytes for e in events) == 42 * 1024


def test_remote_stream_and_stale_epoch(tmp_path):
    async def run():
        session, fake = session_with_gate(tmp_path)
        rt = session.runtime
        session.speaker.learn(unit([1, 0]), "START_ACCEPTED")
        stream = AsyncMock()
        release = asyncio.Event()

        async def events():
            for index in range(5):
                yield str(index), False, 1.
            await release.wait()
            yield "停止", True, 2.

        stream.events = events
        rt.asr.name = "siada"
        rt.asr.supports_streaming = True
        rt.asr.open_stream = AsyncMock(return_value=stream)
        rt.intent.begin("test")
        c = utterance(session)
        await until(lambda: len(c.partials) == 3 and stream.finish.await_count == 1)
        assert list(c.partials) == ["2", "3", "4"]
        assert b"".join(call.args[0] for call in stream.send_chunk.await_args_list) == b"\x01\x14" * 20800
        assert not rt.intent.pending and not fake.actions
        rt.intent.running = False
        release.set()
        await c.job
        assert rt.intent.serial == 0 and rt.intent.execution_epoch == 0
        await rt.aclose()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_unavailable_and_ptt(tmp_path):
    async def run():
        session, fake = session_with_gate(tmp_path)
        rt = session.runtime
        session.speaker.cfg.model_manifest = str(tmp_path / "absent")
        await session._configure_speaker(True, 1)
        await session._speaker_load
        assert session.speaker.state == "unavailable"
        packet = MEDIA_HEADER.pack(2, 1, 1) + b"\x01\x14" * 4800
        await session.handle_binary(packet)
        rt.asr.transcribe.assert_not_called()
        await session.handle_json('{"type":"live.stop","data":{}}')
        await session.handle_binary(packet)
        fake.release.set()
        await session.handle_json('{"type":"input.audio.end","data":{}}')
        await until(lambda: rt.is_idle)
        assert len(fake.actions) and session.speaker.anchor is None
        await session.handle_json('{"type":"speaker.configure","data":{"enabled":0,"request_id":2}}')
        assert session.speaker.enabled
        await session._configure_speaker(False, 3)
        assert session.speaker.state == "off" and not rt.intent.pending
        await rt.aclose()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_no_admission_on_invalid_vectors(tmp_path):
    async def run():
        session, _ = session_with_gate(tmp_path)
        gate = session.speaker
        gate.model.extract = lambda pcm: np.array([np.nan, 0])
        for _ in range(3):
            await utterance(session).job
        assert gate.state == "unavailable" and not gate.queue
        assert session.runtime.intent.serial == 0
        await session.runtime.aclose()

    asyncio.run(asyncio.wait_for(run(), 3))