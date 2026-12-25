"""Offline races at the transcript, model and executor boundaries."""
import asyncio
from io import BytesIO
import json
import os
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from skydive_agent import voice_timing
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession
from skydive_agent.audio.vad import VADEvent
from skydive_agent.config import AppConfig
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame


def screenshot(seq):
    image = Image.new("RGB", (64, 64), "white")
    image.paste("black", (seq, 0, seq + 8, 8))
    buf = BytesIO()
    image.save(buf, "JPEG")
    return ScreenFrame(buf.getvalue(), 64, 64, seq=seq)


GOOGLE = 'open_url "https://www.google.com"'
DSML_GOOGLE = (
    '<｜｜DSML｜｜ invoke name="open_url">\n'
    '<｜｜DSML｜｜ parameter name="url">https://www.google.com</｜｜DSML｜｜ parameter>\n'
    '</｜｜DSML｜｜ invoke>'
)


class Barrier:
    last_usage = {}
    last_ttft_ms = None

    def __init__(self, stage):
        self.stage = stage
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.deciding = asyncio.Event()
        self.allow = asyncio.Event()
        self.actions = []
        self.prompts = []
        self.intent_prompts = []
        self.responses = []
        self.verifications = 0

    async def gate(self, stage):
        if self.stage == stage and not self.blocked.is_set():
            self.blocked.set()
            await self.release.wait()

    async def stream_fast_action(self, messages):
        prompt = str(messages[-1]["content"])
        if "[MODE: INTENT]" in prompt:
            self.intent_prompts.append(prompt)
            self.deciding.set()
            await self.allow.wait()
            for chunk in self.responses.pop(0):
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk
            return
        self.prompts.append(prompt)
        if len(self.prompts) == 1:
            await self.gate("fast")
            if self.stage == "browser":
                yield 'say "Chrome 已打开"\n'
            if self.stage == "action":
                yield "click 1 2\npress enter\nclick 4 5\n"
            elif self.stage == "slow":
                yield 'type "北京"\n'
            elif self.stage == "wait":
                yield "wait 2500\n"
            elif self.stage == "submit":
                await self.gate("submit")
                yield "press enter\n"
            yield 'done "first"\n'
        else:
            if "日历" in prompt and 'open_app "Calendar"' not in self.actions:
                yield 'open_app "Calendar"\n'
            yield 'done "next"\n'

    async def execute(self, cmd, frame):
        self.actions.append(cmd.raw)
        await self.gate("action")
        return ActionResult(command=cmd)

    async def reflect_low_thinking(self, messages):
        self.verifications += 1
        try:
            await self.gate("slow")
            plan = ""
        except asyncio.CancelledError:
            # Simulate a provider returning a stale reply despite cancellation.
            plan = 'say "stale reply"'
        return LLMCallResult(
            content=json.dumps(dict(task_completed=True, should_continue=False,
                                    next_action_plan=plan, confidence=1, reason="verified")),
            usage={}, reasoning_content="", elapsed_ms=1,
        )


def make_session(path, stage):
    cfg = AppConfig()
    cfg.vad.backend = "energy"
    cfg.asr.mode = "mock"
    cfg.context.runs_dir = path
    cfg.context.persistent_desktop_memory = False
    cfg.agent.intent_enabled = True
    cfg.agent.allow_slow_bash = False
    fake = Barrier(stage)
    base = SkyDiveRuntime(cfg, llm=fake)
    session = SkydiveAppSession(AsyncMock(), base)
    session._frame_ready.set()
    rt = session.runtime
    rt.executor = fake
    rt._frame_provider = None
    rt._fresh_frame_provider = None
    rt._capture_post_action_frame = AsyncMock(return_value=(None, True))

    def observe(event):
        if stage == "wait" and event.type == "action.emit" and event.data["verb"] == "wait":
            fake.blocked.set()

    rt.on_event(observe)
    return session, fake


async def until(predicate):
    while not predicate():
        await asyncio.sleep(0)


