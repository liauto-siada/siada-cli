"""Tests for streaming partial VAD/ASR and speculative fast-model early execution."""
from __future__ import annotations

import asyncio
import json
import struct
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from PIL import Image

from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.audio.vad import EnergyVAD, SileroVAD
from skydive_agent.config import AppConfig, VADConfig, load_config
from skydive_agent.llm.client import LLMCallResult


def _tone_pcm16(ms: int, rate: int = 16000, amp: int = 12000) -> bytes:
    n = int(rate * ms / 1000)
    return struct.pack(f"<{n}h", *[amp if (i % 8) < 4 else -amp for i in range(n)])


def _silence_pcm16(ms: int, rate: int = 16000) -> bytes:
    return b"\x00\x00" * int(rate * ms / 1000)


def _jpeg(color: tuple[int, int, int] = (40, 80, 140)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_interrupt_floor_can_be_tuned_outside_app_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "Voice.app" / "Contents" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[vad]\nspeech_dbfs = -50\ninterrupt_dbfs = -32\n")
    monkeypatch.setattr("skydive_agent.config._default_user_data_dir", lambda: tmp_path)
    monkeypatch.delenv("SKYDIVE_INTERRUPT_DBFS", raising=False)
    quiet = _tone_pcm16(96, amp=200)
    assert not EnergyVAD(load_config(config).vad).feed(quiet, interrupting=True)
    (tmp_path / ".env.local").write_text("SKYDIVE_INTERRUPT_DBFS=-50\n")
    cfg = load_config(config).vad
    assert cfg.interrupt_dbfs == cfg.speech_dbfs == -50
    assert EnergyVAD(cfg).feed(quiet, interrupting=True)[0].kind == "speech_start"


@pytest.mark.parametrize("backend", ["silero", "energy"])
def test_interrupt_requires_sustained_foreground_speech_only_at_onset(backend: str) -> None:
    cfg = VADConfig(backend=backend, speech_dbfs=-50, interrupt_dbfs=-36, hangover_ms=96)
    vad = SileroVAD(cfg, prob_fn=lambda _: 0.99) if backend == "silero" else EnergyVAD(cfg)
    quiet = _tone_pcm16(32, amp=200)  # About -44 dBFS, still classified as speech.
    loud = _tone_pcm16(32, amp=2000)

    # A long conversation and a single loud syllable cannot start an interruption.
    for frame in [quiet] * 50 + [loud, quiet, loud, loud]:
        assert not vad.feed(frame, interrupting=True)
    assert not vad.in_speech
    (start,) = vad.feed(loud, interrupting=True)
    assert start.kind == "speech_start"
    assert start.pcm.endswith(quiet + loud * 3)
    assert start.duration_ms <= 96 + cfg.start_ms

    # Soft words in an accepted turn must not count towards trailing silence.
    for _ in range(4):
        assert vad.feed(quiet, interrupting=True)[0].kind == "speech_chunk"
    end = vad.feed(_silence_pcm16(96), interrupting=True)[-1]
    assert end.kind == "speech_end"
    assert end.pcm == start.pcm + quiet * 4 + _silence_pcm16(96)
    assert not vad.feed(quiet, interrupting=True)
    assert vad.flush() == []

    # Idle listening retains its normal sensitivity.
    assert vad.feed(quiet * 3)[0].kind == "speech_start"


def test_interrupt_does_not_reuse_quiet_idle_frames_or_bypass_silero() -> None:
    cfg = VADConfig(speech_dbfs=-50)
    loud = _tone_pcm16(32, amp=2000)
    quiet = _tone_pcm16(32, amp=200)
    vad = SileroVAD(cfg, prob_fn=lambda win: 0.99 if win in (quiet, loud) else 0.01)
    assert not vad.feed(quiet * 2)
    assert not vad.feed(loud, interrupting=True)
    assert not vad.feed(_tone_pcm16(320, amp=8000), interrupting=True)
    assert not vad.feed(loud * 2, interrupting=True)
    vad.reset()
    assert not vad.feed(loud, interrupting=True)
    assert vad.feed(loud * 2, interrupting=True)[0].pcm == loud * 3


def test_vad_emits_periodic_speech_partial_events_while_speaking() -> None:
    cfg = VADConfig(
        backend="silero",
        sample_rate=16000,
        start_ms=90,
        hangover_ms=250,
        streaming_partial=True,
        partial_min_ms=300,
        partial_interval_ms=300,
    )
    vad = SileroVAD(cfg, prob_fn=lambda chunk: 0.95 if any(b != 0 for b in chunk) else 0.01)

    events = []
    # 1050ms continuous speech -> speech_start + multiple speech_partial snapshots
    for _ in range(33):
        events.extend(vad.feed(_tone_pcm16(32)))
    # 320ms silence -> speech_end
    for _ in range(10):
        events.extend(vad.feed(_silence_pcm16(32)))

    kinds = [e.kind for e in events]
    assert "speech_start" in kinds
    partials = [e for e in events if e.kind == "speech_partial"]
    assert len(partials) >= 2
    assert partials[-1].duration_ms > partials[0].duration_ms
    assert kinds[-1] == "speech_end"
    assert events[-1].trailing_silence_ms == 256

    # EnergyVAD also emits speech_partial cleanly
    evad = EnergyVAD(cfg)
    eevents = []
    for _ in range(25):
        eevents.extend(evad.feed(_tone_pcm16(40)))
    assert any(e.kind == "speech_partial" for e in eevents)
    assert evad.feed(_silence_pcm16(280))[-1].trailing_silence_ms == 280


class _EarlyActionMockLLM:
    def __init__(self, partial_reply: str, final_reply: str) -> None:
        self.partial_reply = partial_reply
        self.final_reply = final_reply
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 15.0
        self.fast_messages: list[list[dict[str, Any]]] = []
        self.reflect_calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_messages.append(list(messages))
        last_text = str(messages[-1]["content"])
        if "Trigger: partial_speech" in last_text:
            yield self.partial_reply + "\n"
        else:
            yield self.final_reply + "\n"

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls += 1
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def test_submit_partial_speech_runs_safe_prep_and_preserves_kv_prefix_for_final(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.early_action_on_partial = True

    llm = _EarlyActionMockLLM(
        partial_reply='open_app "Google Chrome"',
        final_reply='say "Browser opened and ready to search"\ndone "completed"',
    )
    exe = DryRunExecutor()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), executor=exe)
    rt.update_frame(_jpeg(), 320, 180, label="screen")

    # 1. Mid-sentence partial speech executes safe `open_app` immediately with ZERO slow reflection
    r_partial = asyncio.run(rt.submit_partial_speech("Open the browser", wait=True))
    assert r_partial["status"] == "early_acted"
    assert llm.reflect_calls == 0
    assert [c.verb for c in exe.executed] == ["open_app"]

    # 2. Final complete utterance seamlessly extends the exact same KV-cache prefix!
    r_final = asyncio.run(rt.submit_text("Open the browser and search for Python", source="voice", wait=True))
    assert r_final["status"] == "completed"
    assert len(llm.fast_messages) == 2
    assert llm.fast_messages[1][: len(llm.fast_messages[0])] == llm.fast_messages[0]


