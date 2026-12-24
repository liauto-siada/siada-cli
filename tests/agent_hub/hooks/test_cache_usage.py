"""Exercise session-scoped cache updates with the real SDK loop and no network."""

import json
from types import SimpleNamespace

import pytest
from agents import Agent, MaxTurnsExceeded, ModelResponse, RunConfig, function_tool
from agents.models.interface import Model
from agents.usage import Usage
from openai.types.responses import Response, ResponseCompletedEvent, ResponseFunctionToolCall, ResponseOutputMessage

from siada.agent_hub.hooks.agent_processors.context_track_processor import ContextTrackProcessor
from siada.agent_hub.hooks.processors import cache_status_processor
from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks
from siada.foundation.agent_logging import LoggingRunner
from siada.models import model_pricing
from siada.session.task_message_state import TaskMessageState


class CacheModel(Model):
    model = "synthetic-cache-model"

    def __init__(self) -> None:
        self.calls = 0

    async def get_response(self, *args, **kwargs):
        self.calls += 1
        uncached, cached = [(1000, 0), (100, 900), (1000, 1000)][self.calls - 1]
        if self.calls <= 2:
            output = [ResponseFunctionToolCall(
                type="function_call", name="lookup", call_id=f"call-{self.calls}", arguments="{}",
            )]
        else:
            output = [ResponseOutputMessage.model_validate({
                "type": "message", "role": "assistant", "id": "answer", "status": "completed",
                "content": [{"type": "output_text", "text": "ok", "annotations": []}],
            })]
        return ModelResponse(output=output, usage=Usage(
            requests=1, input_tokens=uncached, output_tokens=10, total_tokens=uncached + cached + 10,
            input_tokens_details={"cached_tokens": cached, "cache_write_tokens": 0},
        ), response_id=f"response-{self.calls}")

    async def stream_response(self, *args, **kwargs):
        result = await self.get_response(*args, **kwargs)
        usage = result.usage
        yield ResponseCompletedEvent(type="response.completed", sequence_number=0, response=Response(
            id=result.response_id, object="response", created_at=0, model=self.model,
            output=result.output, parallel_tool_calls=False, tool_choice="auto", tools=[],
            usage={
                "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                "total_tokens": usage.total_tokens, "input_tokens_details": usage.input_tokens_details,
                "output_tokens_details": usage.output_tokens_details,
            },
        ))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_main_cache_usage_spans_runs_without_carrying_over_per_run_costs(monkeypatch, stream):
    monkeypatch.setattr(model_pricing, "_get_user_defined_pricing", lambda _: None)
    monkeypatch.setattr(cache_status_processor, "calculate_token_cost_breakdown", lambda **_: dict.fromkeys(
        ("input_cost", "output_cost", "cache_write_cost", "cache_read_cost", "total_cost"), 0.0,
    ))
    sent = []
    adapter = SimpleNamespace(_send_if_acp=lambda build: sent.append(build()))
    state = SimpleNamespace(openai_session=None, task_message_state=TaskMessageState())
    session = SimpleNamespace(session_id="root", state=state, siada_config=SimpleNamespace(
        llm_config=SimpleNamespace(model_name=CacheModel.model),
        io=SimpleNamespace(acp_enabled=True, acp_adapter=adapter),
    ))
    context = SimpleNamespace(session=session)

    @function_tool
    async def lookup() -> str:
        return "ok"

    agent = Agent(name="synthetic", model=CacheModel(), tools=[lookup],
                  hooks=SiadaAgentHooks(processors=[ContextTrackProcessor(), cache_status_processor.CacheStatusProcessor()]))

    async def run(max_turns: int):
        options = dict(context=context, max_turns=max_turns, run_config=RunConfig(tracing_disabled=True))
        if not stream:
            return await LoggingRunner.run(agent, "synthetic", **options)
        result = LoggingRunner.run_streamed(agent, "synthetic", **options)
        async for _ in result.stream_events():
            pass
        return result

    with pytest.raises(MaxTurnsExceeded):
        await run(1)
    assert (await run(3)).final_output == "ok"

    events = [item.params for item in sent if item.method == "context/cacheUsage"]
    assert [(e["cache_read"], e["prompt_total"]) for e in events] == [(0, 1000), (900, 2000), (1900, 4000)]
    assert {(event["session_id"], event["agent_id"]) for event in events} == {("root", "root")}
    run_status = [json.loads(item.params["content"]) for item in sent if item.params.get("reason") == "cache_status"]
    assert [item["accumulated_input"] for item in run_status] == [1000, 100, 1100]
    assert session.state.cache_status_state["last_request_turn_id"] == 2