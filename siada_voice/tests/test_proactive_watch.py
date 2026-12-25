import asyncio
import copy
import io
import json
import time

from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


def _jpeg(w: int = 800, h: int = 500, color=(20, 30, 50)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def test_proactive_watch_noop_skips_reflector_and_preserves_100_percent_prefix_for_voice(tmp_path):
    calls: list[tuple[str, list[dict]]] = []

    class WatchNoopThenVoiceLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 3.0
            self.n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", copy.deepcopy(messages)))
            self.n += 1
            if self.n == 1:
                yield "noop\n"
            else:
                yield 'say "I saw the error in your previous screen."\n'
                yield 'done "answered"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", copy.deepcopy(messages)))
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

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(
            dry_run=True,
            proactive_screen_watch=True,
            watch_min_interval_s=0.05,
            watch_min_change_ratio=0.02,
            watch_post_action_cooldown_s=2.0,
        ),
    )
    cfg.context.runs_dir = str(tmp_path)
    llm = WatchNoopThenVoiceLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=HistoryStore(tmp_path, session_id="watch-noop"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "c1",
                "ts": 0.0,
                "data": {"client": "Skydive-Agent.app/0.2", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True},
            })
            ws.receive_json()
            ws.receive_json()

            # 1. Heartbeat (changed_rect=[]) & tiny 10x10 cursor blink (<2%) -> MUST NOT trigger fast model
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpeg())
            ws.send_json({"type": "media.frame.meta", "id": "m1", "ts": 0.1, "data": {"seq": 1, "width": 800, "height": 500, "display": 1, "scale": 2.0, "changed_rect": []}})
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.2, 2) + _jpeg())
            ws.send_json({"type": "media.frame.meta", "id": "m2", "ts": 0.2, "data": {"seq": 2, "width": 800, "height": 500, "display": 1, "scale": 2.0, "changed_rect": [10, 10, 10, 10]}})
            time.sleep(0.08)
            assert len(calls) == 0

            # 2. Meaningful 25% screen change -> triggers fast model, gets `noop`, skips slow reflector!
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.3, 3) + _jpeg(color=(60, 20, 20)))
            ws.send_json({"type": "media.frame.meta", "id": "m3", "ts": 0.3, "data": {"seq": 3, "width": 800, "height": 500, "display": 1, "scale": 2.0, "changed_rect": [0, 0, 400, 250]}})
            for _ in range(30):
                if len(calls) >= 1:
                    break
                time.sleep(0.02)
            time.sleep(0.08)
            assert [k for k, _ in calls] == ["fast"]  # Slow reflector was NOT called for `noop`!

            # 3. User now asks a question -> silent watch(noop) did NOT pollute rolling memory (Design 3),
            #    while the committed KV-cache prefix stays 100% byte-for-byte intact!
            assert rt.memory.stats()["kept_turns"] == 0
            ws.send_json({"type": "input.text.append", "id": "t1", "ts": 0.5, "data": {"text": "What error did I just see?"}})
            said = []
            for _ in range(25):
                ev = ws.receive_json()
                if ev["type"] == "say":
                    said.append(ev["data"]["text"])
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.6,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.6}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert said == ["I saw the error in your previous screen."]
            # Smart mode: pure `say` + `done` completes in fast mode without slow thinking!
            assert [k for k, _ in calls] == ["fast", "fast"]
            # Committed KV prefix before ephemeral watch(noop) is 100% preserved & zero noop bloat!
            assert calls[1][1][0] == calls[0][1][0]
            assert len(calls[1][1]) == 2