def test_submit_partial_speech_blocks_unsafe_verbs_until_final(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.early_action_on_partial = True

    # Even if the model tries to type or press Enter mid-sentence, hard guardrail blocks it!
    llm = _EarlyActionMockLLM(
        partial_reply='type "half sentence"\npress return',
        final_reply='done "ok"',
    )
    exe = DryRunExecutor()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), executor=exe)
    rt.update_frame(_jpeg(), 320, 180, label="screen")

    r_partial = asyncio.run(rt.submit_partial_speech("Send a message saying", wait=True))
    assert r_partial["status"] == "early_noop"
    assert exe.executed == []  # Neither `type` nor `press return` executed mid-sentence!


def test_instant_partial_prelaunch_zero_llm_and_guardrail(tmp_path: Path) -> None:
    from skydive_agent.actions.parser import match_instant_partial_prep

    c1 = match_instant_partial_prep("你需要在VS Code打开")
    assert c1 is not None and c1.verb == "open_app" and c1.args["text"] == "Visual Studio Code"
    c2 = match_instant_partial_prep("帮我打开浏览器然后")
    assert c2 is not None and c2.verb == "open_app" and c2.args["text"] == "Google Chrome"
    c3 = match_instant_partial_prep("打开B站看个视频")
    assert c3 is not None and c3.verb == "open_url" and "bilibili.com" in c3.args["text"]
    # Destructive verbs MUST NEVER trigger instant pre-launch
    assert match_instant_partial_prep("帮我关闭浏览器并删除邮件") is None

    # End-to-end zero-LLM execution + dedup + KV-cache memory recording
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.early_action_on_partial = True

    llm = _EarlyActionMockLLM(partial_reply="noop", final_reply='done "ok"')
    exe = DryRunExecutor()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), executor=exe)
    rt.update_frame(_jpeg(), 320, 180, label="screen")

    r1 = asyncio.run(rt.submit_partial_speech("帮我打开浏览器", wait=True))
    assert r1["status"] == "early_acted" and r1.get("instant") is True
    assert len(llm.fast_messages) == 0  # Zero LLM roundtrip!
    assert [c.raw for c in exe.executed] == ['open_app "Google Chrome"']

    # Repeat same partial in same utterance -> deduplicated
    r2 = asyncio.run(rt.submit_partial_speech("帮我打开浏览器然后", wait=True))
    assert r2["status"] == "early_noop" and len(exe.executed) == 1


