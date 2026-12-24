"""Offline accounting regression tests, including real SDK streamed runs."""

import asyncio
import importlib
import json
from types import SimpleNamespace

import pytest
from agents import RunConfig
from agents.models.interface import Model
from agents.usage import RequestUsage, Usage
from openai.types.responses import (
    Response, ResponseCompletedEvent,
    ResponseOutputMessage, ResponseOutputText, ResponseReasoningItem,
)

from siada.foundation.code_agent_context import CodeAgentContext
from siada.models import model_pricing
from siada.tools.agent import subagent_persistence
from siada.tools.agent.sub_agent_usage import SubAgentUsageHooks
from siada.utils import DirectoryUtils


subtask = importlib.import_module("siada.tools.agent.run_subtask")


@pytest.fixture(autouse=True)
def isolated_pricing(monkeypatch):
    monkeypatch.setattr(model_pricing, "_get_user_defined_pricing", lambda _: None)


@pytest.mark.asyncio
async def test_request_cost_cache_counts_and_monotonic_duration(monkeypatch):
    entries = []
    clock = iter([100.0, 101.0, 103.5, 110.0])
    monkeypatch.setattr("siada.tools.agent.sub_agent_usage.time.perf_counter", lambda: next(clock))
    hook = SubAgentUsageHooks("gpt-5.2", lambda kind, text: entries.append((kind, text)))
    await hook.on_llm_start(None, None, None, [])
    await hook.on_llm_end(None, None, SimpleNamespace(usage=Usage(
        input_tokens=1000, output_tokens=100, total_tokens=1650,
        input_tokens_details={"cached_tokens": 500, "cache_write_tokens": 0},
    )))
    hook.finish("completed")
    assert "Duration: 2.500s" in entries[0][1]
    assert "CacheRead=500, CacheWrite=50, Total=1650" in entries[0][1]
    assert "Cost: CNY 0.0228" in entries[0][1]
    details = json.loads(entries[0][1].split("Usage Details:\n")[1].split("\nCost:")[0])
    assert details["input_tokens_details"]["cached_tokens"] == 500
    assert '"output_tokens_details": {\n    "reasoning_tokens": 0\n  }' in entries[0][1]
    assert "Duration: 10.000s" in entries[1][1]
    assert "Model Request Duration: 2.500s" in entries[1][1]
    assert "Known Cost: CNY 0.0228" in entries[1][1]


@pytest.mark.asyncio
async def test_detailed_tokens_preserve_cache_and_reasoning_without_double_counting():
    entries = []
    hook = SubAgentUsageHooks("gpt-5.2", lambda kind, text: entries.append(text))
    usage = SimpleNamespace(
        requests=1, input_tokens=1224, output_tokens=397, total_tokens=31893,
        input_tokens_details=SimpleNamespace(cached_tokens=30272, cache_write_tokens=0),
        output_tokens_details=SimpleNamespace(reasoning_tokens=91),
    )
    for _ in range(2):
        await hook.on_llm_start(None, None, None, [])
        await hook.on_llm_end(None, None, SimpleNamespace(usage=usage))
    hook.finish("completed")
    assert "Input=1224, Output=397, CacheRead=30272, CacheWrite=0, Total=31893" in entries[0]
    assert "Reasoning Tokens: 91" in entries[0]
    assert '"input_tokens": 1224' in entries[0]
    assert '"cached_tokens": 30272' in entries[0]
    assert '"cache_write_tokens": 0' in entries[0]
    assert '"output_tokens_details": {\n    "reasoning_tokens": 91\n  }' in entries[0]
    assert "Input=2448, Output=794, CacheRead=60544, CacheWrite=0, Total=63786" in entries[2]
    assert "Reasoning Tokens (SDK): 182" in entries[2]