@pytest.mark.parametrize("case,command,goal,reason", [
    ("H01", 'click 2 3\ndone "ok"', "点击", "basis_match"),
    ("H02", GOOGLE, "打开谷歌搜索", "independent_action"),
    ("H02", DSML_GOOGLE, "打开谷歌搜索", "independent_action"),
    ("H03", 'open_app "Google Chrome"\nclick 2 3', "打开 Chrome", "independent_action"),
    *[("H04", cmd, "打开谷歌搜索", "screen_dependent") for cmd in (
        "click 3 4", 'type "a"', "press enter", 'open_url "https://www.google.com/a"',
        'open_url "https://www.google.com?q=a"', 'open_url "https://a@www.google.com"',
        'open_url "ftp://www.google.com"', 'open_url "https://www.google.com:9000"',
        'open_url "https://www.google.com.example.org"', 'open_app "Safari"',
    )],
    *[("H04", GOOGLE, goal, "screen_dependent") for goal in (
        "打开它", "打开第一个结果", "别打开谷歌搜索，打开日历", "如果可以打开谷歌搜索", "打开谷歌搜索和百度",
    )],
    *[("H05", GOOGLE, "打开谷歌搜索", reason) for reason in (
        "action_changed", "goal_changed", "target_changed", "inflight", "unknown_result",
    )],
    ("H07", "click 1 2\n" + GOOGLE, "打开谷歌搜索", "screen_dependent"),
    ("H07", "unknown\n" + GOOGLE, "打开谷歌搜索", "parse_empty"),
    ("H08", "", "打开谷歌搜索", "parse_empty"),
    ("H08", DSML_GOOGLE.rsplit("\n", 1)[0], "打开谷歌搜索", "parse_empty"),
    ("H08", GOOGLE, "打开谷歌搜索", "missing_frame"),
    ("H08", "partial", "打开谷歌搜索", "timeout"),
    ("H08", GOOGLE, "打开谷歌搜索", "stream_disconnected"),
    ("H08", "oversized", "打开谷歌搜索", "size_limit"),
])
def test_handoff(tmp_path, monkeypatch, case, command, goal, reason):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        intent = rt.intent
        rt.cfg.agent.fast_burst_max_steps = 1
        marks = []
        monkeypatch.setattr(voice_timing, "mark", lambda stage, **kw: marks.append((stage, kw)))
        await session._handle_final_transcript("原任务", 1)
        await fake.blocked.wait()
        rt._latest_frame = screenshot(1)
        if reason == "inflight":
            intent.inflight = "click 3 4"
        if reason == "unknown_result":
            intent.unknown_result = True
            intent.no_replay.add("press enter")
        lock = asyncio.Lock()
        events = []
        original = fake.execute

        async def execute(cmd, frame):
            events.append(cmd.verb)
            return await original(cmd, frame)

        async def response(messages):
            async with lock:
                if "[MODE: INTENT]" not in str(messages[-1]):
                    events.append("fallback")
                    fake.prompts.append(str(messages[-1]))
                    yield 'done "fresh"\n'
                    return
                try:
                    if reason == "action_changed":
                        intent.action_id += 1
                    if reason == "goal_changed":
                        intent.add("补充要求")
                    if reason == "target_changed":
                        rt.cfg.agent.adb_serial = "another-device"
                    intent.inflight = ""
                    if case != "H01":
                        rt._latest_frame = None if reason == "missing_frame" else screenshot(2)
                    if reason == "timeout":
                        intent.timeout = .01
                    if reason == "size_limit":
                        yield "INTERRUPT\n" + "x" * 65537
                    elif reason == "stream_disconnected":
                        yield "INTERRUPT\n" + command
                        raise ConnectionError
                    elif reason == "timeout":
                        yield "INTERRUPT\n"
                        await asyncio.Event().wait()
                    elif command == DSML_GOOGLE:
                        yield "INTERRUPT\n" + command[:7]
                        yield command[7:]
                    else:
                        yield "INTERRUPT\n" + command + "\n"
                finally:
                    events.append("closed")

        fake.stream_fast_action = response
        fake.execute = execute
        try:
            await session._handle_final_transcript(goal, 1)
            await until(lambda: rt.is_idle)
            assert events.count("closed") == 1 and not lock.locked()
            assert (("handoff_reused" if case in ("H01", "H02", "H03") else "handoff_stale"), reason) in [
                (stage, kw.get("reason")) for stage, kw in marks
            ]
            if case == "H01":
                assert fake.actions == ["click 2 3", 'done "ok"']
                assert "fallback" not in events
            elif case in ("H02", "H03"):
                assert fake.actions == [GOOGLE if case == "H02" else 'open_app "Google Chrome"']
                assert events == ["closed", "open_url" if case == "H02" else "open_app"]
                assert fake.verifications == 1
                rt._capture_post_action_frame.assert_awaited_once()
            else:
                assert events == ["closed", "fallback", "done"]
                assert fake.actions == ['done "fresh"']
                if reason == "goal_changed":
                    assert all(text in fake.prompts[-1] for text in (goal, "补充要求"))
                if reason == "unknown_result":
                    assert "press enter" in intent.no_replay
        finally:
            await rt.aclose()

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("stage", ["before_queue", "after_queue"])
@pytest.mark.parametrize("stop", [True, False])
def test_h06_cancel(tmp_path, stage, stop):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        await session._handle_final_transcript("原任务", 1)
        await fake.blocked.wait()
        rt._latest_frame = screenshot(1)
        held = asyncio.Event()
        closed = []

        async def pause():
            held.set()
            await asyncio.Event().wait()

        async def response(messages):
            assert "[MODE: INTENT]" in str(messages[-1])
            if rt.intent.execution_epoch:
                yield 'INTERRUPT\ndone "latest"\n'
                return
            rt._latest_frame = screenshot(2)
            try:
                yield "INTERRUPT\n" + GOOGLE + "\n"
            finally:
                closed.append(True)
                if stage == "before_queue":
                    await pause()

        emit = rt._emit

        async def intercept(kind, **kw):
            if stage == "after_queue" and kind == "action.emit" and kw["verb"] == "open_url":
                await pause()
            await emit(kind, **kw)

        rt._emit = intercept
        fake.stream_fast_action = response
        try:
            await session._handle_final_transcript("打开谷歌搜索", 1)
            await held.wait()
            if stop:
                await session._handle_global_esc(False)
            else:
                await session._handle_final_transcript("新任务", 1)
            await until(lambda: rt.is_idle)
            assert closed == [True]
            assert fake.actions == ([] if stop else ['done "latest"'])
            assert len(fake.prompts) == 1
        finally:
            await rt.aclose()
    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("change", ["frame", "append", "display", "action"])