def test_event_driven_wait_wakes_immediately_on_live_audio_or_screen_and_partial_say_allowed(tmp_path: Path) -> None:
    """1) Partial speech can emit immediate `say` replies;
    2) Active `wait 2000` wakes in <200ms when `push_live_stream_update` delivers live speech/frame."""
    import time

    class _StreamWaitLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 5.0
            self.fast_prompts: list[str] = []

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            content = messages[-1]["content"]
            txt = content if isinstance(content, str) else " ".join(p.get("text", "") for p in content if p.get("type") == "text")
            self.fast_prompts.append(txt)
            n = len(self.fast_prompts)
            if n == 1:
                yield 'say "Reacting live mid-speech!"\n'
            elif n == 2:
                yield "wait 2000\n"
            else:
                yield 'say "Saw live update!"\ndone "finished"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

        async def aclose(self) -> None:
            return None

    async def _run() -> None:
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "runs")
        cfg.agent.dry_run = True
        cfg.agent.auto_capture_screen = False
        cfg.agent.early_action_on_partial = True

        llm = _StreamWaitLLM()
        rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
        rt.update_frame(_jpeg(), 320, 180, label="f1")
        replies: list[str] = []
        rt.on_event(lambda ev: replies.append(ev.data["text"]) if ev.type == "assistant.reply" else None)

        # 1. Mid-speech `say` is allowed immediately!
        r_p = await rt.submit_partial_speech("Ready three two", wait=True)
        assert r_p["status"] == "early_acted"
        assert "Reacting live mid-speech!" in replies

        # 2. Active `wait 2000` wakes immediately when live audio+screen update arrives
        t0 = time.perf_counter()
        task = asyncio.create_task(rt.submit_text("Start live observation", source="voice", wait=True))
        await asyncio.sleep(0.05)
        from skydive_agent.types import ScreenFrame
        rt.push_live_stream_update(
            speech="now go!",
            frame=ScreenFrame(jpeg_bytes=_jpeg(), width=320, height=180, seq=99),
            change_ratio=0.12,
        )
        res = await task
        dt = time.perf_counter() - t0
        assert res["status"] == "completed"
        assert dt < 0.8  # Woke immediately instead of sleeping full 2.0s!
        assert any("Live partial speech: now go!" in p and "Live screen changed" in p for p in llm.fast_prompts)
        assert "Saw live update!" in replies
        await rt.aclose()

    asyncio.run(_run())


def _color_jpeg(rgb: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 180), rgb).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def test_consecutive_waits_stay_in_fast_loop_without_false_cycle_reflect(tmp_path: Path) -> None:
    """Consecutive `wait` steps observing live motion must NOT trigger premature slow-reflect cycle interrupts."""

    class _MultiWaitLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 5.0
            self.fast_calls = 0
            self.reflect_calls = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.fast_calls += 1
            if self.fast_calls <= 3:
                yield "wait 50\n"
            elif self.fast_calls == 4:
                yield "click 120 80\n"
            else:
                yield 'done "reacted"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            self.reflect_calls += 1
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

        async def aclose(self) -> None:
            return None

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.fast_burst_max_steps = 12

    llm = _MultiWaitLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
    rt.update_frame(_color_jpeg((10, 20, 30)), 320, 180, label="init")

    res = asyncio.run(rt.submit_text("Watch the motion then click", source="voice", wait=True))
    assert res["status"] == "completed"
    assert llm.fast_calls == 5
    # Slow reflection runs ONLY ONCE at the end (after `done`), never mid-wait!
    assert llm.reflect_calls == 1


