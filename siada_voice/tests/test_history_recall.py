"""Tests for structured memory (`events.jsonl`), interval recall (time & turn/seq ranges + screenshots),
and slow-model controlled bash execution (`run_bash`)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator

from PIL import Image

from skydive_agent.actions.bash_tool import parse_bash_directive, run_safe_bash
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.context.history_store import HistoryStore, parse_recall_directive
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _jpeg(color: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_parse_recall_and_bash_directives() -> None:
    r1 = parse_recall_directive("recall_history 08:25:00 08:26:30")
    assert r1 and r1["start"] == "08:25:00" and r1["end"] == "08:26:30" and r1["range_kind"] is None

    r2 = parse_recall_directive('recall_history 08:25-08:27 "arxiv"')
    assert r2 and r2["start"] == "08:25" and r2["end"] == "08:27" and r2["keyword"] == "arxiv"

    r3 = parse_recall_directive("recall_history 2026-12-16 08:25:00 2026-12-16 08:26:30")
    assert r3 and r3["start"] == "2026-12-16 08:25:00" and r3["end"] == "2026-12-16 08:26:30"

    r4 = parse_recall_directive("recall_history last 5m")
    assert r4 and r4["last_seconds"] == 300.0

    r5 = parse_recall_directive("recall_history turns 2-5")
    assert r5 and r5["range_kind"] == "entries" and r5["range_start"] == 2 and r5["range_end"] == 5

    r6 = parse_recall_directive("recall_history seq 3..7")
    assert r6 and r6["range_kind"] == "seq" and r6["range_start"] == 3 and r6["range_end"] == 7

    assert parse_recall_directive("click 400 300") is None

    assert parse_bash_directive("run_bash ls -la frames/") == "ls -la frames/"
    assert parse_bash_directive('bash "grep arxiv history.txt"') == "grep arxiv history.txt"
    assert parse_bash_directive("click 100 200") is None


def test_history_store_events_jsonl_and_time_or_index_range_recall(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "runs", session_id="s_recall_test")

    t1 = datetime(2026, 12, 16, 8, 25, 10).timestamp()
    t2 = datetime(2026, 12, 16, 8, 25, 25).timestamp()
    t3 = datetime(2026, 12, 16, 8, 25, 45).timestamp()
    t4 = datetime(2026, 12, 16, 8, 28, 0).timestamp()

    store.log_user_input("Open arxiv paper", source="voice", ts=t1)
    store.save_frame(ScreenFrame(jpeg_bytes=_jpeg((200, 40, 40)), width=320, height=180, seq=1, ts=t1), label="initial")
    store._append_line("[2026-12-16 08:25:20.100] [FAST_ACTION step=1 ttft=280.0ms]")
    store._append_line('  - [2026-12-16 08:25:20.200] open_url "https://arxiv.org/abs/2609.19969" -> OK (120.0ms)')
    store.save_frame(ScreenFrame(jpeg_bytes=_jpeg((40, 200, 40)), width=320, height=180, seq=2, ts=t2), label="after_step_1")
    store._append_line("[2026-12-16 08:25:40.000] [FAST_ACTION step=2 ttft=260.0ms]")
    store._append_line("  - [2026-12-16 08:25:40.100] click 1266 256 -> OK (45.0ms)")
    store.save_frame(ScreenFrame(jpeg_bytes=_jpeg((40, 40, 200)), width=320, height=180, seq=3, ts=t3), label="after_step_2")

    # Outside the 08:25:00..08:26:00 window
    store.log_user_input("Open Calculator", source="voice", ts=t4)
    store.save_frame(ScreenFrame(jpeg_bytes=_jpeg((200, 200, 40)), width=320, height=180, seq=4, ts=t4), label="later")

    # Structured events.jsonl written alongside history.txt
    assert store.events_path.is_file()
    jsonl_rows = [json.loads(ln) for ln in store.events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r["kind"] == "user_input" and "arxiv" in r["text"] for r in jsonl_rows)
    assert any(r["kind"] == "screenshot" and r["seq"] == 3 for r in jsonl_rows)

    # Session index advertises entry count + recent goals
    idx = store.session_index()
    assert "entries=1.." in idx and "Open arxiv paper" in idx

    # Time-window recall returns BOTH actions AND sampled screenshots
    res = store.recall_window("08:25:00", "08:26:00", max_images=2)
    assert res.total_matched_frames == 3
    assert [f.seq for f in res.frames] == [1, 3]
    joined = "\n".join(res.lines)
    assert "Open arxiv paper" in joined
    assert 'open_url "https://arxiv.org/abs/2609.19969"' in joined
    assert "Open Calculator" not in joined

    # Entry/turn-range recall (`entries 1..3`)
    res_entries = store.recall_window(range_kind="entries", range_start=1, range_end=3, max_images=4)
    assert "Open arxiv paper" in "\n".join(res_entries.lines)
    assert "Open Calculator" not in "\n".join(res_entries.lines)
    assert [f.seq for f in res_entries.frames] == [1]

    # Frame seq-range recall (`seq 2..3`)
    res_seq = store.recall_window(range_kind="seq", range_start=2, range_end=3, max_images=4)
    assert [f.seq for f in res_seq.frames] == [2, 3]
    assert "click 1266 256" in "\n".join(res_seq.lines)


def test_run_safe_bash_blocks_dangerous_commands(tmp_path: Path) -> None:
    blocked = asyncio.run(run_safe_bash("rm -rf /", cwd=tmp_path))
    assert blocked.blocked is True and blocked.exit_code == -1

    ok = asyncio.run(run_safe_bash("echo hello_skydive", cwd=tmp_path))
    assert ok.blocked is False and ok.exit_code == 0 and "hello_skydive" in ok.stdout

    # Multi-line heredoc directive must be preserved verbatim (not truncated to line 1)
    heredoc_plan = "run_bash cat <<'EOF' > sample.py\ndef add(a, b):\n    return a + b\nEOF"
    parsed_cmd = parse_bash_directive(heredoc_plan)
    assert parsed_cmd is not None and "return a + b" in parsed_cmd and parsed_cmd.endswith("EOF")
    hd = asyncio.run(run_safe_bash(parsed_cmd, cwd=tmp_path))
    assert hd.exit_code == 0 and "return a + b" in (tmp_path / "sample.py").read_text(encoding="utf-8")


class _RecallAndBashSlowLLM:
    """Mock LLM: slow model calls `recall_history`, then `run_bash` on `events.jsonl`, then finishes."""

    def __init__(self) -> None:
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 12.0
        self.fast_calls = 0
        self.reflect_calls: list[list[dict[str, Any]]] = []

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_calls += 1
        if self.fast_calls == 1:
            yield "click 100 100\n"
        else:
            yield 'done "verified from recalled history and bash"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls.append(list(messages))
        n = len(self.reflect_calls)
        if n == 1:
            return LLMCallResult(
                content='{"task_completed": false, "should_continue": true, "next_action_plan": "recall_history last 10m"}'
            )
        if n == 2:
            return LLMCallResult(
                content='{"task_completed": false, "should_continue": true, "next_action_plan": "run_bash wc -l history.txt events.jsonl"}'
            )
        return LLMCallResult(
            content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
        )

    async def aclose(self) -> None:
        return None


def test_slow_model_end_to_end_recall_and_bash_preserves_kv_prefix(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.reflect_mode = "always"
    cfg.agent.allow_slow_bash = True

    store = HistoryStore(cfg.context.runs_dir, session_id="s_e2e_recall_bash")
    t_old = datetime.now().timestamp() - 120.0
    store.log_user_input("Earlier experiment spreadsheet", source="voice", ts=t_old)
    store.save_frame(ScreenFrame(jpeg_bytes=_jpeg((120, 80, 220)), width=320, height=180, seq=90, ts=t_old), label="earlier")
    store.log_actions(
        1,
        'open_app "Numbers"',
        [ActionResult(command=ActionCommand(raw='open_app "Numbers"', verb="open_app", args={"app": "Numbers"}), ok=True)],
    )

    llm = _RecallAndBashSlowLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=store)
    rt.update_frame(_jpeg((30, 30, 30)), 320, 180, label="current")

    events: list[str] = []
    rt.on_event(lambda ev: events.append(ev.type))

    res = asyncio.run(rt.submit_text("Verify earlier actions, screenshots, and log line count", source="text", wait=True))
    assert res["status"] == "completed"
    assert "history.recalled" in events
    assert "bash.result" in events
    assert len(llm.reflect_calls) == 3

    # Strict 100% Append-Only KV prefix preservation across ALL 3 slow-model turns!
    m1, m2, m3 = llm.reflect_calls
    assert m2[: len(m1)] == m1
    assert m3[: len(m2)] == m2

    # Turn 2 received BOTH recalled action text AND recalled screenshot image_url
    recalled_user_msg = m2[-1]
    assert isinstance(recalled_user_msg["content"], list)
    text_parts = [p["text"] for p in recalled_user_msg["content"] if p.get("type") == "text"]
    img_parts = [p for p in recalled_user_msg["content"] if p.get("type") == "image_url"]
    assert any("Earlier experiment spreadsheet" in tp and 'open_app "Numbers"' in tp for tp in text_parts)
    assert len(img_parts) >= 1

    # Turn 3 received the actual bash stdout from running inside the session directory!
    bash_user_msg = m3[-1]
    assert "[BASH TOOL RESULT]" in str(bash_user_msg["content"])
    assert "history.txt" in str(bash_user_msg["content"])
    assert "events.jsonl" in str(bash_user_msg["content"])
    assert "exit_code=0" in str(bash_user_msg["content"])


def test_fast_escalate_hands_project_inspection_directly_to_slow_bash(tmp_path: Path) -> None:
    """When fast model emits `escalate` (no GUI clicks), `reflect_mode=smart` MUST invoke slow bash."""
    (tmp_path / "demo_file.py").write_text("class DemoWidget:\n    pass\n", encoding="utf-8")

    class _EscalateLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 10.0
            self.fast_n = 0
            self.slow_n = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.fast_n += 1
            if self.fast_n == 1:
                yield 'escalate "inspect local project files via bash"\n'
            else:
                yield 'say "Found DemoWidget in demo_file.py"\ndone "answered"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            self.slow_n += 1
            if self.slow_n == 1:
                return LLMCallResult(
                    content=json.dumps({
                        "task_completed": False,
                        "should_continue": True,
                        "next_action_plan": f"run_bash ls {tmp_path}",
                    })
                )
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": False,
                    "should_continue": True,
                    "next_action_plan": 'say "Found DemoWidget in demo_file.py" and done',
                })
            )

        async def aclose(self) -> None:
            return None

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.reflect_mode = "smart"
    cfg.agent.allow_slow_bash = True

    llm = _EscalateLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
    events: list[tuple[str, dict[str, Any]]] = []
    rt.on_event(lambda ev: events.append((ev.type, ev.data)))

    res = asyncio.run(rt.submit_text("Check what files are in the project directory", source="text", wait=True))
    assert res["status"] == "completed"
    assert llm.slow_n == 2  # slow ran bash + returned plan; step 2 pure say skipped extra slow reflect!
    assert any(t == "bash.result" and d["exit_code"] == 0 for t, d in events)
    assert any(t == "assistant.reply" and "DemoWidget" in d["text"] for t, d in events)


def test_slow_task_completed_with_say_plan_still_delivers_reply_and_noop_triggers_slow(tmp_path: Path) -> None:
    """1) Fast `noop` on a real user task must still invoke slow verifier;
    2) If slow sets `task_completed=true` with `say "..."` in `next_action_plan`, the reply is delivered."""

    class _NoopThenSlowSayLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 8.0
            self.slow_n = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            yield "noop\n"

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            self.slow_n += 1
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": 'say "Your earliest request was opening the browser."',
                })
            )

        async def aclose(self) -> None:
            return None

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.reflect_mode = "smart"

    llm = _NoopThenSlowSayLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
    replies: list[str] = []
    rt.on_event(lambda ev: replies.append(ev.data["text"]) if ev.type == "assistant.reply" else None)

    res = asyncio.run(rt.submit_text("What did I ask first?", source="voice", wait=True))
    assert res["status"] == "completed"
    assert llm.slow_n == 1
    assert replies == ["Your earliest request was opening the browser."]
