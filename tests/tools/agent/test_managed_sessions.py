"""Actual SDK boundaries for persistent and user-controlled child sessions."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from agents import Agent, RunConfig, function_tool
from agents.models.interface import Model
from agents.models.interface import ModelProvider
from agents import RunContextWrapper
from agents.tool_context import ToolContext
from openai.types.responses import (
    Response, ResponseCompletedEvent, ResponseFunctionToolCall,
    ResponseOutputMessage, ResponseOutputText,
)

from siada.foundation.code_agent_context import CodeAgentContext
from siada.models.model_base_config import ModelBaseConfig
from siada.models.model_run_config import ModelRunConfig
from siada.entrypoint.interaction.running_config import RunningConfig
from siada.session.session_models import RunningSession
from siada.services.file_session import FileSession
from siada.services.agent_control import AgentControl, AgentControlError, get_agent_control, close_agent_control
from siada.services.agent_protocol import dispatch_agent_request
from siada.services.managed_agent_session import ManagedAgentSession
from siada.tools.agent.run_subtask import run_subtask_impl
from siada.tools.agent.manage_agent import manage_agent


async def model_control(context, action, child, instruction=""):
    arguments = json.dumps({
        "action": action, "agent_id": child, "instruction": instruction, "timeout": 0,
    })
    return await manage_agent.on_invoke_tool(ToolContext.from_agent_context(
        RunContextWrapper(context=context), "model-control",
        tool_name="manage_agent", tool_arguments=arguments,
    ), arguments)


@pytest.mark.asyncio
async def test_control_restores_numeric_creation_order_and_migrates_names(environment):
    env = environment
    for identity, parent, name in (
        ("sa_z", "root", "Backend"), ("sa_a", "root", "Context"), ("sa_nested", "sa_z", "Runtime"),
    ):
        session = ManagedAgentSession(identity, env.control.storage_dir / f"{identity}.json")
        session.meta.update({"title": "Long task instruction that must not become a navigation name",
                             "displayName": name, "depth": 1})
        env.control.register(identity, parent, lambda text: asyncio.sleep(0), session=session)
        await env.control.save(identity)
    assert env.control.view("sa_z")["number"] == "1"
    assert env.control.view("sa_a")["number"] == "2"
    assert env.control.view("sa_nested")["number"] == "1.1"
    await env.control.close("sa_z")
    await env.control.shutdown()
    restored = AgentControl("root")
    restored.bind_root(env.context)
    try:
        roster = (await restored.user_request("list", "root"))["agents"]
        child = next(item for item in roster if item["agent_id"] == "sa_z")
        assert child["title"] == "Backend"
        assert child["status"] == "closed"
        assert child["number"] == "1"
        session = ManagedAgentSession("sa_next", restored.storage_dir / "sa_next.json")
        session.meta["displayName"] = "UI"
        restored.register("sa_next", "root", lambda text: asyncio.sleep(0), session=session)
        await restored.save("sa_next")
        assert restored.view("sa_next")["number"] == "3"
    finally:
        await restored.shutdown()


@function_tool
async def noop() -> str:
    return "Tool completed"


class OfflineModel(Model):
    def __init__(self, name):
        self.model = name
        self.inputs = []
        self.instructions = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.block = False
        self.tool_round = False
        self.closed = 0

    async def get_response(self, *args, **kwargs):
        raise AssertionError("This test requires actual SDK streaming")

    async def stream_response(self, system_instructions, input, *args, **kwargs):
        self.inputs.append(copy.deepcopy(input))
        self.instructions.append(system_instructions)
        self.started.set()
        try:
            if self.block:
                await self.release.wait()
            index = len(self.inputs)
            if self.tool_round and index == 1:
                output = [ResponseFunctionToolCall(
                    id="tool-item", type="function_call", call_id="noop-call",
                    name="noop", arguments="{}",
                )]
            else:
                output = [ResponseOutputMessage(
                    id=f"message-{self.model}-{index}", type="message", role="assistant",
                    status="completed", content=[ResponseOutputText(
                        type="output_text", text=f"{self.model}:answer-{index}", annotations=[],
                    )],
                )]
            yield ResponseCompletedEvent(
                type="response.completed", sequence_number=0,
                response=Response(
                    id=f"response-{index}", created_at=0, model=self.model, object="response",
                    output=output, parallel_tool_calls=False, tool_choice="auto", tools=[],
                ),
            )
        finally:
            self.closed += 1


class OfflineProvider(ModelProvider):
    def __init__(self):
        self.models = {name: OfflineModel(name) for name in ("gpt-5", "gpt-4o")}

    def get_model(self, model_name):
        return self.models[model_name]


@pytest_asyncio.fixture
async def environment(tmp_path, monkeypatch):
    from siada.tools.agent import run_subtask as module

    catalog = {
        "gpt-5": ModelBaseConfig("gpt-5", 40000, supports_images=True),
        "gpt-4o": ModelBaseConfig("gpt-4o", 10000, supports_images=True),
    }
    monkeypatch.setattr("siada.models.model_base_config.get_model_config", catalog.get)
    monkeypatch.setattr("siada.models.model_run_config.get_model_config", catalog.get)
    monkeypatch.setattr("siada.tools.agent.sub_agent_compaction_filter.calculate_tokens", lambda *args, **kwargs: 100)
    # These exercise session control with synthetic models, not live summaries.
    monkeypatch.setattr(
        "siada.tools.agent.sub_agent_compaction_filter._STRATEGY.should_compact",
        lambda *args, **kwargs: False,
    )
    provider = OfflineProvider()
    events = []
    monkeypatch.setattr(
        "siada.tools.agent.sub_agent_notifier._send_notification",
        lambda method, data: events.append((method, copy.deepcopy(data))),
    )
    monkeypatch.setattr(
        "siada.tools.agent.subagent_persistence.subagents_dir",
        lambda *args: tmp_path / "legacy",
    )
    monkeypatch.setattr(
        "siada.services.sub_agent_run_config.resolve_sub_agent_llm_config",
        lambda context: context.model_run_config,
    )
    monkeypatch.setattr(module, "SubTaskAgent", lambda **kwargs: Agent(
        name="child", tools=[noop],
        instructions=kwargs.get("definition_prompt") or kwargs.get("fork_instructions") or "Offline role",
    ))

    def config(context=None, model=None, **kwargs):
        return RunConfig(
            model=model or context.model_run_config.model_name,
            model_provider=provider, tracing_disabled=True,
        )
    monkeypatch.setattr(module, "build_sub_agent_run_config", config)
    llm = ModelRunConfig("gpt-5")
    llm.provider = "default"
    llm.enable_thinking = False
    session = RunningSession(RunningConfig(
        llm, Mock(), str(tmp_path), "coder", tracing_disabled=True, memory_enabled=False,
    ), session_id="root")
    session.state.openai_session = FileSession("root", tmp_path / "sessions")
    context = CodeAgentContext(
        session=session, bound_session_id="root", root_session_id="root", root_dir=str(tmp_path),
    )
    control = get_agent_control("root")
    control.bind_root(context)
    yield SimpleNamespace(
        provider=provider, context=context, control=control, config=config(context),
        events=events, path=tmp_path, module=module,
    )
    await close_agent_control("root")


@pytest.mark.asyncio
async def test_user_followup_and_restart_restore_same_identity_and_history(environment):
    env = environment
    await run_subtask_impl("first task", env.context, env.config)
    child = env.context.sub_agent_items[0].id
    original = env.control._get(child).session
    await env.control.user_request("input", child, text="second task", requestId="request-2")
    await env.control.wait(child, 5)
    assert original.receipts["request-2"]["state"] == "consumed"
    assert "first task" in json.dumps(env.provider.models["gpt-5"].inputs[1])
    assert any("User-directed agent" in note for note in env.context.hook_pending_contexts)
    await close_agent_control("root")

    restored = get_agent_control("root")
    restored.bind_root(env.context)
    before = len(env.provider.models["gpt-5"].inputs)
    snapshot = await restored.user_request("resume", child)
    assert len(env.provider.models["gpt-5"].inputs) == before
    assert snapshot["parentId"] == "root"
    assert snapshot["status"] == "completed"
    assert snapshot["agent_id"] == child
    await restored.user_request("input", child, text="third task", requestId="request-3")
    await restored.wait(child, 5)
    last_input = json.dumps(env.provider.models["gpt-5"].inputs[-1])
    assert "first task" in last_input and "second task" in last_input and "third task" in last_input
    assert restored.snapshot(child).turn_id == 3


@pytest.mark.asyncio
async def test_steering_enters_actual_next_model_call_once(environment):
    env = environment
    model = env.provider.models["gpt-5"]
    model.block = True
    model.tool_round = True
    task = asyncio.create_task(run_subtask_impl("tool task", env.context, env.config))
    await model.started.wait()
    child = env.context.sub_agent_items[0].id
    await env.control.user_request("input", child, text="new guidance", requestId="guidance")
    await env.control.user_request("input", child, text="new guidance", requestId="guidance")
    model.release.set()
    await task
    assert len(model.inputs) == 2
    assert json.dumps(model.inputs[1]).count("new guidance") == 1
    assert env.control._get(child).session.receipts["guidance"]["state"] == "consumed"


@pytest.mark.asyncio
async def test_model_change_is_targeted_and_next_turn_only(environment):
    env = environment
    await run_subtask_impl("agent B", env.context, env.config)
    other = env.context.sub_agent_items[0].id
    model = env.provider.models["gpt-5"]
    model.started.clear()
    model.block = True
    task = asyncio.create_task(run_subtask_impl("agent A", env.context, env.config))
    await model.started.wait()
    child = env.context.sub_agent_items[-1].id
    result = await env.control.user_request("model", child, model="gpt-4o")
    assert result["model"] == "gpt-5" and result["nextModel"] == "gpt-4o"
    assert env.control.view(other)["model"] == "gpt-5"
    assert env.context.model_run_config.model_name == "gpt-5"
    model.release.set()
    await task
    await env.control.user_request("input", child, text="new model task", requestId="switch")
    await env.control.wait(child, 5)
    assert len(env.provider.models["gpt-4o"].inputs) == 1
    assert env.control._get(child).context.model_run_config.context_window == 10000
    assert env.control._get(child).context.model_run_config.enable_thinking is False
    assert "agent A" in json.dumps(env.provider.models["gpt-4o"].inputs[0])


@pytest.mark.asyncio
async def test_explicit_close_survives_restart_and_cannot_reanimate(environment):
    env = environment
    await run_subtask_impl("close task", env.context, env.config)
    child = env.context.sub_agent_items[0].id
    await env.control.user_request("close", child)
    await close_agent_control("root")
    restored = get_agent_control("root")
    restored.bind_root(env.context)
    assert (await restored.user_request("resume", child))["status"] == "closed"
    with pytest.raises(AgentControlError, match="closed"):
        await restored.user_request("input", child, text="restart")


@pytest.mark.asyncio
async def test_resume_service_restores_children_and_grandchildren_into_a_new_root_session(environment, monkeypatch):
    from siada.support.resume_service import ResumeService

    env = environment
    env.context.allow_recursive_subagents = True
    root_store = env.context.session.state.openai_session
    monkeypatch.setattr(
        "siada.utils.DirectoryUtils.get_global_sessions_dir",
        lambda project: str(root_store.session_folder.parent),
    )
    await root_store.add_items([{"role": "user", "content": "Synthetic root task"}])
    await run_subtask_impl("parent task", env.context, env.config)
    parent = env.context.sub_agent_items[0].id
    parent_context = env.control._get(parent).context
    await run_subtask_impl("grandchild task", parent_context, env.config, child_depth=2)
    child = parent_context.sub_agent_items[0].id
    await close_agent_control("root")

    service = ResumeService(str(env.path))
    data, _ = service.execute("root")
    assert data is not None
    restarted = RunningSession(env.context.session.siada_config, session_id="startup")
    restarted.state.openai_session = FileSession("startup", root_store.session_folder.parent)
    service.restore_to_running_session(data, restarted)
    context = CodeAgentContext(
        session=restarted, bound_session_id="root", root_session_id="root", root_dir=str(env.path),
        allow_recursive_subagents=True,
    )
    before = len(env.provider.models["gpt-5"].inputs)
    roster = await dispatch_agent_request(context, {"rootId": "root", "action": "list"})
    assert {item["agent_id"] for item in roster["agents"]} == {"root", parent, child}
    snapshot = await dispatch_agent_request(
        context, {"rootId": "root", "agentId": child, "action": "resume"},
    )
    assert snapshot["parentId"] == parent
    assert any(entry["text"] == "grandchild task" for entry in snapshot["entries"])
    assert len(env.provider.models["gpt-5"].inputs) == before
    await dispatch_agent_request(
        context, {"rootId": "root", "agentId": child, "action": "input",
                  "text": "Resume grandchild work", "requestId": "resumed-child"},
    )
    await get_agent_control("root").wait(child, 5)
    last_input = json.dumps(env.provider.models["gpt-5"].inputs[-1])
    assert "grandchild task" in last_input and "Resume grandchild work" in last_input
    assert get_agent_control("root").snapshot(child).turn_id == 2


@pytest.mark.asyncio
async def test_resume_rebuilds_parent_tree_without_loading_or_starting_all_children(environment):
    env = environment
    env.context.allow_recursive_subagents = True
    await run_subtask_impl("parent task", env.context, env.config)
    parent = env.context.sub_agent_items[0].id
    parent_context = env.control._get(parent).context
    await run_subtask_impl("grandchild task", parent_context, env.config, child_depth=2)
    child = parent_context.sub_agent_items[0].id
    await close_agent_control("root")
    restored = get_agent_control("root")
    restored.bind_root(env.context)
    assert restored._get(parent).execute is None
    assert restored._get(child).execute is None
    await restored.user_request("resume", child)
    assert restored._get(parent).execute is not None
    assert restored._get(child).context.session_id == child
    assert restored.snapshot(child).parent_id == parent
    assert restored.snapshot(child).turn_id == 1


@pytest.mark.asyncio
async def test_storage_failure_prevents_model_and_wrong_root_requests(environment, monkeypatch):
    env = environment
    with pytest.raises(AgentControlError, match="different root"):
        await dispatch_agent_request(env.context, {
            "rootId": "other", "agentId": "root", "action": "list",
        })
    def broken(*args):
        raise OSError("Synthetic disk failure")
    monkeypatch.setattr("siada.services.managed_agent_session.write_json", broken)
    with pytest.raises(OSError):
        await run_subtask_impl("not admitted", env.context, env.config)
    assert not env.provider.models["gpt-5"].inputs
    monkeypatch.undo()


@pytest.mark.asyncio
async def test_runtime_lease_prevents_duplicate_host_activation(environment):
    env = environment
    other = AgentControl("root")
    with pytest.raises(AgentControlError, match="active"):
        other.bind_root(env.context)


@pytest.mark.asyncio
async def test_user_takeover_queues_parent_tasks_and_blocks_parent_close(environment):
    env = environment
    model = env.provider.models["gpt-5"]
    model.block = True
    task = asyncio.create_task(run_subtask_impl("current task", env.context, env.config))
    await model.started.wait()
    child = env.context.sub_agent_items[0].id
    await env.control.user_request("takeover", child)
    queued = await model_control(env.context, "send", child, "parent followup")
    assert queued["accepted"] and queued["control_mode"] == "user"
    assert "user control" in (await model_control(env.context, "close", child))["error"]
    model.release.set()
    await task
    assert len(model.inputs) == 1
    await env.control.user_request("release", child)
    await env.control.wait(child, 5)
    assert len(model.inputs) == 2
    assert json.dumps(model.inputs[1]).count("parent followup") == 1


@pytest.mark.asyncio
async def test_queue_only_message_does_not_start_idle_agent(environment):
    env = environment
    await run_subtask_impl("first task", env.context, env.config)
    child = env.context.sub_agent_items[0].id
    result = await model_control(env.context, "message", child, "passive context")
    assert result["accepted"]
    assert env.control.snapshot(child).turn_id == 1
    assert len(env.provider.models["gpt-5"].inputs) == 1
    await model_control(env.context, "send", child, "next task")
    await env.control.wait(child, 5)
    assert "passive context" in json.dumps(env.provider.models["gpt-5"].inputs[-1])


@pytest.mark.asyncio
async def test_user_stop_requires_user_continuation(environment):
    env = environment
    model = env.provider.models["gpt-5"]
    model.block = True
    task = asyncio.create_task(run_subtask_impl("current task", env.context, env.config))
    await model.started.wait()
    child = env.context.sub_agent_items[0].id
    session = env.control._get(child).session
    assert len(session._admitted_inputs) == 1
    await env.control.user_request("interrupt", child, turnId=1)
    await task
    assert not session._admitted_inputs
    assert "stopped by the user" in (await model_control(env.context, "send", child, "parent retry"))["error"]
    model.block = False
    await env.control.user_request("input", child, text="user continuation", requestId="continue")
    await env.control.wait(child, 5)
    assert env.control.snapshot(child).status == "completed"
    assert len(model.inputs) == 2
    assert not session._admitted_inputs
    assert session.receipts["continue"]["state"] == "consumed"


@pytest.mark.asyncio
async def test_model_config_save_failure_retains_old_selection(environment, monkeypatch):
    env = environment
    await run_subtask_impl("model task", env.context, env.config)
    child = env.context.sub_agent_items[0].id
    original_save = env.control._get(child).session.save
    async def broken():
        raise OSError("Synthetic config save failure")
    monkeypatch.setattr(env.control._get(child).session, "save", broken)
    with pytest.raises(OSError):
        await env.control.user_request("model", child, model="gpt-4o")
    assert env.control.view(child)["model"] == "gpt-5"
    assert env.control.view(child)["nextModel"] == "gpt-5"
    monkeypatch.setattr(env.control._get(child).session, "save", original_save)
    await env.control.user_request("input", child, text="after failed switch", requestId="failed-switch")
    await env.control.wait(child, 5)
    assert not env.provider.models["gpt-4o"].inputs
    assert len(env.provider.models["gpt-5"].inputs) == 2


@pytest.mark.asyncio
async def test_fork_resume_preserves_prompt_and_does_not_seed_parent_history_again(environment, monkeypatch):
    env = environment
    await env.context.session.openai_session.add_items([{"role": "user", "content": "parent history"}])
    parent = Agent(name="parent", instructions="Original parent role", tools=[noop])
    wrapper = SimpleNamespace(context=env.context, agent=parent)
    await run_subtask_impl("fork task", env.context, env.config, fork=True, run_ctx=wrapper)
    child = env.context.sub_agent_items[0].id
    await close_agent_control("root")
    restored = get_agent_control("root")
    restored.bind_root(env.context)
    async def root_agent(*args):
        return parent
    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.get_agent", root_agent)
    await restored.user_request("resume", child)
    await restored.user_request("input", child, text="fork followup", requestId="fork-next")
    await restored.wait(child, 5)
    model = env.provider.models["gpt-5"]
    assert model.instructions[-1] == "Original parent role"
    assert json.dumps(model.inputs[-1]).count("parent history") == 1


@pytest.mark.asyncio
async def test_compacted_context_survives_restart_and_nested_fork(environment, monkeypatch):
    from agents.items import ModelResponse
    from agents.usage import Usage
    from siada.agent_hub.context_filter import compaction_strategy
    from siada.agent_hub.context_filter.utils import calculate_tokens
    from siada.provider.token_counting import TokenCountingInfo
    from siada.tools.agent import sub_agent_compaction_filter as compaction
    from tests.tools.agent.test_sub_agent_compaction_e2e import _text

    env = environment
    env.context.allow_recursive_subagents = True
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    checkpoint = "<context>Synthetic durable checkpoint.</context>"
    summarize = AsyncMock(return_value=ModelResponse(output=[_text(checkpoint)], usage=Usage(), response_id=None))
    monkeypatch.setattr(compaction_strategy, "one_shot_completion", summarize)
    monkeypatch.setattr(compaction, "calculate_tokens", calculate_tokens)
    monkeypatch.setattr(compaction, "token_counting_info_from_config", lambda _: TokenCountingInfo("gpt-4o"))
    strategy = compaction.SummarizeWithHeaderCompaction(compaction_prompt="gpt", recent_tokens=1)
    monkeypatch.setattr(compaction, "SummarizeWithHeaderCompaction", lambda **_: strategy)

    raw_marker = "Discarded synthetic task"
    await run_subtask_impl(f"{raw_marker}: " + "offline synthetic text " * 1600, env.context, env.config)
    parent_id = env.context.sub_agent_items[0].id
    parent_session = env.control._get(parent_id).session
    await env.control.user_request("input", parent_id, text="Trigger compaction", requestId="compact")
    assert (await env.control.wait(parent_id, 5)).status == "completed"
    summarize.assert_awaited_once()
    assert not parent_session._admitted_inputs
    persisted = json.loads(parent_session.path.read_text(encoding="utf-8"))["context"]
    assert any(compaction_strategy.CompactionStrategy.checkpoint_text(item) == checkpoint for item in persisted)
    assert raw_marker not in json.dumps(persisted)
    await close_agent_control("root")

    restored = get_agent_control("root")
    restored.bind_root(env.context)
    await restored.user_request("resume", parent_id)
    parent_context = restored._get(parent_id).context
    # Inspect replay of the committed checkpoint, not of a newly generated one.
    monkeypatch.setattr(strategy, "should_compact", lambda *_: False)
    model = env.provider.models["gpt-5"]

    wrapper = SimpleNamespace(
        context=parent_context,
        agent=Agent(name="parent", instructions="Restored parent role", tools=[noop]),
    )
    await run_subtask_impl(
        "Nested fork task", parent_context, env.config, fork=True, run_ctx=wrapper, child_depth=2,
    )
    assert model.inputs[-1] == [*persisted, {"role": "user", "content": "Nested fork task"}]
    assert model.instructions[-1] == "Restored parent role"
    assert (await parent_context.session.openai_session.get_items()) == persisted

    await restored.user_request("input", parent_id, text="Continue after restart", requestId="continue")
    assert (await restored.wait(parent_id, 5)).status == "completed"
    assert model.inputs[-1][:len(persisted)] == persisted
    assert model.inputs[-1][len(persisted):] == [{"role": "user", "content": "Continue after restart"}]


@pytest.mark.asyncio
async def test_uncommitted_guidance_rolls_back_context_and_keeps_queue(tmp_path, monkeypatch):
    store = ManagedAgentSession("sa_test", tmp_path / "sa_test.json")
    await store.enqueue("request", "guidance", "user")
    async def broken():
        raise OSError("Synthetic commit failure")
    monkeypatch.setattr(store, "save", broken)
    with pytest.raises(OSError):
        await store.consume_pending()
    assert await store.get_items() == []
    assert store.pending[0]["text"] == "guidance"
    assert store.receipts["request"]["state"] == "accepted"


@pytest.mark.asyncio
async def test_nested_completions_reach_next_request_and_survive_restart(environment, monkeypatch):
    from siada.tools.agent.subagent_async import register_background_subtask, wait_for_session_background_subtasks

    env = environment
    env.context.allow_recursive_subagents = True
    model = env.provider.models["gpt-5"]
    model.block = model.tool_round = True
    turn = asyncio.create_task(run_subtask_impl("parent task", env.context, env.config))
    try:
        await asyncio.wait_for(model.started.wait(), 5)
        parent = env.control._get(env.context.sub_agent_items[0].id)
        ids = [
            register_background_subtask(parent.context, AsyncMock(return_value=summary))
            for summary in ("first finding", "second finding")
        ]
        assert await wait_for_session_background_subtasks(parent.agent_id, timeout=5)
        records = parent.context.background_tasks
        notes = [records[identity]["notification_text"] for identity in ids]
        assert set(parent.context.hook_pending_contexts) == set(notes)
        assert not env.context.hook_pending_contexts

        with monkeypatch.context() as patch:
            patch.setattr(parent.session, "save", AsyncMock(side_effect=OSError("disk full")))
            with pytest.raises(OSError, match="disk full"):
                await parent.session.admit_notifications(parent.context)
        assert set(parent.context.hook_pending_contexts) == set(notes)
        assert all(parent.context.background_tasks[key]["notification_status"] == "pending" for key in ids)
    finally:
        model.release.set()
        await turn

    restored = ManagedAgentSession(parent.agent_id, parent.session.path)
    for text in notes:
        note = {"role": "system", "content": text}
        assert note not in model.inputs[0]
        assert model.inputs[1].count(note) == 1
        assert (await restored.get_items()).count(note) == 1
    assert restored.context_state["pending_notifications"] == []
    assert all(restored.context_state["background_tasks"][key]["notification_status"] == "delivered" for key in ids)


@pytest.mark.asyncio
async def test_nested_result_save_failure_can_retry_without_losing_or_duplicating_notice(environment, monkeypatch):
    env = environment
    env.context.allow_recursive_subagents = True
    await run_subtask_impl("parent", env.context, env.config)
    parent = env.control._get(env.context.sub_agent_items[0].id)
    await run_subtask_impl("child", parent.context, env.config, child_depth=2)
    child = env.control._get(parent.context.sub_agent_items[0].id)
    child.session.meta["pendingResult"] = {"id": "synthetic-result", "text": "Child result"}
    original = parent.session.save
    async def broken():
        raise OSError("Synthetic result delivery failure")
    monkeypatch.setattr(parent.session, "save", broken)
    with pytest.raises(OSError):
        await env.control._deliver_result(child)
    assert "synthetic-result" not in parent.session.receipts
    assert "Child result" not in parent.context.hook_pending_contexts
    assert child.session.meta["pendingResult"]["id"] == "synthetic-result"
    monkeypatch.setattr(parent.session, "save", original)
    await env.control._deliver_result(child)
    await env.control._deliver_result(child)
    assert parent.context.hook_pending_contexts.count("Child result") == 1
    restored = ManagedAgentSession(parent.agent_id, parent.session.path)
    assert restored.receipts["synthetic-result"]["state"] == "delivered"


@pytest.mark.asyncio
async def test_invalid_tree_restore_releases_lease_and_does_not_publish_partial_agents(environment):
    env = environment
    await run_subtask_impl("tree task", env.context, env.config)
    child = env.control._get(env.context.sub_agent_items[0].id)
    path = child.session.path
    await close_agent_control("root")
    data = json.loads(path.read_text())
    data["meta"]["parentId"] = "missing"
    from siada.services.session_storage import write_json
    write_json(path, data)
    restored = AgentControl("root")
    with pytest.raises(AgentControlError, match="parent tree"):
        restored.bind_root(env.context)
    assert restored.storage_dir is None
    assert list(restored._agents) == ["root"]
    data["meta"]["parentId"] = "root"
    write_json(path, data)
    restored.bind_root(env.context)
    await restored.shutdown()