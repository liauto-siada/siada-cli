import asyncio
import copy
import json

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, ContextConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.memory import SharedKVCacheMemory32K
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


class PrefixRecordingLLM:
    """Records the exact `messages` list on every fast and slow call to verify 100% prefix reuse."""

    def __init__(self):
        self.calls: list[tuple[str, list[dict]]] = []
        self.last_usage = {}
        self.last_ttft_ms = 5.0
        self._fast_i = 0
        self._ref_i = 0

    async def stream_fast_action(self, messages):
        self.calls.append(("fast", copy.deepcopy(messages)))
        self._fast_i += 1
        self.last_usage = {"prompt_tokens": 1000 * self._fast_i}
        yield 'click 240 175\ntype "hello"\ndone "typed"\n' if self._fast_i == 1 else 'press return\ndone "submitted"\n'

    async def reflect_low_thinking(self, messages) -> LLMCallResult:
        self.calls.append(("reflect", copy.deepcopy(messages)))
        self._ref_i += 1
        if self._ref_i == 1:
            body = json.dumps({
                "task_completed": False,
                "should_continue": True,
                "next_action_plan": "Press return to submit search",
                "reason": "Typed query, need to press return",
                "confidence": 0.91,
            })
        else:
            body = json.dumps({
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "Search submitted and results visible",
                "confidence": 0.97,
            })
        return LLMCallResult(content=body, reasoning_content="low-think check", elapsed_ms=10.0, usage={"prompt_tokens": 1500 * self._ref_i})

    async def aclose(self):
        return None


def test_fast_and_slow_calls_achieve_100_percent_kv_cache_prefix_match_and_persist_history(tmp_path):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    llm = PrefixRecordingLLM()
    history = HistoryStore(tmp_path, session_id="prefix-test")

    def frame_provider(seq: int) -> ScreenFrame:
        return ScreenFrame(jpeg_bytes=f"fake-jpeg-{seq}".encode(), width=896, height=560, seq=seq)

    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=history, frame_provider=frame_provider)
    res = asyncio.run(rt.submit_text("search hello", wait=True))

    assert res["status"] == "completed"
    assert len(llm.calls) == 4  # fast1 -> reflect1 -> fast2 -> reflect2
    assert [kind for kind, _ in llm.calls] == ["fast", "reflect", "fast", "reflect"]

    # Every call N must contain call N-1's EXACT message prefix byte-for-byte + assistant reply!
    for i in range(1, len(llm.calls)):
        prev_msgs = llm.calls[i - 1][1]
        curr_msgs = llm.calls[i][1]
        assert curr_msgs[: len(prev_msgs)] == prev_msgs, f"Prefix diverged between call {i-1} and {i}"
        assert curr_msgs[len(prev_msgs)]["role"] == "assistant"
        assert curr_msgs[-1]["role"] == "user"
        # Strict role alternation: system, user, assistant, user, assistant, ...
        roles = [m["role"] for m in curr_msgs]
        assert roles[0] == "system"
        assert all(roles[k] == ("user" if k % 2 == 1 else "assistant") for k in range(1, len(roles)))

    assert rt.memory.prefix_epoch == 0  # Zero cache invalidations during this run
    assert rt.memory.stats()["initial_frame_pinned"] is True

    # Verify history.txt and timestamped frame files were persisted on disk
    hist_text = history.history_path.read_text(encoding="utf-8")
    assert "[SCREENSHOT:initial]" in hist_text
    assert "[SCREENSHOT:after_step_1]" in hist_text
    assert "[FAST_ACTION step=1" in hist_text
    assert "[LOW_THINK_REFLECT step=1" in hist_text
    assert len(list(history.frames_dir.glob("*.jpg"))) >= 3