def test_h05_send_lock(tmp_path, change):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        await session._handle_final_transcript("原任务", 1)
        await fake.blocked.wait()
        rt._latest_frame = screenshot(1)
        fake.responses = [["INTERRUPT\nclick 3 4\n"]]
        waiting = asyncio.Event()
        original = fake.execute

        async def execute(cmd, frame):
            if cmd.verb == "click":
                await session._send_lock.acquire()
                waiting.set()
                await session.emit("computer.commands", cmds=[])
            return await original(cmd, frame)

        fake.execute = execute
        try:
            await session._handle_final_transcript("点一下", 1)
            fake.allow.set()
            await waiting.wait()
            if change == "frame":
                session.latest_app_frame = screenshot(2)
            elif change == "append":
                rt.intent.add("还有一个要求")
            elif change == "action":
                rt.intent.action_id += 1
            else:
                session.display_id = 999
            session._send_lock.release()
            await until(lambda: rt.is_idle)
            assert fake.actions == ['done "next"'] and len(fake.prompts) == 2
            assert all(json.loads(call.args[0])["type"] != "computer.commands"
                       for call in session.ws.send_text.call_args_list)
            if change == "append":
                assert "还有一个要求" in fake.prompts[-1]
        finally:
            await rt.aclose()
    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("repeat", [False, True])
def test_h09_disconnect_after_dispatch(tmp_path, lost, repeat):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        await session._handle_final_transcript("原任务", 1)
        await fake.blocked.wait()
        rt._latest_frame = screenshot(1)
        sent, disconnected, ack = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def response(messages):
            if "[MODE: INTENT]" not in str(messages[-1]):
                assert ack.is_set()
                if repeat:
                    yield 'open_url "https://www.google.com/"\n'
                yield 'done "verified"\n'
                return
            yield "INTERRUPT\n" + GOOGLE + "\nclick 3 4\n"
            await sent.wait()
            disconnected.set()
            raise ConnectionError

        async def execute(cmd, frame):
            fake.actions.append(cmd.raw)
            sent.set()
            await ack.wait()
            return ActionResult(command=cmd, ok=not lost, error="no acknowledgement" if lost else None)

        fake.stream_fast_action = response
        fake.execute = execute
        try:
            await session._handle_final_transcript("打开谷歌搜索", 1)
            await disconnected.wait()
            assert rt.intent.inflight == GOOGLE
            ack.set()
            await until(lambda: rt.is_idle)
            assert fake.actions == ([GOOGLE] if repeat else [GOOGLE, 'done "verified"'])
            assert GOOGLE in rt.intent.no_replay
            rt._capture_post_action_frame.assert_awaited_once()
            assert rt.intent.unknown_result == lost
            assert ("no acknowledgement" if lost else "ok") in rt.intent.progress[0]
        finally:
            await rt.aclose()
    asyncio.run(asyncio.wait_for(run(), 3))