@pytest.mark.asyncio
async def test_explicit_cache_writes_and_sdk_retry_count():
    entries = []
    hook = SubAgentUsageHooks("claude-sonnet-4-6", lambda kind, text: entries.append(text))
    await hook.on_llm_start(None, None, None, [])
    # Some providers omit cache writes from total_tokens, and SDK retries
    # can aggregate multiple requests into a single completed response.
    usage = SimpleNamespace(
        requests=3, input_tokens=1000, output_tokens=100, total_tokens=1600,
        input_tokens_details=SimpleNamespace(cached_tokens=500, cache_write_tokens=200),
    )
    await hook.on_llm_end(None, None, SimpleNamespace(usage=usage))
    hook.finish("completed")
    assert "CacheWrite=200" in entries[0]
    assert "Cost: CNY 0.0391" in entries[0]
    assert "SDK Reported Requests: 3" in entries[0]
    assert "Requests: 1\nSDK Reported Requests: 3" in entries[1]
    assert "Known Cost: CNY 0.0391" in entries[1]
    assert "Reasoning Tokens: unavailable" in entries[0]
    assert '"output_tokens_details": null' in entries[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("usage", [None, Usage(), Usage(input_tokens=123, total_tokens=123)])
async def test_unknown_cost_is_not_reported_as_free(usage):
    entries = []
    hook = SubAgentUsageHooks("synthetic-unknown", lambda kind, text: entries.append(text))
    await hook.on_llm_start(None, None, None, [])
    await hook.on_llm_end(None, None, SimpleNamespace(usage=usage))
    hook.finish("completed")
    assert "Cost: unavailable" in entries[0]
    assert "Requests with unknown cost: 1" in entries[1]


@pytest.mark.asyncio
async def test_usage_serialization_failure_preserves_request_and_cost():
    class SlotsDetails:
        __slots__ = ("cached_tokens",)

        def __init__(self):
            self.cached_tokens = 500

    entries = []
    hook = SubAgentUsageHooks("gpt-5.2", lambda kind, text: entries.append(text))
    await hook.on_llm_start(None, None, None, [])
    await hook.on_llm_end(None, None, SimpleNamespace(usage=SimpleNamespace(
        requests=1, input_tokens=1000, output_tokens=100, total_tokens=1650,
        input_tokens_details=SlotsDetails(),
    )))
    hook.finish("completed")
    assert "Usage Details:\nunavailable" in entries[0]
    assert "Cost: CNY 0.0228" in entries[0]
    assert "Input=1000" in entries[0]
    assert "Known Cost: CNY 0.0228" in entries[1]
    assert "Requests with unknown cost: 0" in entries[1]


@pytest.mark.asyncio
async def test_sdk_zero_usage_and_retry_details():
    entries = []
    hook = SubAgentUsageHooks("gpt-5.2", lambda kind, text: entries.append(text))
    usage = Usage(requests=1)
    await hook.on_llm_start(None, None, None, [])
    await hook.on_llm_end(None, None, SimpleNamespace(usage=usage))
    assert "Cost: CNY 0.0000" in entries[0]
    assert "Reasoning Tokens: 0" in entries[0]
    details = json.loads(entries[0].split("Usage Details:\n")[1].split("\nCost:")[0])
    assert details["output_tokens_details"]["reasoning_tokens"] == 0
    assert details["input_tokens_details"]["cached_tokens"] == 0
    usage.request_usage_entries = [RequestUsage(
        input_tokens=1224, output_tokens=397, total_tokens=31893,
        input_tokens_details=usage.input_tokens_details,
        output_tokens_details=usage.output_tokens_details,
    )]
    details = json.loads(hook._usage_details(usage))
    assert details["request_usage_entries"][0]["input_tokens"] == 1224
    assert details["request_usage_entries"][0]["output_tokens_details"]["reasoning_tokens"] == 0


def test_interrupted_request_has_duration_without_invented_tokens():
    entries = []
    hook = SubAgentUsageHooks("gpt-5.2", lambda kind, text: entries.append(text))
    hook.request_count = 1
    hook.pending_start = hook.started_at
    hook.finish("failed")
    assert "Status: failed" in entries[0]
    assert "Duration:" in entries[0]
    assert "Tokens: unavailable" in entries[0]
    assert "Requests with unknown cost: 1" in entries[1]


@pytest.mark.asyncio
async def test_log_write_failure_does_not_break_completion():
    def fail_append(kind, text):
        raise OSError("synthetic disk full")
    hook = SubAgentUsageHooks("gpt-5.2", fail_append)
    await hook.on_llm_start(None, None, None, [])
    await hook.on_llm_end(None, None, SimpleNamespace(usage=Usage(input_tokens=100, total_tokens=100)))
    hook.finish("completed")
    assert hook.pending_start is None
    assert hook.tokens["input"] == 100


class SyntheticModel(Model):
    model = "gpt-5.2"
    uncached_tokens = 1000
    cache_read_tokens = 500

    def __init__(self, *, fail=False, reasoning=False):
        self.calls = 0
        self.fail = fail
        self.reasoning = reasoning

    async def get_response(self, *args, **kwargs):
        raise AssertionError("Streamed path required")

    async def stream_response(self, *args, **kwargs):
        await asyncio.sleep(0)
        self.calls += 1
        if self.fail:
            raise RuntimeError("synthetic failure")
        output = (
            [ResponseReasoningItem(id="reasoning", type="reasoning", summary=[])]
            if self.reasoning and self.calls == 1 else
            [ResponseOutputMessage(
                id=f"message-{self.calls}", type="message", role="assistant", status="completed",
                content=[ResponseOutputText(type="output_text", text="usage verified", annotations=[])],
            )]
        )
        yield ResponseCompletedEvent(
            type="response.completed", sequence_number=0,
            response=Response(
                id=f"response-{self.calls}", created_at=0, model=self.model,
                object="response", output=output, parallel_tool_calls=False,
                tool_choice="auto", tools=[],
                usage={
                    "input_tokens": self.uncached_tokens, "output_tokens": 100,
                    "total_tokens": self.uncached_tokens + self.cache_read_tokens + 100,
                    "input_tokens_details": {"cached_tokens": self.cache_read_tokens, "cache_write_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["parallel", "reasoning_retry", "failure", "cancel"])
async def test_subtask_sdk_writes_individual_logs_without_tracing_or_recursion(tmp_path, monkeypatch, mode):
    from siada.services.agent_control import get_agent_control

    monkeypatch.setattr(DirectoryUtils, "get_global_sessions_dir", lambda _: str(tmp_path / "sessions"))
    monkeypatch.setattr(
        "siada.agent_hub.coder.sub_task_agent._build_default_tools", lambda **kwargs: [],
    )
    contexts = []
    cache_updates = []
    control = get_agent_control("synthetic-session")
    control.sender = lambda method, data: cache_updates.append(data) if method == "context/cacheUsage" else None

    async def run(model):
        context = CodeAgentContext(root_dir=str(tmp_path), root_session_id="synthetic-session")
        contexts.append(context)
        return await subtask.run_subtask_impl(
            "synthetic accounting", context,
            RunConfig(model=model, tracing_disabled=True),
        )

    if mode == "failure":
        with pytest.raises(RuntimeError, match="synthetic failure"):
            await run(SyntheticModel(fail=True))
    elif mode == "cancel":
        ready = asyncio.Event()
        class CancelModel(SyntheticModel):
            async def stream_response(self, *args, **kwargs):
                ready.set()
                await asyncio.Event().wait()
                yield
        task = asyncio.create_task(run(CancelModel()))
        await asyncio.wait_for(ready.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Cancelling the parent wait preserves its child's independent turn.
        # Host shutdown owns cancellation and request-accounting finalization.
        from siada.services.agent_control import close_agent_control
        await close_agent_control("synthetic-session")
    elif mode == "parallel":
        assert await asyncio.gather(run(SyntheticModel()), run(SyntheticModel())) == [
            "usage verified", "usage verified",
        ]
    else:
        assert await run(SyntheticModel(reasoning=True)) == "usage verified"

    logs = list((tmp_path / "sessions" / "synthetic-session" / "subagents").glob("*.log"))
    assert len(logs) == len(contexts)
    expected_requests = 2 if mode == "reasoning_retry" else 1
    for path in logs:
        text = path.read_text()
        assert text.count("MODEL REQUEST USAGE") == expected_requests
        assert "SUB-AGENT USAGE SUMMARY" in text
        assert f"Requests: {expected_requests}" in text
        assert "Duration:" in text
        assert "Model: gpt-5.2" in text
        if mode in ("failure", "cancel"):
            # Usage summary follows the terminal status: "failed" for errors,
            # "cancelled" for a cancelled run (never a misleading "failed").
            assert f"Status: {'cancelled' if mode == 'cancel' else 'failed'}" in text
            assert "Cost: unavailable" in text
        else:
            assert "Cost: CNY 0.0228" in text
            assert f"Input={1000 * expected_requests}" in text
    unfinished = subagent_persistence.scan_unfinished(str(tmp_path), "synthetic-session")
    assert unfinished == []
    by_agent = {}
    for update in cache_updates:
        assert update["session_id"] == "synthetic-session"
        by_agent.setdefault(update["agent_id"], []).append(update)
    if mode in ("failure", "cancel"):
        assert by_agent == {}
    else:
        assert set(by_agent) == {path.stem for path in logs}
        for updates in by_agent.values():
            assert [(u["cache_read"], u["prompt_total"]) for u in updates] == [
                (500 * count, 1500 * count) for count in range(1, expected_requests + 1)
            ]


@pytest.mark.asyncio
async def test_reusable_child_keeps_cache_totals_across_runs_and_reload(tmp_path, monkeypatch):
    from siada.services.agent_control import close_agent_control, get_agent_control
    from siada.services.managed_agent_session import ManagedAgentSession

    monkeypatch.setattr(DirectoryUtils, "get_global_sessions_dir", lambda _: str(tmp_path / "sessions"))
    monkeypatch.setattr("siada.agent_hub.coder.sub_task_agent._build_default_tools", lambda **_: [])
    context = CodeAgentContext(root_dir=str(tmp_path), root_session_id="synthetic-cache-root")
    control = get_agent_control(context.root_session_id)
    control.storage_dir = tmp_path
    updates = []

    def send(method, data):
        if method == "context/cacheUsage":
            updates.append(data)

    control.sender = send
    model = SyntheticModel()
    try:
        assert await subtask.run_subtask_impl("first run", context, RunConfig(
            model=model, tracing_disabled=True,
        )) == "usage verified"
        child_id = updates[0]["agent_id"]
        model.uncached_tokens, model.cache_read_tokens = 100, 900
        assert await control.start(child_id, "second run") == "usage verified"
        assert [(u["cache_read"], u["prompt_total"]) for u in updates] == [(500, 1500), (1400, 2500)]
        assert {event["agent_id"] for event in updates} == {child_id}
        restored = ManagedAgentSession(child_id, tmp_path / f"{child_id}.json")
        expected = {"cache_read": 1400, "prompt_total": 2500}
        assert restored.cache_usage.to_payload() == control.view(child_id)["cacheUsage"] == expected
    finally:
        await close_agent_control(context.root_session_id)