def test_short_window_10_screenshots_zero_eviction_100_percent_prefix_hit():
    """Proves pure window-size management guarantees 100% KV-cache prefix hit across
    10+ multimodal turns inside 32K (never prematurely stripping images at step 4)."""
    mem = SharedKVCacheMemory32K("Immutable system prompt", ContextConfig(max_tokens=32768, reserve_output_tokens=2048))
    init_frame = ScreenFrame(jpeg_bytes=b"init", width=896, height=582, seq=1)
    mem.append_user("Initial goal", frame=init_frame, pinned=True)
    mem.append_assistant("click 100 100")

    prev = mem.messages()
    for i in range(2, 12):
        f = ScreenFrame(jpeg_bytes=f"f{i}".encode(), width=896, height=582, seq=i)
        evicted = mem.append_user(f"Step {i} post-action frame", frame=f)
        assert evicted is False
        curr = mem.messages()
        assert curr[: len(prev)] == prev, f"Short-window prefix broke at step {i}"
        mem.append_assistant(f"click {i} {i}")
        prev = mem.messages()

    stats = mem.stats()
    assert stats["prefix_epoch"] == 0
    assert stats["evicted_turns"] == 0
    assert stats["attached_images"] == 11
    assert stats["initial_frame_pinned"] is True


def test_hysteresis_block_rollover_with_compaction_summary_and_background_prefill(tmp_path):
    # 1. Default window is 128K, auto-clamped cleanly if server advertises 32K
    mem_128k = SharedKVCacheMemory32K("Immutable system prompt", ContextConfig())
    assert mem_128k.effective_max_tokens == 131072
    assert mem_128k.set_server_max_model_len(32768) == 32768

    # 2. Small budget rollover keeps Message 0 (system) + compaction summary + recent fast/slow tail
    mem = SharedKVCacheMemory32K(
        "Immutable system prompt",
        ContextConfig(
            max_tokens=4096,
            reserve_output_tokens=512,
            evict_high_ratio=0.85,
            rollover_idle_ratio=0.80,
            evict_target_ratio=0.50,
            pin_prefix_tokens=0,
            keep_initial_frame=False,
            compact_evicted_summary=True,
            image_token_estimate=512,
        ),
    )
    for i in range(1, 18):
        f = ScreenFrame(jpeg_bytes=f"f{i}".encode(), width=640, height=480, seq=i)
        mem.append_user(f"Step {i} unique_fact_{i} " + ("detail " * 25), frame=f)
        mem.append_assistant(f"click {i} {i}")

    msgs = mem.messages()
    roles = [m["role"] for m in msgs]
    assert roles[0] == "system"
    assert msgs[0]["content"] == "Immutable system prompt"
    assert all(roles[k] == ("user" if k % 2 == 1 else "assistant") for k in range(1, len(roles)))
    stats = mem.stats()
    assert stats["has_compaction_summary"] is True
    assert stats["evicted_turns"] > 0
    assert stats["needs_prefill"] is True
    assert stats["estimated_tokens"] <= stats["input_budget"]

    # 3. Verify background warm re-prefill triggers automatically after model output finishes!
    prefill_calls = []

    class PrefillTrackingLLM(PrefixRecordingLLM):
        async def detect_max_model_len(self):
            return 131072

        async def prefill_cache(self, messages):
            prefill_calls.append(copy.deepcopy(messages))
            return 12.5

    async def _run():
        cfg = AppConfig(
            vad=VADConfig(backend="energy"),
            context=ContextConfig(
                max_tokens=4096,
                reserve_output_tokens=512,
                evict_high_ratio=0.90,
                rollover_idle_ratio=0.25,  # Trigger idle rollover right after task finishes
                evict_target_ratio=0.15,
                prefill_on_rollover=True,
            ),
        )
        llm = PrefillTrackingLLM()
        hist = HistoryStore(tmp_path, session_id="prefill-test")
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,
            asr=MockASR(),
            history=hist,
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=f"img-{seq}".encode(), width=896, height=560, seq=seq),
        )
        res = await rt.submit_text("search hello", wait=True)
        assert res["status"] == "completed"
        if rt._prefill_task is not None:
            await rt._prefill_task
        assert len(prefill_calls) == 1
        assert prefill_calls[0][0]["role"] == "system"
        assert rt.memory.stats()["prefill_count"] == 1
        assert rt.memory.stats()["needs_prefill"] is False
        assert "search hello" in hist.search("search hello")
        await rt.aclose()

    asyncio.run(_run())