def test_h10_latest_owner(tmp_path):
    async def run():
        session, fake = make_session(tmp_path, "slow")
        rt = session.runtime
        final = session._handle_final_transcript
        await final("原任务", 1)
        await fake.blocked.wait()
        rt._latest_frame = screenshot(1)
        fake.responses = [
            ["INTERRUPT\nclick 5 5\n"], ["INTERRUPT\nclick 6 6\n"],
            ["APPEND\nclick 7 7\n"], ["IGNORE\nclick 8 8\n"],
        ]
        try:
            for goal in ("第一次", "第二次", "附加要求", "背景音"):
                await final(goal, 1)
            fake.allow.set()
            await until(lambda: rt.is_idle)
            assert rt.intent.execution_epoch == 2
            assert list(rt.intent.goals.values()) == ["第二次", "附加要求"]
            assert rt.intent.completed_revision == rt.intent.goal_revision
            assert fake.actions == ['type "北京"', 'done "first"', 'done "next"']
            assert "stale reply" not in str(rt.memory.messages())
            assert rt.intent.handoff is None
        finally:
            await rt.aclose()
    asyncio.run(asyncio.wait_for(run(), 3))


def test_concurrent_desktops_do_not_share_history(tmp_path):
    async def run():
        cfg = AppConfig()
        cfg.vad.backend = "energy"
        cfg.asr.mode = "mock"
        cfg.context.runs_dir = tmp_path
        cfg.agent.intent_enabled = True
        base = SkyDiveRuntime(cfg, llm=Barrier("fast"))
        first = SkydiveAppSession(AsyncMock(), base).runtime
        first.history.log_user_input("first private request", source="voice")
        second = SkydiveAppSession(AsyncMock(), base).runtime
        second.history.log_user_input("second private request", source="voice")
        assert first.history.frames_dir != second.history.frames_dir
        assert "first private request" not in second.history.build_startup_digest()
        assert "second private request" not in first.history.build_startup_digest()
        await first.aclose()
        await second.aclose()
        await base.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("stage", ["fast", "slow"])
def test_asr_while_model_blocked(tmp_path, streaming, stage):
    async def run():
        session, fake = make_session(tmp_path, stage)
        rt = session.runtime
        await session._handle_final_transcript("北京", 1)
        await fake.blocked.wait()
        rt.vad = Mock(in_speech=False)
        rt.vad.feed.return_value = [
            VADEvent("speech_start", bytes(80), 10),
            VADEvent("speech_end", bytes(640), 20),
        ]
        rt.asr = Mock(supports_streaming=streaming)
        rt.asr.name = "mock"
        rt.asr.transcribe = AsyncMock(return_value=Mock(text="上海", elapsed_ms=2))
        sent = asyncio.Event()

        async def events():
            await sent.wait()
            yield "上海", True, 2

        stream = AsyncMock()
        stream.events = events
        stream.finish = AsyncMock(side_effect=sent.set)
        rt.asr.open_stream = AsyncMock(return_value=stream)
        fake.responses = [["APPEND\n上海"]]
        fake.allow.set()
        try:
            await session.handle_binary(MEDIA_HEADER.pack(2, 1, 1) + bytes(960))
            await rt.intent.ready.wait()
            assert rt.intent.goal_revision == 2 and not fake.release.is_set()
            assert rt._resume_event.is_set()
            fake.release.set()
            await until(lambda: rt.is_idle)
            assert "上海" in fake.prompts[-1]
        finally:
            await rt.aclose()

    async def bounded():
        async with asyncio.timeout(3):
            await run()

    asyncio.run(bounded())


@pytest.mark.parametrize("case,stage", [
    ("N03", "fast"), ("N04", "fast"), ("A02", "action"), ("A03", "wait"),
    ("A04", "slow"), ("A05", "fast"), ("A06", "fast"), ("A07", "fast"), ("A08", "fast"),
    ("I02", "action"), ("I03", "slow"), ("I04", "submit"), ("I05", "fast"),
    ("I06", "action"), ("S01", "fast"), ("stop", "fast"), ("shutdown", "fast"),
    ("revoke", "fast"), ("S02", "fast"), ("empty_header", "fast"), ("timeout", "fast"),
    ("S03", "fast"), ("S05", "fast"), ("S06", "fast"), ("S07", "fast"),
])
def test_race(case, stage, tmp_path):
    async def run():
        for repeat in range(int(os.getenv("VOICE_RACES", "1"))):
            async with asyncio.timeout(3):
                await exercise(case, stage, tmp_path / str(repeat), repeat)
    asyncio.run(run())


