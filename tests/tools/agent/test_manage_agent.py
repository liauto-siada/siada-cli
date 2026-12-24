"""Offline SDK integration: retained child history and public control tools."""

import asyncio
import ast
import copy
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agents import Agent, RunConfig, RunContextWrapper, Runner
from agents.tool_context import ToolContext
from agents.models.interface import Model
from openai.types.responses import (
    Response, ResponseCompletedEvent, ResponseOutputMessage, ResponseOutputText,
    ResponseFunctionToolCall,
)

from siada.foundation.code_agent_context import CodeAgentContext
from siada.services.agent_control import get_agent_control, close_agent_control
from siada.tools.agent.manage_agent import manage_agent
from siada.tools.agent.run_subtask import run_subtask_impl
from siada.tools.agent.run_subtask import run_subtask
from siada.tools.agent.subagent_async import (
    wait_for_session_background_subtasks, shutdown_session_background_subtasks,
)


class HistoryModel(Model):
    """A real SDK model boundary with no network or credentials."""

    model = "synthetic"

    def __init__(self):
        self.inputs = []
        self.block = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = 0

    async def get_response(self, *args, **kwargs):
        raise AssertionError("Streaming required")

    async def stream_response(self, system_instructions, input, *args, **kwargs):
        self.inputs.append(copy.deepcopy(input))
        self.started.set()
        try:
            if self.block:
                await self.release.wait()
            index = len(self.inputs)
            message = ResponseOutputMessage(
                id=f"message-{index}", type="message", role="assistant", status="completed",
                content=[ResponseOutputText(
                    type="output_text", text=f"answer-{index}", annotations=[],
                )],
            )
            response = Response(
                id=f"response-{index}", created_at=0, model=self.model, object="response",
                output=[message], parallel_tool_calls=False, tool_choice="auto", tools=[],
            )
            yield ResponseCompletedEvent(
                type="response.completed", sequence_number=0, response=response,
            )
        finally:
            self.closed += 1


async def invoke(context, action, agent_id="", instruction="", timeout=0):
    return await manage_agent.on_invoke_tool(
        ToolContext.from_agent_context(
            RunContextWrapper(context=context), "control-call",
            tool_name="manage_agent", tool_arguments="{}",
        ),
        json.dumps(dict(
            action=action, agent_id=agent_id, instruction=instruction, timeout=timeout,
        )),
    )


@pytest.fixture
def runtime(monkeypatch):
    model = HistoryModel()
    monkeypatch.setattr(
        "siada.tools.agent.run_subtask.SubTaskAgent",
        lambda **kwargs: Agent(name="child", model=model, tools=[]),
    )
    monkeypatch.setattr(
        "siada.tools.agent.sub_agent_notifier._send_notification", Mock(),
    )
    context = CodeAgentContext(root_dir="/synthetic", root_session_id="root")
    return model, context, RunConfig(model=model, tracing_disabled=True)


@pytest.mark.asyncio
async def test_real_sdk_followup_keeps_history_and_public_tool_controls(runtime):
    model, context, config = runtime
    assert await run_subtask_impl("first task", context, config) == "answer-1"
    listed = await invoke(context, "list")
    child = next(a for a in listed["agents"] if a["parent_id"] == "root")
    agent_id = child["agent_id"]
    assert agent_id == context.sub_agent_items[0].id
    assert child["result"] == "answer-1"
    result = await invoke(context, "send", agent_id, "followup task")
    assert result["accepted"]
    status = await invoke(context, "wait", agent_id, timeout=5)
    assert status["status"] == "completed"
    assert status["turn_id"] == 2
    assert status["result"] == "answer-2"
    second_input = json.dumps(model.inputs[1])
    assert "first task" in second_input
    assert "answer-1" in second_input
    assert "followup task" in second_input
    assert len(context.sub_agent_items) == 1
    await wait_for_session_background_subtasks(context.session_id or "unknown-session", 5)
    assert any("answer-2" in str(note) for note in context.hook_pending_contexts)
    closed = await invoke(context, "close", agent_id)
    assert closed["status"] == "closed"
    assert "error" in await invoke(context, "send", agent_id, "too late")
    await close_agent_control("root")


@pytest.mark.asyncio
async def test_interrupt_closes_actual_sdk_stream_and_send_resumes(runtime):
    model, context, config = runtime
    model.block = True
    first = asyncio.create_task(run_subtask_impl("first task", context, config))
    await model.started.wait()
    agent_id = context.sub_agent_items[0].id
    assert (await invoke(context, "wait", agent_id))["status"] == "running"
    assert "error" in await invoke(context, "send", agent_id, "busy")
    interrupted = await invoke(context, "interrupt", agent_id)
    assert interrupted["status"] == "cancelled"
    assert "interrupted" in await first
    assert model.closed == 1
    model.block = False
    await invoke(context, "send", agent_id, "continue")
    assert (await invoke(context, "wait", agent_id, timeout=5))["result"] == "answer-2"
    await shutdown_session_background_subtasks(context.session_id or "unknown-session", 5)
    await close_agent_control("root")


@pytest.mark.asyncio
async def test_parent_cancel_propagates_and_disabled_control_rejects(runtime):
    model, context, config = runtime
    model.block = True
    first = asyncio.create_task(run_subtask_impl("work", context, config))
    await model.started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert model.closed == 0
    assert get_agent_control("root").snapshot(context.sub_agent_items[0].id).status == "running"
    context.subagent_enabled = False
    assert "disabled" in (await invoke(context, "list"))["error"]
    await close_agent_control("root")
    assert model.closed == 1


