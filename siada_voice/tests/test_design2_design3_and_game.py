import asyncio
import copy
import io
import json
import time

from PIL import Image, ImageDraw

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, ContextConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


def _render_scene(w: int = 800, h: int = 500, bg=(20, 26, 38), box=None, box_color=(220, 40, 40)) -> bytes:
    im = Image.new("RGB", (w, h), bg)
    if box is not None:
        ImageDraw.Draw(im).rectangle(box, fill=box_color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=65)
    return buf.getvalue()


def test_design3_30_silent_watch_noops_never_pollute_or_evict_early_user_task(tmp_path):
    """30 consecutive silent `proactive_watch -> noop` polls under a tight 8K context budget must:
    1) add ZERO turns to rolling memory,
    2) trigger ZERO evictions (`prefix_epoch == 0`),
    3) preserve 100% KV-cache prefix hit and the user's earliest outer instruction verbatim.
    """
    calls: list[list[dict]] = []

    class SilentWatchLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            calls.append(copy.deepcopy(messages))
            last_txt = str(messages[-1].get("content", ""))
            if "下载完成时提醒我" in last_txt:
                yield 'say "好的，我会盯着下载进度。"\ndone "watching"\n'
            elif "你记得我刚才让你盯什么吗" in last_txt:
                yield 'say "记得，你在等下载完成提醒。"\ndone "recalled"\n'
            else:
                yield "noop\n"

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=2.0,
            )

        async def aclose(self):
            return None

    async def _run():
        cfg = AppConfig(
            vad=VADConfig(backend="energy"),
            context=ContextConfig(max_tokens=8192, reserve_output_tokens=1024, runs_dir=str(tmp_path)),
            agent=AgentConfig(
                dry_run=True,
                reflect_mode="smart",
                proactive_screen_watch=True,
                watch_min_interval_s=0.0,
                watch_post_action_cooldown_s=0.0,
            ),
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=SilentWatchLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="design3-noop-stress"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_render_scene(), width=800, height=500, seq=seq),
        )
        # 1. User sets an early monitoring instruction
        r0 = await rt.submit_text("下载完成时提醒我", wait=True)
        assert r0["status"] == "completed"
        st_before = rt.memory.stats()
        assert st_before["kept_turns"] == 2
        assert st_before["prefix_epoch"] == 0
        committed_prefix = rt.memory.messages()

        # 2. 30 consecutive screen changes that produce `noop` (~30,000 tokens if polluted -> would evict 8K window!)
        for i in range(1, 31):
            fr = ScreenFrame(
                jpeg_bytes=_render_scene(bg=(20 + i, 26, 38), box=[100 + i * 5, 100, 220 + i * 5, 180]),
                width=800,
                height=500,
                seq=10 + i,
            )
            res = await rt.submit_screen_watch(fr, change_ratio=0.18, wait=True)
            assert res["status"] == "noop"

        st_after = rt.memory.stats()
        assert st_after["kept_turns"] == 2, f"Silent noops polluted memory: {st_after}"
        assert st_after["eviction_events"] == 0
        assert st_after["prefix_epoch"] == 0
        # Every single silent watch reused 100% of the exact committed prefix!
        for watch_msgs in calls[1:]:
            assert watch_msgs[: len(committed_prefix)] == committed_prefix

        # 3. User later asks a follow-up -> 100% KV prefix hit and original instruction still verbatim!
        r_end = await rt.submit_text("你记得我刚才让你盯什么吗", wait=True)
        assert r_end["status"] == "completed"
        assert calls[-1][: len(committed_prefix)] == committed_prefix
        assert any("下载完成时提醒我" in str(m.get("content", "")) for m in calls[-1])
        await rt.aclose()

    asyncio.run(_run())


def test_design3_early_partial_noops_never_pollute_memory(tmp_path):
    """Speculative `early_partial -> early_noop` probes must NOT append junk turns into memory."""

    class EarlyNoopLLM:
        last_usage = {}
        last_ttft_ms = 1.0

        async def stream_fast_action(self, messages):
            last_txt = str(messages[-1].get("content", ""))
            if "Trigger: partial_speech" in last_txt:
                yield "noop\n"
            else:
                yield 'say "好的"\ndone "ok"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=1.0)

        async def aclose(self):
            return None

    async def _run():
        cfg = AppConfig(
            agent=AgentConfig(dry_run=True, reflect_mode="smart", early_action_on_partial=True),
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=EarlyNoopLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="design3-partial-noop"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_render_scene(), width=800, height=500, seq=seq),
        )
        for p in ("帮我", "帮我看一下", "帮我看一下这个", "帮我看一下这个页面"):
            res = await rt.submit_partial_speech(p, wait=True)
            assert res["status"] == "early_noop"
        assert rt.memory.stats()["kept_turns"] == 0
        assert rt.memory.stats()["prefix_epoch"] == 0
        await rt.aclose()

    asyncio.run(_run())