def test_proactive_watch_action_escalates_to_reflector_and_respects_cooldown_and_voice_bargein(tmp_path):
    calls: list[tuple[str, list[dict]]] = []

    class ProactiveActAndBargeInLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0
            self.watch_started = asyncio.Event()
            self.n = 0

        async def stream_fast_action(self, messages):
            calls.append(("fast", copy.deepcopy(messages)))
            self.n += 1
            if self.n == 1:
                # Proactive watch decides to pop up a message -> must escalate to slow reflector
                yield 'say "Build finished!"\n'
            elif self.n == 2:
                # Second proactive watch hangs mid-stream and gets interrupted by user voice/text!
                self.watch_started.set()
                await asyncio.sleep(5.0)
                yield "noop\n"
            else:
                yield 'say "Got your voice command"\n'
                yield 'done "ok"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append(("reflect", copy.deepcopy(messages)))
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                }),
                elapsed_ms=3.0,
            )

        async def aclose(self):
            return None

    async def _run():
        llm = ProactiveActAndBargeInLLM()
        cfg = AppConfig(
            vad=VADConfig(backend="energy"),
            agent=AgentConfig(
                dry_run=True,
                proactive_screen_watch=True,
                watch_min_interval_s=0.05,
                watch_post_action_cooldown_s=5.0,
            ),
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="watch-act"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_jpeg(), width=800, height=500, seq=seq),
        )
        # 1. Proactive watch emits `say` -> completes cleanly & sets last_action_finished_at cooldown!
        res1 = await rt.submit_screen_watch(ScreenFrame(jpeg_bytes=_jpeg(), width=800, height=500, seq=1), change_ratio=0.3, wait=True)
        assert res1["status"] == "completed"
        assert [k for k, _ in calls] == ["fast"]
        assert rt.last_action_finished_at > 0

        # 2. Mid-watch voice/text barge-in interrupts cleanly & preserves 100% KV-cache prefix!
        await rt.submit_screen_watch(ScreenFrame(jpeg_bytes=_jpeg(), width=800, height=500, seq=2), change_ratio=0.3, wait=False)
        await asyncio.wait_for(llm.watch_started.wait(), timeout=2.0)
        res3 = await rt.submit_text("actually open terminal", wait=True)
        assert res3["status"] == "completed"

        # calls: watch1_fast(committed) -> watch2_fast(ephemeral interrupted, dropped cleanly) -> user_fast
        assert [k for k, _ in calls] == ["fast", "fast", "fast"]
        # Both watch2 and user_fast share 100% of the committed prefix from watch1 (`[sys, watch1_user, watch1_reply]`)
        assert calls[1][1][: len(calls[0][1])] == calls[0][1]
        assert calls[2][1][: len(calls[0][1])] == calls[0][1]
        assert calls[2][1][:-1] == calls[1][1][:-1]
        await rt.aclose()

    asyncio.run(_run())


def test_local_diff_masks_floating_bar_and_always_reflect_skips_watch_say(tmp_path):
    from PIL import ImageDraw
    from skydive_agent.api.skydive_session import SkydiveAppSession

    # 1. Change strictly inside bottom-center Floating Bar zone must NOT self-trigger
    im1 = Image.new("RGB", (1470, 956), (24, 30, 42))
    b1 = io.BytesIO()
    im1.save(b1, format="JPEG", quality=70)
    g1, r1, _, _, ratio1 = SkydiveAppSession._estimate_frame_diff_rect(None, b1.getvalue())
    assert r1 == [0, 0, 0, 0] and ratio1 == 0.0

    im2 = im1.copy()
    d2 = ImageDraw.Draw(im2)
    d2.rectangle([450, 780, 1020, 930], fill=(240, 245, 255))
    b2 = io.BytesIO()
    im2.save(b2, format="JPEG", quality=70)
    g2, r2, _, _, ratio2 = SkydiveAppSession._estimate_frame_diff_rect(g1, b2.getvalue())
    assert r2 == [0, 0, 0, 0] and ratio2 == 0.0

    # 1b. Two tiny distant corner changes must produce <1% true_ratio (never a 70% false bounding-box ratio!)
    im_corners = im2.copy()
    dc = ImageDraw.Draw(im_corners)
    dc.rectangle([40, 50, 70, 80], fill=(250, 250, 250))
    dc.rectangle([1380, 860, 1410, 890], fill=(250, 250, 250))
    bc = io.BytesIO()
    im_corners.save(bc, format="JPEG", quality=70)
    _, _, _, _, corner_ratio = SkydiveAppSession._estimate_frame_diff_rect(g2, bc.getvalue())
    assert 0.0 < corner_ratio < 0.015

    # 2. Change in main content area MUST trigger changed_rect & substantial true_ratio
    im3 = im2.copy()
    d3 = ImageDraw.Draw(im3)
    d3.rectangle([200, 150, 900, 500], fill=(37, 99, 235))
    b3 = io.BytesIO()
    im3.save(b3, format="JPEG", quality=70)
    _, r3, fw, fh, ratio3 = SkydiveAppSession._estimate_frame_diff_rect(g2, b3.getvalue())
    assert fw == 1470 and fh == 956 and r3[2] > 500 and r3[3] > 250 and ratio3 > 0.12

    # 3. Even with reflect_mode="always", proactive_watch pure `say` finishes in fast mode without slow reflection
    calls: list[str] = []

    class WatchNarrateLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            calls.append("fast")
            yield 'say "画面切换到了蓝色视频窗口"\ndone "narrated"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            calls.append("reflect")
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=2.0)

        async def aclose(self):
            return None

    async def _check():
        cfg = AppConfig(agent=AgentConfig(dry_run=True, reflect_mode="always", proactive_screen_watch=True))
        rt = SkyDiveRuntime(
            cfg,
            llm=WatchNarrateLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="watch-always"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=b3.getvalue(), width=1470, height=956, seq=seq),
        )
        res = await rt.submit_screen_watch(ScreenFrame(jpeg_bytes=b3.getvalue(), width=1470, height=956, seq=1), change_ratio=0.25, wait=True)
        assert res["status"] == "completed"
        assert calls == ["fast"]
        await rt.aclose()

    asyncio.run(_check())


