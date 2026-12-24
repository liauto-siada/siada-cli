"""Tool argument compatibility through real SDK validation, without services."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agents import Agent, ApplyPatchTool, RunContextWrapper, function_tool
from agents.exceptions import ModelBehaviorError
from agents.testing import ScriptedModel, assistant_message
from agents.tool_context import ToolContext
from openai.types.responses import ResponseFunctionToolCall
from pydantic import BaseModel

from siada.foundation.agent_logging import LoggingRunner
from siada.foundation.tool_arguments import (
    normalize_tool_arguments,
    with_compatible_tool_arguments,
)


def tool_context(tool, context=None):
    return ToolContext.from_agent_context(
        RunContextWrapper(context=context), "synthetic-call",
        tool_name=tool.name, tool_arguments="{}",
    )


@function_tool(failure_error_function=None)
def capture(command: str, timeout: int | None = None, labels: list[str] | None = None,
            content: str | None = None) -> str:
    """Capture nullable arguments while preserving arbitrary text."""
    return json.dumps({
        "command": command, "timeout": timeout, "labels": labels, "content": content,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", ["null", "None", "", '""', "'null'", " NULL "])
async def test_normalizes_nullable_non_text_fields_before_sdk_validation(placeholder):
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[capture])).tools[0]
    result = await tool.on_invoke_tool(tool_context(tool), json.dumps({
        "command": "null", "timeout": placeholder, "labels": placeholder, "content": "null",
    }))
    assert json.loads(result) == {
        "command": "null", "timeout": None, "labels": None, "content": "null",
    }


@pytest.mark.parametrize("arguments", [
    '{"command": "echo null", "timeout": 0, "labels": ["null", ""], "content": ""}',
    '{"command": "null", "timeout": null}',
    '{"command": "null", "unknown": "null"}',
    '{"command":', "null", "[]",
])
def test_preserves_valid_text_unknown_fields_and_malformed_arguments(arguments):
    assert normalize_tool_arguments(capture, arguments) == arguments


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["not-a-number", [], {}])
async def test_invalid_arguments_still_fail_validation(value):
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[capture])).tools[0]
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await tool.on_invoke_tool(
            tool_context(tool), json.dumps({"command": "test", "timeout": value}),
        )


class Options(BaseModel):
    timeout: int | None = None
    text: str | None = None


@function_tool
def nested(options: Options, values: list[int | None]) -> str:
    """Exercise referenced object schemas and nullable array elements."""
    return json.dumps({"options": options.model_dump(), "values": values})


@pytest.mark.asyncio
async def test_normalizes_nested_objects_and_nullable_array_items():
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[nested])).tools[0]
    result = await tool.on_invoke_tool(tool_context(tool), json.dumps({
        "options": {"timeout": "null", "text": "null"},
        "values": ["null", 0, None],
    }))
    assert json.loads(result) == {
        "options": {"timeout": None, "text": "null"}, "values": [None, 0, None],
    }


def test_wrapper_preserves_shared_tools_schema_and_guardrails():
    schema = deepcopy(capture.params_json_schema)
    agent = Agent(name="test", tools=[capture])
    original_invoke = capture.on_invoke_tool
    patched = with_compatible_tool_arguments(agent)
    assert patched is not agent
    assert agent.tools == [capture]
    assert capture.on_invoke_tool is original_invoke
    assert patched.tools[0].params_json_schema == schema
    assert patched.tools[0].tool_input_guardrails is capture.tool_input_guardrails
    assert with_compatible_tool_arguments(patched) is patched


def test_tools_without_nullable_controls_keep_original_identity():
    @function_tool
    def text_only(value: str) -> str:
        """Return arbitrary text."""
        return value

    agent = Agent(name="test", tools=[text_only])
    assert with_compatible_tool_arguments(agent) is agent
    assert agent.tools[0] is text_only


def test_native_tools_are_preserved_without_argument_rewriting():
    native = ApplyPatchTool(editor=Mock())
    agent = Agent(name="test", tools=[native])
    assert with_compatible_tool_arguments(agent) is agent
    assert agent.tools[0] is native


@pytest.mark.asyncio
async def test_read_file_accepts_null_range_and_preserves_literal_filename(monkeypatch, tmp_path):
    from siada.tools.coder.native_file_tools import read_file

    reader = Mock(return_value="read")
    monkeypatch.setattr("siada.tools.coder.native_file_tools._edit_file", reader)
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[read_file])).tools[0]
    result = await tool.on_invoke_tool(
        tool_context(tool, SimpleNamespace(root_dir=str(tmp_path))),
        '{"path": "null", "view_range": "null"}',
    )
    assert result == "read"
    assert reader.call_args.kwargs["view_range"] is None
    assert reader.call_args.kwargs["path"] == str(tmp_path / "null")


@pytest.mark.asyncio
async def test_run_cmd_accepts_null_controls_without_rewriting_command(monkeypatch):
    from siada.tools.coder.run_cmd import run_cmd

    executor = Mock(return_value="ran")
    monkeypatch.setattr("siada.tools.coder.run_cmd._run_cmd_impl_tool", executor)
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[run_cmd])).tools[0]
    result = await tool.on_invoke_tool(
        tool_context(tool), '{"command": "echo null", "cwd": "null", "timeout": "null"}',
    )
    assert result == "ran"
    assert executor.call_args.args[1:] == ("echo null", None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("keyword_agent", [False, True])
async def test_real_runner_compatibility_in_both_execution_modes(stream, keyword_agent):
    call = ResponseFunctionToolCall(
        type="function_call", id="synthetic-call", call_id="synthetic-call",
        name="capture", arguments=json.dumps({
            "command": "null", "timeout": "null", "labels": "null", "content": "null",
        }),
    )
    model = ScriptedModel([[call], [assistant_message("done")]])
    agent = Agent(name="test", model=model, tools=[capture])
    kwargs = {"input": "synthetic", "run_config": {"tracing_disabled": True}}
    args = () if keyword_agent else (agent,)
    if keyword_agent:
        kwargs["starting_agent"] = agent
    if stream:
        result = LoggingRunner.run_streamed(*args, **kwargs)
        async for _ in result.stream_events():
            pass
    else:
        result = await LoggingRunner.run(*args, **kwargs)
    assert result.final_output == "done"
    assert json.loads(model.last_call.input[-1]["output"]) == {
        "command": "null", "timeout": None, "labels": None, "content": "null",
    }
    assert agent.tools[0] is capture
    assert call.arguments == model.last_call.input[-2]["arguments"]


@pytest.mark.asyncio
async def test_fact_store_nullable_selectors_reach_provider_without_placeholders():
    from siada.tools.memory.fact_tools import fact_store

    provider = Mock()
    provider.handle_tool_call.return_value = "ok"
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[fact_store])).tools[0]
    result = await tool.on_invoke_tool(
        tool_context(tool, SimpleNamespace(holographic_provider=provider)),
        json.dumps({
            "action": "search", "query": "null", "fact_id": "null", "entities": "null",
            "category": "null", "min_trust": "null", "trust_delta": "null", "threshold": "null",
        }),
    )
    assert result == "ok"
    provider.handle_tool_call.assert_called_once_with(
        "fact_store", {"action": "search", "query": "null", "limit": 10},
    )


@pytest.mark.asyncio
async def test_memory_keeps_literal_null_content_and_old_text():
    from siada.tools.memory.memory_write_tool import memory

    store = Mock()
    store.replace.return_value = {"success": True}
    tool = with_compatible_tool_arguments(Agent(name="test", tools=[memory])).tools[0]
    result = await tool.on_invoke_tool(
        tool_context(tool, SimpleNamespace(memory_store=store)),
        json.dumps({
            "action": "replace", "target": "memory", "content": "null", "old_text": "None",
        }),
    )
    assert json.loads(result)["success"]
    store.replace.assert_called_once_with("memory", "None", "null")


@pytest.mark.asyncio
async def test_plugin_updated_input_uses_compatibility_before_invocation(monkeypatch):
    from siada.agent_hub.siada_agent import SiadaAgent

    monkeypatch.setattr("siada.agent_hub.siada_agent.get_active", lambda: object())
    agent = Agent(name="test", tools=[capture])
    patched = SiadaAgent._attach_plugin_guardrails(SimpleNamespace(), agent)
    context = SimpleNamespace(hook_pending_input_updates={
        "synthetic-call": '{"command": "updated", "timeout": "null"}',
    })
    tool = patched.tools[0]
    result = await tool.on_invoke_tool(
        tool_context(tool, context), '{"command": "original", "timeout": 10}',
    )
    assert json.loads(result)["command"] == "updated"
    assert json.loads(result)["timeout"] is None
    assert context.hook_pending_input_updates == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin", [False, True])
@pytest.mark.parametrize("observer_fails", [False, True])
async def test_effective_argument_capture_matches_execution(monkeypatch, plugin, observer_fails):
    from siada.agent_hub.siada_agent import SiadaAgent
    from siada.foundation import eval_observer

    records = []

    def notify(event, **values):
        if event == "tool_arguments":
            records.append(json.loads(values["arguments"]))
        if observer_fails:
            raise RuntimeError("synthetic capture failure")

    monkeypatch.setattr(eval_observer, "current", lambda: SimpleNamespace(notify=notify))
    agent = Agent(name="test", tools=[capture])
    original = '{"command": "original", "timeout": "null"}'
    context = SimpleNamespace(hook_pending_input_updates={})
    if plugin:
        monkeypatch.setattr("siada.agent_hub.siada_agent.get_active", lambda: object())
        context.hook_pending_input_updates["synthetic-call"] = (
            '{"command": "updated", "timeout": "None"}'
        )
        agent = SiadaAgent._attach_plugin_guardrails(SimpleNamespace(), agent)
    tool = with_compatible_tool_arguments(agent).tools[0]
    result = json.loads(await tool.on_invoke_tool(tool_context(tool, context), original))

    assert records
    assert records[-1] == {
        "command": "updated" if plugin else "original", "timeout": None,
    }
    assert all(result[key] == value for key, value in records[-1].items())
    assert context.hook_pending_input_updates == {}
    assert json.loads(original)["timeout"] == "null"