@pytest.mark.asyncio
async def test_nested_control_retains_child_context_and_routes_results_to_parent(runtime, monkeypatch):
    from siada.tools.agent import run_subtask as module

    model, context, config = runtime
    context.allow_recursive_subagents = True
    contexts = []
    original = module.Runner.run_streamed

    def record(**kwargs):
        contexts.append(kwargs["context"])
        return original(**kwargs)

    monkeypatch.setattr(module.Runner, "run_streamed", record)
    await run_subtask_impl("parent task", context, config)
    parent_context = contexts[0]
    parent_id = parent_context.subagent_self_id
    await run_subtask_impl("nested task", parent_context, config, child_depth=2)
    grandchild_id = contexts[1].subagent_self_id
    listed = await invoke(parent_context, "list")
    assert {a["agent_id"] for a in listed["agents"]} == {parent_id, grandchild_id}
    assert "error" in await invoke(parent_context, "interrupt", "root")
    await invoke(parent_context, "send", grandchild_id, "nested followup")
    await invoke(parent_context, "wait", grandchild_id, timeout=5)
    await wait_for_session_background_subtasks(parent_id, 5)
    assert parent_context.hook_pending_contexts
    assert not context.hook_pending_contexts
    assert contexts[1] is contexts[2]
    # Parent's next turn consumes its own child's note into its own history.
    await invoke(context, "send", parent_id, "review nested result")
    await invoke(context, "wait", parent_id, timeout=5)
    assert contexts[0] is contexts[3]
    assert "answer-3" in json.dumps(model.inputs[3])
    assert not parent_context.hook_pending_contexts
    await shutdown_session_background_subtasks("unknown-session", 5)
    await close_agent_control("root")


@pytest.mark.asyncio
async def test_root_conversation_turn_drives_actual_sdk_multi_agent_tools(runtime, monkeypatch):
    """Root model -> real tools -> child model -> followup -> wait -> close."""
    from siada.entrypoint.interaction.turn.conversation_turn import ConversationTurn
    from siada.services.siada_runner import SiadaRunner
    from siada.tools.agent.sub_agent_compaction_filter import InMemorySession

    child_model, context, config = runtime
    monkeypatch.setattr(
        "siada.tools.agent.run_subtask.build_sub_agent_run_config", lambda *a, **kw: config,
    )

    class RootModel(HistoryModel):
        async def stream_response(self, system_instructions, input, *args, **kwargs):
            self.inputs.append(copy.deepcopy(input))
            index = len(self.inputs)
            if index == 1:
                name = "run_subtask"
                arguments = dict(instruction="first task", agent=None, fork=False, **{"async": False})
            elif index == 2:
                name = "manage_agent"
                arguments = dict(action="list", agent_id="", instruction="", timeout=0)
            elif index <= 5:
                # Resolve the identity from the tool receipt seen by the model.
                receipt = next(
                    item["output"] for item in input
                    if item.get("type") == "function_call_output" and item.get("call_id") == "root-call-2"
                )
                child_id = next(
                    item["agent_id"] for item in ast.literal_eval(receipt)["agents"]
                    if item["parent_id"] == "root"
                )
                name = "manage_agent"
                action = {3: "send", 4: "wait", 5: "close"}[index]
                arguments = dict(
                    action=action, agent_id=child_id,
                    instruction="followup task" if action == "send" else "", timeout=5,
                )
            else:
                output = [ResponseOutputMessage(
                    id="root-final", type="message", role="assistant", status="completed",
                    content=[ResponseOutputText(
                        type="output_text", text="Multi-agent workflow finished.", annotations=[],
                    )],
                )]
            if index <= 5:
                output = [ResponseFunctionToolCall(
                    id=f"root-item-{index}", call_id=f"root-call-{index}", type="function_call",
                    name=name, arguments=json.dumps(arguments),
                )]
            response = Response(
                id=f"root-response-{index}", created_at=0, model=self.model, object="response",
                output=output, parallel_tool_calls=False, tool_choice="auto", tools=[],
            )
            yield ResponseCompletedEvent(
                type="response.completed", sequence_number=0, response=response,
            )

    root_model = RootModel()
    root_agent = Agent(name="root", model=root_model, tools=[run_subtask, manage_agent])
    store = InMemorySession()
    turn = ConversationTurn.__new__(ConversationTurn)
    turn.session = SimpleNamespace(session_id="root", openai_session=store)
    turn.config = SimpleNamespace(agent_name="root", workspace="/synthetic")
    turn._result_ready = threading.Event()

    async def consume(result):
        async for _ in result.stream_events():
            pass

    async def start(**kwargs):
        assert get_agent_control("root").snapshot("root").status == "running"
        return Runner.run_streamed(
            root_agent, input=kwargs["user_input"], context=context,
            session=store, run_config=RunConfig(tracing_disabled=True),
        )

    turn.output_stream_content = consume
    monkeypatch.setattr(SiadaRunner, "run_agent", start)
    result = await turn._run_stream_with_recovery("Complete the multi-agent workflow")
    assert result.final_output == "Multi-agent workflow finished."
    assert len(child_model.inputs) == 2
    assert "answer-1" in json.dumps(child_model.inputs[1])
    state = get_agent_control("root")
    assert state.snapshot("root").status == "completed"
    assert state.snapshot(context.sub_agent_items[0].id).status == "closed"
    await shutdown_session_background_subtasks("unknown-session", 5)
    await close_agent_control("root")