def test_idle_watch_backoff_prevents_noop_bloat_and_resets_on_user_input(tmp_path):
    """Repeated idle `watch -> noop` checks back off to zero-LLM silent HistoryStore archiving,
    and immediately reset to full cadence as soon as the user speaks or types."""
    calls: list[str] = []

    class NoopWatchLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            calls.append("fast")
            last = str(messages[-1].get("content", ""))
            if "请实时输出画面的变化" in last:
                yield 'say "好的，我会实时播报"\ndone "ok"\n'
            else:
                yield "noop\n"

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=2.0)

        async def aclose(self):
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(
            dry_run=True,
            proactive_screen_watch=True,
            watch_min_interval_s=0.01,
            watch_min_change_ratio=0.02,
            watch_post_action_cooldown_s=0.0,
        ),
    )
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=NoopWatchLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="watch-backoff"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "c1",
                "ts": 0.0,
                "data": {"client": "MiniSkydive/0.2", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True},
            })
            ws.receive_json()
            ws.receive_json()

            # Simulate 6 rapid 10% changes: first 3 fire LLM, then backoff suppresses 10% changes (<15% / <6s)
            for seq in range(1, 7):
                ws.send_bytes(MEDIA_HEADER.pack(1, seq * 0.05, seq) + _jpeg(color=(10 * seq, 20, 40)))
                ws.send_json({"type": "media.frame.meta", "id": f"m{seq}", "ts": seq * 0.05, "data": {"seq": seq, "width": 800, "height": 500, "display": 1, "scale": 2.0, "change_ratio": 0.10}})
                time.sleep(0.05)

            assert len(calls) == 3

            # User sends a message -> resets backoff counter back to 0 immediately!
            ws.send_json({"type": "input.text.append", "id": "t1", "ts": 1.0, "data": {"text": "请实时输出画面的变化"}})
            for _ in range(25):
                ev = ws.receive_json()
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 1.05,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 1.05}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            before = len(calls)
            ws.send_bytes(MEDIA_HEADER.pack(1, 1.2, 9) + _jpeg(color=(200, 40, 40)))
            ws.send_json({"type": "media.frame.meta", "id": "m9", "ts": 1.2, "data": {"seq": 9, "width": 800, "height": 500, "display": 1, "scale": 2.0, "change_ratio": 0.10}})
            for _ in range(30):
                if len(calls) > before:
                    break
                time.sleep(0.02)
            assert len(calls) > before


def test_idle_watch_noop_never_sticks_ui_label_on_action(tmp_path):
    """Background watch returning `noop` must NEVER flip the Floating Bar into Working/Action."""

    class OnlyNoopLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            yield "noop\n"

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=2.0)

        async def aclose(self):
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(
            dry_run=True,
            proactive_screen_watch=True,
            watch_min_interval_s=0.01,
            watch_min_change_ratio=0.02,
            watch_post_action_cooldown_s=0.0,
        ),
    )
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=OnlyNoopLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="label-state"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "c1",
                "ts": 0.0,
                "data": {"client": "MiniSkydive/0.2", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True},
            })
            ev1 = ws.receive_json()
            ev2 = ws.receive_json()
            assert ev1["type"] == "session.created"
            assert ev2["type"] == "computer.label.updated" and ev2["data"]["label"] == "Listening"

            # Trigger watch -> noop, then send single-Esc user stop, then live.stop:
            # NO `Working/Action` or `Paused` label may EVER be emitted!
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpeg(color=(180, 40, 40)))
            ws.send_json({"type": "media.frame.meta", "id": "m1", "ts": 0.1, "data": {"seq": 1, "width": 800, "height": 500, "display": 1, "scale": 2.0, "change_ratio": 0.30}})
            time.sleep(0.15)
            ws.send_json({"type": "computer.input.nack", "id": "n1", "ts": 0.3, "data": {"scope": "user"}})
            ws.send_json({"type": "live.stop", "id": "lstop", "ts": 0.35, "data": {}})
            seen_labels: list[tuple[str, str | None]] = []
            for _ in range(10):
                ev = ws.receive_json()
                if ev["type"] == "computer.label.updated":
                    seen_labels.append((ev["data"]["label"], ev["data"].get("detail")))
                    if ev["data"]["label"] == "Idle":
                        break
            assert seen_labels == [("Idle", None)], f"Unexpected label transitions during watch noop / user stop: {seen_labels}"