def test_slow_think_records_live_frames_and_attaches_freshest_frame_after_reflect(tmp_path: Path) -> None:
    """While slow thinking runs, live changing frames are archived continuously and the freshest frame
    is attached to the very next fast step so real-time games never act on stale pre-think frames."""
    from skydive_agent.types import ScreenFrame
    import json

    class _SlowThinkMotionLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 5.0
            self.fast_calls = 0
            self.reflect_calls = 0
            self.post_reflect_msg: dict[str, Any] | None = None
            self.reflect_started = asyncio.Event()

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.fast_calls += 1
            if self.fast_calls in (1, 2):
                yield "click 60 60\n"  # Repeated click triggers slow reflection
            else:
                self.post_reflect_msg = messages[-1]
                yield 'done "adapted to live frame"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            self.reflect_calls += 1
            self.reflect_started.set()
            if self.reflect_calls == 1:
                await asyncio.sleep(0.28)
                return LLMCallResult(
                    content='{"task_completed": false, "should_continue": true, "next_action_plan": "click 200 100"}'
                )
            return LLMCallResult(
                content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
            )

        async def aclose(self) -> None:
            return None

    async def _run() -> None:
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "runs")
        cfg.agent.dry_run = True
        cfg.agent.auto_capture_screen = False
        cfg.agent.think_frame_interval_ms = 80

        llm = _SlowThinkMotionLLM()
        rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
        rt.update_frame(_color_jpeg((15, 25, 35)), 320, 180, label="init")

        task = asyncio.create_task(rt.submit_text("Track the moving cup", source="voice", wait=True))
        await asyncio.wait_for(llm.reflect_started.wait(), timeout=2.0)

        # Simulate two distinct live screen updates arriving while slow thinking is in progress
        await asyncio.sleep(0.05)
        rt.push_live_stream_update(
            frame=ScreenFrame(jpeg_bytes=_color_jpeg((220, 40, 40)), width=320, height=180, seq=501),
            change_ratio=0.18,
        )
        await asyncio.sleep(0.12)
        rt.push_live_stream_update(
            frame=ScreenFrame(jpeg_bytes=_color_jpeg((40, 220, 40)), width=320, height=180, seq=502),
            change_ratio=0.22,
        )

        res = await task
        assert res["status"] == "completed"
        assert llm.post_reflect_msg is not None
        content = llm.post_reflect_msg["content"]
        # Post-reflect fast turn MUST attach the freshest live image + planning-update notice!
        assert isinstance(content, list)
        assert any(p.get("type") == "image_url" for p in content)
        txt = " ".join(p.get("text", "") for p in content if p.get("type") == "text")
        assert "Live screen updated while planning" in txt

        # Intermediate frames during thinking MUST be archived in history.txt for `recall_history`
        hist = rt.history.history_path.read_text(encoding="utf-8")
        assert "during_think" in hist
        await rt.aclose()

    asyncio.run(_run())


def test_fast_loop_attaches_chronological_motion_sequence_during_animation(tmp_path: Path) -> None:
    """When multiple distinct frames arrive during fast inference / wait, the next fast step receives
    up to 3 evenly sampled chronological frames (`t_early -> t_mid -> t_now`)."""
    from skydive_agent.types import ScreenFrame
    import json

    class _MotionBurstLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 5.0
            self.fast_calls = 0
            self.second_msg: dict[str, Any] | None = None

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.fast_calls += 1
            if self.fast_calls == 1:
                yield "wait 350\n"
                return
            self.second_msg = messages[-1]
            yield 'done "tracked"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=5.0,
            )

        async def aclose(self) -> None:
            return None

    async def _run() -> None:
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "runs")
        cfg.agent.dry_run = True
        cfg.agent.auto_capture_screen = False

        llm = _MotionBurstLLM()
        rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
        rt.update_frame(_color_jpeg((10, 10, 10)), 320, 180, label="init")

        task = asyncio.create_task(rt.submit_text("Observe animation", source="text", wait=True))
        await asyncio.sleep(0.03)
        for idx, rgb in enumerate([(200, 30, 30), (30, 200, 30), (30, 30, 200), (200, 200, 30)], start=1):
            rt.push_live_stream_update(
                frame=ScreenFrame(jpeg_bytes=_color_jpeg(rgb), width=320, height=180, seq=100 + idx),
                change_ratio=0.15,
            )
            await asyncio.sleep(0.02)

        res = await task
        assert res["status"] == "completed"
        assert llm.second_msg is not None
        parts = llm.second_msg["content"]
        assert isinstance(parts, list)
        imgs = [p for p in parts if p.get("type") == "image_url"]
        assert len(imgs) == 4  # All 4 chronological motion frames attached (up to max_frames=5)
        txt = " ".join(p.get("text", "") for p in parts if p.get("type") == "text")
        assert "Motion sequence attached (4 chronological frames:" in txt
        await rt.aclose()

    asyncio.run(_run())
