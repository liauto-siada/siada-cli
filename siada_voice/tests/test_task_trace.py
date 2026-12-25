import asyncio
import json
import stat

import pytest

from skydive_agent.actions.bash_tool import BashExecResult
from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, load_config
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult


class TraceLLM:
    last_usage = {"completion_tokens": 5}
    last_ttft_ms = 2.0
    slow_content = '{"task_completed": true, "should_continue": false, "next_action_plan": ""}'

    async def stream_fast_action(self, messages):
        yield "cli"
        yield "ck 240 175\ndone\n"

    async def reflect_low_thinking(self, messages):
        return LLMCallResult(content=self.slow_content, reasoning_content="synthetic reasoning")


@pytest.mark.parametrize("enabled", [False, True])
def test_task_trace_records_model_and_action_boundaries(tmp_path, enabled):
    cfg = AppConfig()
    cfg.vad.backend = "energy"
    cfg.agent.debug_task_trace = enabled
    cfg.agent.max_steps_per_task = 1
    history = HistoryStore(tmp_path, session_id="test")
    rt = SkyDiveRuntime(cfg, llm=TraceLLM(), asr=MockASR(), executor=DryRunExecutor(), history=history)
    rt.update_frame(b"test-frame", 896, 560)

    result = asyncio.run(rt.submit_text("click the test search box"))

    assert result["status"] == "completed"
    trace_path = history.session_dir / "task_trace.jsonl"
    if not enabled:
        assert not trace_path.exists()
        return

    text = trace_path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert len({e["task_id"] for e in events}) == 1
    assert events[0]["event"] == "task.started"
    assert events[-1]["event"] == "task.result"
    assert events[-1]["result"] == result
    requests = {e["phase"]: e for e in events if e["event"] == "model.request"}
    replies = {e["phase"]: e for e in events if e["event"] == "model.result"}
    assert requests.keys() == replies.keys() == {"fast", "slow"}
    for phase, request in requests.items():
        assert request["messages"][0] == {"role": "system", "content": SHARED_SYSTEM_PROMPT}
        assert request["call_id"] == replies[phase]["call_id"]
    assert replies["fast"]["content"] == "click 240 175\ndone\n"
    assert replies["slow"]["content"] == TraceLLM.slow_content
    assert replies["slow"]["reasoning_content"] == "synthetic reasoning"
    click_result = next(e for e in events if e["event"] == "action.result" and e["verb"] == "click")
    assert click_result["args"] == {"x": 240, "y": 175}
    assert click_result["simulated"] is True
    assert "data:image/jpeg;base64,[omitted " in text
    assert "dGVzdC1mcmFtZQ==" not in text
    assert stat.S_IMODE(trace_path.stat().st_mode) & 0o077 == 0


def test_task_trace_env_override(monkeypatch):
    assert not AppConfig().agent.debug_task_trace
    monkeypatch.setenv("SKYDIVE_DEBUG_TASK_TRACE", "1")
    assert load_config().agent.debug_task_trace


def test_task_trace_records_slow_tool_followups(tmp_path, monkeypatch):
    class ToolLLM(TraceLLM):
        def __init__(self):
            self.plans = iter(["recall_history last 5m", "run_bash echo trace", ""])

        async def reflect_low_thinking(self, messages):
            plan = next(self.plans)
            return LLMCallResult(content=json.dumps({
                "task_completed": not plan,
                "should_continue": bool(plan),
                "next_action_plan": plan,
            }))

    async def fake_bash(command, *, cwd, timeout_s):
        assert command == "echo trace"
        return BashExecResult(command, 0, "synthetic stdout", "synthetic stderr", 1.0)

    monkeypatch.setattr("skydive_agent.agent.runtime.run_safe_bash", fake_bash)
    cfg = AppConfig()
    cfg.vad.backend = "energy"
    cfg.agent.debug_task_trace = True
    history = HistoryStore(tmp_path, session_id="tools-test")
    rt = SkyDiveRuntime(cfg, llm=ToolLLM(), asr=MockASR(), executor=DryRunExecutor(), history=history)

    assert asyncio.run(rt.submit_text("test tool tracing"))["status"] == "completed"

    events = [json.loads(line) for line in rt.trace.path.read_text(encoding="utf-8").splitlines()]
    slow_requests = [e for e in events if e["event"] == "model.request" and e["phase"] == "slow"]
    assert len({e["call_id"] for e in slow_requests}) == 3
    assert all(e["messages"][0]["content"] == SHARED_SYSTEM_PROMPT for e in slow_requests)
    recall = next(e for e in events if e["event"] == "history.result")
    assert recall["request"] == "recall_history last 5m"
    assert "test tool tracing" in recall["content"]
    bash = next(e for e in events if e["event"] == "bash.output")
    assert (bash["stdout"], bash["stderr"]) == ("synthetic stdout", "synthetic stderr")
    assert next(e for e in events if e["event"] == "bash.result")["exit_code"] == 0