def test_runtime_exception_closes_active_task_and_resets_label_to_listening(tmp_path):
    """If the LLM stream raises an error mid-task, activeTask MUST close and label MUST return to Listening."""

    class FailingLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            raise RuntimeError("transient connection reset")
            yield ""  # pragma: no cover

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=2.0)

        async def aclose(self):
            return None

    cfg = AppConfig(vad=VADConfig(backend="energy"), agent=AgentConfig(dry_run=True, proactive_screen_watch=False))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=FailingLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="err-reset"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "c1",
                "ts": 0.0,
                "data": {"client": "MiniSkydive/0.2", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True},
            })
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["data"]["label"] == "Listening"
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpeg(color=(40, 80, 120)))
            ws.send_json({"type": "input.text.append", "id": "t1", "ts": 0.2, "data": {"text": "上。"}})

            task_states: list[str] = []
            labels: list[str] = []
            saw_error = False
            for _ in range(15):
                ev = ws.receive_json()
                if ev["type"] == "task.updated":
                    task_states.append(ev["data"]["state"])
                elif ev["type"] == "computer.label.updated":
                    labels.append(ev["data"]["label"])
                elif ev["type"] == "error":
                    saw_error = True
                if saw_error and task_states and task_states[-1] == "stopped" and labels and labels[-1] == "Listening":
                    break

            assert saw_error, "Expected error event"
            assert task_states and task_states[-1] == "stopped", f"Active task leaked after error: {task_states}"
            assert labels and labels[-1] == "Listening", f"Label stayed stuck after error: {labels}"


def test_early_partial_noop_never_triggers_working_action_or_stop_button(tmp_path):
    """Speculative partial speech returning `noop` must NEVER flip the Floating Bar to Working/Action."""

    class OnlyNoopLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            yield "noop\n"

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=2.0)

        async def aclose(self):
            return None

    cfg = AppConfig(vad=VADConfig(backend="energy"), agent=AgentConfig(dry_run=True, early_action_on_partial=True))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=OnlyNoopLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="early-noop-ui"))
    seen_events: list[str] = []

    async def _collect(ev):
        seen_events.append(ev.type)

    rt.on_event(_collect)
    import asyncio
    res = asyncio.run(rt.submit_partial_speech("让我们能玩来玩", wait=True))
    assert res["status"] == "early_noop"
    assert "task.started" not in seen_events, f"early_partial should not emit task.started: {seen_events}"


def test_single_esc_or_stop_prevents_watch_from_resurrecting_stopped_task(tmp_path):
    """After user stops a task via single-Esc / Stop button, screen changes must NOT trigger watch until next user input."""
    watch_calls: list[str] = []

    class TrackingLLM:
        last_usage = {}
        last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            last_txt = str(messages[-1]["content"])
            if "proactive_screen_change" in last_txt:
                watch_calls.append(last_txt)
            yield 'wait 2000\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}', elapsed_ms=2.0)

        async def aclose(self):
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(
            dry_run=True,
            proactive_screen_watch=True,
            watch_min_interval_s=0.01,
            watch_min_change_ratio=0.02,
            watch_post_action_cooldown_s=0.0,
        ),
    )
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=TrackingLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="esc-no-resurrect"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({"type": "session.create", "id": "c1", "ts": 0.0, "data": {"client": "MiniSkydive/1.0", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True}})
            ws.receive_json(); ws.receive_json()
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpeg(color=(40, 40, 40)))
            ws.send_json({"type": "input.text.append", "id": "t1", "ts": 0.2, "data": {"text": "播放周杰伦的歌"}})
            time.sleep(0.08)
            # Single-Esc / Stop button (scope="user")
            ws.send_json({"type": "computer.input.nack", "id": "n1", "ts": 0.3, "data": {"scope": "user"}})
            time.sleep(0.1)
            # Now user switches windows / closes browser (big 70% screen change) -> watch MUST NOT fire!
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.5, 2) + _jpeg(color=(220, 220, 220)))
            ws.send_json({"type": "media.frame.meta", "id": "m2", "ts": 0.5, "data": {"seq": 2, "width": 800, "height": 500, "display": 1, "scale": 2.0, "change_ratio": 0.72}})
            time.sleep(0.25)
            assert len(watch_calls) == 0, f"Watch resurrected task after user Stop/Esc: {watch_calls}"