async def exercise(case, stage, path, repeat):
    session, fake = make_session(path, stage)
    rt = session.runtime
    scheduler = rt.intent
    final = session._handle_final_transcript
    await final("查北京天气", 1)
    await fake.blocked.wait()
    for _ in range(repeat % 4):
        await asyncio.sleep(0)
    try:
        if case in {"N03", "N04"}:
            session.runtime.vad = Mock(in_speech=True)
            session._voice_id = scheduler.reserve()
            await session._handle_partial_transcript("打开微信", 1, session._utterance_gen)
            fake.responses = [["IGNORE\npress enter"]]
            await final("我下楼了" if case == "N03" else "嗯嗯嗯", 1, session._voice_id)
            fake.allow.set()
            await scheduler.ready.wait()
            assert fake.deciding.is_set() == (case == "N03")
            assert not rt._live_stream_notes
        elif case.startswith("A"):
            fake.responses = [["APP", "END"]]
            first = scheduler.reserve()
            if case == "A06":
                second = scheduler.reserve()
                fake.responses.append(["APPEND\n杭州"])
                await final("杭州", 1, second)
            await final("上海明天，别查今天的", 1, first)
            await final("上海明天，别查今天的", 1, first)
            await fake.deciding.wait()
            if case == "A05":
                fake.release.set()
                await asyncio.sleep(0)
                assert not rt.is_idle
            fake.allow.set()
            await scheduler.ready.wait()
            if case == "A07":
                for n in range(12):
                    rt.push_live_stream_update(speech=f"update {n}")
            assert scheduler.execution_epoch == 0
            assert scheduler.goal_revision == (3 if case == "A06" else 2)
        elif case.startswith("I") or case == "S03":
            rt._latest_frame = screenshot(1)
            fake.responses = [["INT", "ERRUPT\n", 'open_app "Calendar"\n']]
            if case == "I06":
                fake.responses = [["INTERRUPT\nclick 42 42\n"]]
            if case == "S03":
                fake.responses[0].append(ConnectionError())
            if case == "I05":
                fake.responses.append(['INTERRUPT\nopen_app "Calculator"\ndone "done"\n'])
            await final("改开日历", 1)
            if case == "I05":
                await final("改开计算器", 1)
            await fake.deciding.wait()
            if case == "I04":
                fake.release.set()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert not fake.actions
            fake.allow.set()
            await until(lambda: scheduler.execution_epoch >= 1)
        elif case in {"S01", "stop", "shutdown", "revoke", "S06"}:
            await final("上海", 1)
            await fake.deciding.wait()
            late = scheduler.reserve()
            if case == "stop":
                await final("停止。", 1)
            elif case == "shutdown":
                await rt.aclose()
            elif case == "revoke":
                session.mode = "drive"
                await session.handle_json('{"type":"client.state","data":{"drive_consent":false}}')
            else:
                await session._handle_global_esc(False)
            fake.allow.set()
            await final("上海", 1, late)
            assert rt.is_idle and not fake.actions
            if case == "S06":
                await final("新任务", 1)
                await final("上海", 1, late)
                await until(lambda: rt.is_idle)
                assert "新任务" in fake.prompts[-1] and "上海" not in fake.prompts[-1]
            return
        elif case in {"S02", "empty_header", "timeout"}:
            fake.responses = [[" APPEND\npress enter" if case == "S02" else ""]]
            scheduler.timeout = .01
            await final("上海", 1)
            if case != "timeout":
                fake.allow.set()
            await scheduler.ready.wait()
            assert any(json.loads(call.args[0])["type"] == "error" for call in session.ws.send_text.call_args_list)
        elif case == "S05":
            other, peer = make_session(path / "other", "fast")
            await other._handle_final_transcript("杭州", 1)
            await peer.blocked.wait()
            peer.responses, fake.responses = [["APPEND\n广州"]], [["APPEND\n上海"]]
            peer.allow.set()
            fake.allow.set()
            await asyncio.gather(final("上海", 1), other._handle_final_transcript("广州", 1))
            await asyncio.gather(scheduler.ready.wait(), other.runtime.intent.ready.wait())
            assert "广州" not in scheduler.summary() and "上海" not in other.runtime.intent.summary()
            await other.runtime.aclose()
            assert scheduler.running
        elif case == "S07":
            fake.release.set()
            await until(lambda: rt.is_idle)
            await final("新任务", 1)
        fake.release.set()
        await until(lambda: rt.is_idle)
        assert not scheduler.pending
        assert "stale reply" not in str(rt.memory.messages())
        assert "我下楼" not in str(rt.memory.messages())
        if case.startswith("A"):
            assert "上海明天，别查今天的" in fake.prompts[-1]
            if case == "A06":
                assert fake.prompts[-1].index("上海") < fake.prompts[-1].index("杭州")
            assert scheduler.completed_revision == scheduler.goal_revision
        elif case.startswith("I") or case == "S03":
            assert scheduler.execution_epoch == (2 if case == "I05" else 1)
            name = "Calculator" if case == "I05" else "Calendar"
            assert fake.actions.count(f'open_app "{name}"') == 1
            assert "press enter" not in fake.actions and "click 4 5" not in fake.actions
            assert "click 42 42" not in fake.actions
        elif case == "S07":
            assert len(fake.prompts) == 2 and not fake.deciding.is_set()
        elif case != "S05":
            assert fake.actions == ['done "first"']
    finally:
        fake.allow.set()
        fake.release.set()
        await rt.aclose()