def test_interrupt_during_fast_or_slow_preserves_100_percent_kv_cache_prefix(tmp_path):
    calls: list[tuple[str, list[dict]]] = []

    class SlowReflectInterruptLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0
            self.reflect_started = asyncio.Event()
            self.n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", copy.deepcopy(messages)))
            self.n += 1
            yield 'click 100 200\ndone "clicked"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", copy.deepcopy(messages)))
            if self.n == 1:
                self.reflect_started.set()
                await asyncio.sleep(5.0)  # Will be interrupted by new user command!
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "Completed new task",
                    "reply": "Done",
                    "confidence": 0.99,
                }),
                elapsed_ms=4.0,
            )

        async def aclose(self):
            return None

    async def _run():
        llm = SlowReflectInterruptLLM()
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="interrupt-test"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=f"f{seq}".encode(), width=800, height=500, seq=seq),
        )
        await rt.submit_text("first task", wait=False)
        await asyncio.wait_for(llm.reflect_started.wait(), timeout=2.0)
        # Barge-in while slow reflector is mid-inference!
        res2 = await rt.submit_text("second urgent task", wait=True)
        assert res2["status"] == "completed"

        # Verify 100% prefix match across ALL 4 calls (fast1 -> reflect1[cancelled] -> fast2 -> reflect2)!
        assert [k for k, _ in calls] == ["fast", "reflect", "fast", "reflect"]
        for i in range(1, len(calls)):
            prev_m, curr_m = calls[i - 1][1], calls[i][1]
            assert curr_m[: len(prev_m)] == prev_m, f"Prefix broke after interrupt between call {i-1} and {i}"
        # Verify interrupted reflect committed valid 3-key JSON
        interrupted_reply = calls[2][1][len(calls[1][1])]
        assert interrupted_reply["role"] == "assistant"
        assert json.loads(interrupted_reply["content"]) == {
            "task_completed": False,
            "should_continue": False,
            "next_action_plan": "interrupted by user",
        }
        await rt.aclose()

    asyncio.run(_run())


def test_interrupt_during_fast_stream_commits_partial_actions_and_preserves_prefix(tmp_path):
    calls: list[tuple[str, list[dict]]] = []

    class SlowFastStreamLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0
            self.first_line_emitted = asyncio.Event()
            self.n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", copy.deepcopy(messages)))
            self.n += 1
            if self.n == 1:
                yield 'open_app "Safari"\n'
                await asyncio.sleep(0.03)
                self.first_line_emitted.set()
                await asyncio.sleep(5.0)  # Interrupted mid-stream before line 2!
                yield 'click 500 500\n'
            else:
                yield 'say "Switched to new command"\n'
                yield 'done "switched"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", copy.deepcopy(messages)))
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "Switched cleanly",
                    "reply": "",
                    "confidence": 0.99,
                }),
                elapsed_ms=3.0,
            )

        async def aclose(self):
            return None

    async def _run():
        llm = SlowFastStreamLLM()
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="fast-interrupt-test"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=f"f{seq}".encode(), width=800, height=500, seq=seq),
        )
        await rt.submit_text("open safari and browse", wait=False)
        await asyncio.wait_for(llm.first_line_emitted.wait(), timeout=2.0)
        res2 = await rt.submit_text("actually stop and just reply", wait=True)
        assert res2["status"] == "completed"

        # calls: fast1 (interrupted after open_app) -> fast2 (say + done completes cleanly with 0 slow calls!)
        assert [k for k, _ in calls] == ["fast", "fast"]
        assert calls[1][1][: len(calls[0][1])] == calls[0][1]
        # Verify the partial executed line was faithfully committed into the assistant turn!
        committed = calls[1][1][len(calls[0][1])]
        assert committed["role"] == "assistant"
        assert 'open_app "Safari"' in committed["content"]
        assert "# interrupted by user" in committed["content"]
        await rt.aclose()

    asyncio.run(_run())