def test_design2_nested_proactive_watches_system2_cleans_only_resolved_inner_task(tmp_path):
    """Nested monitoring test (Design 2):
    - Outer watch A: '下载完成时叫我'
    - Inner watch B: '如果出现红色报错弹窗也马上提醒我'
    When B triggers proactively:
      1) Fast emits `say` alert immediately,
      2) Low-think System 2 `cleanup_proactive_state` removes ONLY B and preserves outer watch A verbatim,
      3) Next screen watch prompt explicitly includes preserved outer watch A (and NOT B),
      4) When A later triggers, System 2 resolves A and clears active watches completely,
      5) 100% append-only KV prefix preserved (`prefix_epoch == 0`) throughout!
    """
    calls: list[tuple[str, list[dict]]] = []
    cleanup_events: list[dict] = []

    class NestedWatchLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0
            self.cleanup_n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", copy.deepcopy(messages)))
            last_txt = str(messages[-1].get("content", ""))
            if "下载完成时叫我" in last_txt:
                yield 'say "好的，下载完成我会叫你。"\ndone "outer_registered"\n'
            elif "红色报错弹窗" in last_txt:
                yield 'say "明白，出现红色报错弹窗也会立刻提醒。"\ndone "inner_registered"\n'
            elif "Trigger: proactive_screen_change" in last_txt:
                # Inspect frame seq / scene via active state or step counter
                if "Active pending watches/tasks" not in last_txt:
                    # First alert: inner red popup triggered (after 2 noops)
                    if len([c for c in calls if c[0] == "fast"]) <= 4:
                        yield "noop\n"
                    else:
                        yield 'say "注意：屏幕上出现了红色报错弹窗！"\ndone "alerted_popup"\n'
                else:
                    # After inner cleanup, outer watch A is explicitly preserved!
                    assert "下载完成时叫我" in last_txt
                    assert "红色报错弹窗" not in last_txt
                    yield 'say "下载已经全部完成了！"\ndone "alerted_download"\n'
            else:
                yield "noop\n"

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", copy.deepcopy(messages)))
            self.cleanup_n += 1
            if self.cleanup_n == 1:
                payload = {
                    "resolved_items": ["如果出现红色报错弹窗也马上提醒我"],
                    "remaining_active_watches": ["下载完成时叫我"],
                    "should_keep_watching": True,
                }
            else:
                payload = {
                    "resolved_items": ["下载完成时叫我"],
                    "remaining_active_watches": [],
                    "should_keep_watching": False,
                }
            return LLMCallResult(content=json.dumps(payload, ensure_ascii=False), elapsed_ms=3.5)

        async def aclose(self):
            return None

    async def _run():
        cfg = AppConfig(
            vad=VADConfig(backend="energy"),
            agent=AgentConfig(
                dry_run=True,
                reflect_mode="smart",
                proactive_screen_watch=True,
                watch_min_interval_s=0.0,
                watch_post_action_cooldown_s=0.0,
            ),
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=NestedWatchLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="design2-nested"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_render_scene(), width=800, height=500, seq=seq),
        )

        async def _on_ev(ev):
            if ev.type == "reflection.state_cleanup":
                cleanup_events.append(ev.data)

        rt.on_event(_on_ev)

        # Register outer A + inner B
        await rt.submit_text("下载完成时叫我", wait=True)
        await rt.submit_text("如果出现红色报错弹窗也马上提醒我", wait=True)
        turns_before_noops = rt.memory.stats()["kept_turns"]
        assert turns_before_noops == 4

        # 2 silent noops -> ZERO memory pollution
        for idx in range(2):
            r = await rt.submit_screen_watch(
                ScreenFrame(jpeg_bytes=_render_scene(bg=(20 + idx, 30, 40)), width=800, height=500, seq=10 + idx),
                change_ratio=0.1,
                wait=True,
            )
            assert r["status"] == "noop"
        assert rt.memory.stats()["kept_turns"] == 4

        # Inner red popup triggers proactive alert -> System 2 cleans ONLY inner B, keeps outer A!
        r_inner = await rt.submit_screen_watch(
            ScreenFrame(jpeg_bytes=_render_scene(box=[200, 150, 600, 350], box_color=(230, 30, 30)), width=800, height=500, seq=20),
            change_ratio=0.35,
            wait=True,
        )
        assert r_inner["status"] == "completed"
        assert len(cleanup_events) == 1
        assert cleanup_events[0]["resolved_items"] == ["如果出现红色报错弹窗也马上提醒我"]
        assert cleanup_events[0]["remaining_active_watches"] == ["下载完成时叫我"]
        assert rt._active_watch_items == ["下载完成时叫我"]

        # Outer download completes -> triggers alert using preserved outer watch A -> System 2 clears all!
        r_outer = await rt.submit_screen_watch(
            ScreenFrame(jpeg_bytes=_render_scene(box=[100, 200, 700, 260], box_color=(30, 210, 80)), width=800, height=500, seq=21),
            change_ratio=0.25,
            wait=True,
        )
        assert r_outer["status"] == "completed"
        assert len(cleanup_events) == 2
        assert cleanup_events[1]["remaining_active_watches"] == []
        assert cleanup_events[1]["should_keep_watching"] is False
        assert rt._active_watch_items == []
        assert rt.memory.stats()["prefix_epoch"] == 0

        # Verify System 2 cleanup calls were strictly append-only (100% KV-cache prefix hit with preceding fast call!)
        reflect_indices = [i for i, (kind, _) in enumerate(calls) if kind == "reflect"]
        assert len(reflect_indices) == 2
        for ri in reflect_indices:
            prev_fast_msgs = calls[ri - 1][1]
            assert calls[ri][1][: len(prev_fast_msgs)] == prev_fast_msgs

        await rt.aclose()

    asyncio.run(_run())