def test_partial_during_watch_preserves_final(tmp_path):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        rt._state = "watching"
        rt._active_task = asyncio.create_task(asyncio.Event().wait())
        try:
            number = rt.intent.reserve()
            result = await rt.submit_partial_speech("帮我查询北京天气")
            assert result["status"] == "skipped"
            assert number in rt.intent.pending
            await session._handle_final_transcript("帮我查询北京天气", 1, number)
            await asyncio.wait_for(fake.blocked.wait(), 1)
            assert "北京天气" in fake.prompts[0]
        finally:
            await rt.stop_current()

    asyncio.run(run())


def test_slow_intent_response_preserves_append(tmp_path):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        try:
            await session._handle_final_transcript("查北京天气", 1)
            await fake.blocked.wait()
            fake.responses = [["APPEND\n查询上海天气"]]
            await session._handle_final_transcript("上海也查一下", 1)
            await fake.deciding.wait()
            asyncio.get_running_loop().call_later(5.2, fake.allow.set)
            await asyncio.wait_for(rt.intent.ready.wait(), 7)
            assert "上海" in rt.intent.summary()
        finally:
            await rt.stop_current()

    asyncio.run(run())


@pytest.mark.parametrize("response", [
    ["APPEND"], ["APP", "END\r\n"], ["APPEND\n\npress enter\n"], ["APPEND\n", "不同的目标"],
])
def test_browser_reply_and_append_during_pending_intent(tmp_path, response):
    async def run():
        session, fake = make_session(tmp_path, "fast")
        rt = session.runtime
        try:
            await session._handle_final_transcript("打开浏览器", 1)
            await fake.blocked.wait()
            fake.stage = "browser"
            fake.responses = [response]
            session._voice_id = rt.intent.reserve()
            rt.vad = Mock(in_speech=True)
            for partial in ["最早片段", "搜索", "搜索语言", "搜索语言模型"]:
                await session._handle_partial_transcript(partial, 1, session._utterance_gen)
            rt.vad.in_speech = False
            await session._handle_final_transcript("搜索语言模型的论文", 1, session._voice_id)
            await fake.deciding.wait()
            assert "最早片段" not in fake.intent_prompts[0]
            assert "搜索语言模型" in fake.intent_prompts[0]
            fake.release.set()
            await until(lambda: bool(fake.actions))
            assert fake.actions == ['say "Chrome 已打开"']
            assert rt.intent.pending
            fake.allow.set()
            await until(lambda: rt.is_idle)
            assert rt.intent.execution_epoch == 0
            assert list(rt.intent.goals.values()) == ["打开浏览器", "搜索语言模型的论文"]
            assert "搜索语言模型的论文" in fake.prompts[-1]
            assert "press enter" not in fake.actions
        finally:
            fake.allow.set()
            fake.release.set()
            await rt.aclose()

    asyncio.run(asyncio.wait_for(run(), 3))