def test_fast_closed_loop_runs_multiple_steps_before_single_slow_reflect(tmp_path):
    """Fast model should receive post-action screenshots and loop until it emits `done`/stops,
    calling the slow reflector ONLY ONCE at the end while preserving 100% KV-cache prefix."""
    calls: list[tuple[str, list[dict]]] = []

    class ClosedLoopLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 3.0
            self.n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", copy.deepcopy(messages)))
            self.n += 1
            if self.n == 1:
                yield "click 200 300\n"
            elif self.n == 2:
                yield 'type "Sun Yanzi"\npress return\n'
            else:
                yield 'done "opened and searched"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", copy.deepcopy(messages)))
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                }),
                elapsed_ms=5.0,
            )

        async def aclose(self):
            return None

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.fast_burst_max_steps = 6
    rt = SkyDiveRuntime(
        cfg,
        llm=ClosedLoopLLM(),
        asr=MockASR(),
        history=HistoryStore(tmp_path, session_id="fast-closed-loop"),
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=f"frame-{seq}".encode(), width=896, height=582, seq=seq),
    )
    res = asyncio.run(rt.submit_text("search Sun Yanzi", wait=True))

    assert res["status"] == "completed"
    # Fast ran 3 consecutive closed-loop GUI steps (fast -> screenshot -> fast -> screenshot -> fast done),
    # then Slow Planner/Verifier ALWAYS runs ONCE at the end of GUI tasks to verify quality & completeness!
    assert [k for k, _ in calls] == ["fast", "fast", "fast", "reflect"]
    for i in range(1, len(calls)):
        prev_m, curr_m = calls[i - 1][1], calls[i][1]
        assert curr_m[: len(prev_m)] == prev_m, f"Prefix broke between call {i-1} and {i}"
    asyncio.run(rt.aclose())

    # Now verify slow reflector escalates on a 2-step oscillation loop (A -> B -> A -> B) AND carries active_plan!
    calls2: list[tuple[str, list[dict]]] = []

    class StuckFastLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0
            self.n = 0

        async def stream_fast_action(self, messages):
            calls2.append(("fast", copy.deepcopy(messages)))
            self.n += 1
            if self.n <= 4:
                yield "click 200 300\n" if self.n % 2 == 1 else "hotkey cmd+z\n"
            elif self.n == 5:
                yield "click 400 500\n"
            else:
                yield 'done "switched strategy and finished"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls2.append(("reflect", copy.deepcopy(messages)))
            if len([k for k, _ in calls2 if k == "reflect"]) == 1:
                return LLMCallResult(
                    content=json.dumps({
                        "task_completed": False,
                        "should_continue": True,
                        "next_action_plan": "1. Click Insert at (400, 500). 2. Pick Shape and draw.",
                    }),
                    elapsed_ms=4.0,
                )
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                }),
                elapsed_ms=4.0,
            )

        async def aclose(self):
            return None

    cfg2 = AppConfig(vad=VADConfig(backend="energy"))
    cfg2.agent.fast_burst_max_steps = 6
    rt2 = SkyDiveRuntime(
        cfg2,
        llm=StuckFastLLM(),
        asr=MockASR(),
        history=HistoryStore(tmp_path, session_id="fast-escalate"),
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=f"f-{seq}".encode(), width=896, height=582, seq=seq),
    )
    res2 = asyncio.run(rt2.submit_text("draw a flower", wait=True))
    assert res2["status"] == "completed"
    # 4 steps form A->B->A->B oscillation -> reflect1 -> fast5 (click 400 500) -> fast6 (sees active_plan + emits done) -> reflect2!
    assert [k for k, _ in calls2] == ["fast", "fast", "fast", "fast", "reflect", "fast", "fast", "reflect"]
    # Verify fast6 STILL received `Active plan from planner:` from reflect1!
    fast6_user = calls2[6][1][-1]["content"]
    fast6_text = fast6_user if isinstance(fast6_user, str) else " ".join(p.get("text", "") for p in fast6_user if isinstance(p, dict))
    assert "Active plan from planner:" in fast6_text and "Pick Shape and draw" in fast6_text
    for i in range(1, len(calls2)):
        assert calls2[i][1][: len(calls2[i - 1][1])] == calls2[i - 1][1]
    asyncio.run(rt2.aclose())