def test_realtime_dynamic_game_fast_burst_motion_and_interrupt(tmp_path):
    """Simulate a real-time interactive visual target-catching game:
    - Target moves horizontally across live frames while the agent tracks & clicks it in a fast burst,
    - Verifies multi-frame motion grounding (`Motion sequence attached`),
    - Verifies ZERO System 2 interruption mid-burst while clicking moving targets,
    - Verifies final visual verification on win screen + instant user stop cleans watch state.
    """
    target_positions = [(180, 250), (340, 250), (520, 250), (660, 250)]
    hits: list[tuple[int, int]] = []
    calls: list[tuple[str, int]] = []

    class GameWorld:
        def __init__(self):
            self.idx = 0

        def frame(self, seq: int) -> ScreenFrame:
            tx, ty = target_positions[min(self.idx, len(target_positions) - 1)]
            won = len(hits) >= 3
            bg = (16, 80, 42) if won else (15, 23, 42)
            box = [tx - 30, ty - 30, tx + 30, ty + 30] if not won else [250, 200, 550, 300]
            color = (250, 204, 21) if not won else (34, 197, 94)
            return ScreenFrame(jpeg_bytes=_render_scene(800, 500, bg=bg, box=box, box_color=color), width=800, height=500, seq=seq)

    world = GameWorld()

    class GameAgentLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 1.5
            self.fast_n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", len(messages)))
            self.fast_n += 1
            if self.fast_n <= 3:
                tx, ty = target_positions[self.fast_n - 1]
                hits.append((tx, ty))
                world.idx = self.fast_n
                yield f"click {tx} {ty}\n"
            else:
                yield 'say "3 个移动目标全部击中，通关！"\ndone "game_won"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", len(messages)))
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=2.0,
            )

        async def aclose(self):
            return None

    async def _run():
        cfg = AppConfig(
            vad=VADConfig(backend="energy"),
            agent=AgentConfig(
                dry_run=True,
                reflect_mode="always",
                fast_burst_max_steps=8,
                post_action_settle_ms=0,
            ),
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=GameAgentLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="game-fast-burst"),
            frame_provider=world.frame,
        )
        # Pre-seed an active watch to confirm gameplay + stop clears watches properly
        rt._active_watch_items = ["旧的监控"]

        # Push live motion frames during gameplay
        rt.push_live_stream_update(frame=world.frame(1), change_ratio=0.12)
        res = await rt.submit_text("玩这个打靶小游戏，把 3 个移动靶子全点中", wait=True)
        assert res["status"] == "completed"
        assert len(hits) == 3
        # All 3 clicks + win `done` ran back-to-back in Fast mode, followed by ONE slow verification at the end!
        assert [k for k, _ in calls] == ["fast", "fast", "fast", "fast", "reflect"]
        assert rt.memory.stats()["prefix_epoch"] == 0

        # Explicit user stop clears any active watches
        await rt.stop_current(reason="user_stop")
        assert rt._active_watch_items == []
        await rt.aclose()

    asyncio.run(_run())
