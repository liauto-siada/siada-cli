"""Exercise inherited coding behavior through the real SDK with only the model replaced."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agents import Model, ModelResponse, function_tool
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
from siada.agent_hub.coder.prompt import code_gen_prompt
from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks
from siada.services.proactive import interactive_agent


class PageModel(Model):
    """Make three real todo tool calls, then finish; record every provider-bound request."""

    def __init__(self):
        self.requests = []

    async def get_response(self, system_instructions, input, model_settings, tools, *args, **kwargs):
        self.requests.append({
            "instructions": system_instructions,
            "input": copy.deepcopy(input),
            "tools": {getattr(tool, "name", None) for tool in tools},
        })
        number = len(self.requests)
        if number <= 3:
            output = [ResponseFunctionToolCall(
                id=f"item-{number}", call_id=f"call-{number}", type="function_call", name="todo_write",
                arguments=json.dumps({"todos": [
                    {"content": "Build the page", "active_form": "Building the page", "status": "in_progress"},
                ]}),
            )]
        else:
            assert number == 4, "Unexpected extra model call"
            output = [ResponseOutputMessage(
                id="final", type="message", role="assistant", status="completed",
                content=[ResponseOutputText(type="output_text", text="Page task completed.", annotations=[])],
            )]
        return ModelResponse(output=output, usage=Usage(requests=1, input_tokens=20, output_tokens=10,
                                                       total_tokens=30), response_id=f"response-{number}")

    async def stream_response(self, *args, **kwargs):
        raise AssertionError("Background page generation should use the non-streamed coding run")
        yield  # Make this an async iterator to satisfy the model interface.


@pytest.fixture
def page_run(monkeypatch):
    """Use real background context creation, tool configuration and SDK execution."""
    import siada.agent_hub.coder.code_gen_agent as coding
    from siada.config import conf_store
    from siada.provider import provider_factory
    from siada.models import model_run_config
    from siada.models.model_base_config import ModelBaseConfig

    model = PageModel()
    captured = []
    configured = {"model": "gpt-6-astra", "provider": "default"}
    monkeypatch.setattr(conf_store, "get_conf_section", lambda section: configured if section == "llm_config" else {})
    monkeypatch.setattr(model_run_config, "get_model_config",
                        lambda name: ModelBaseConfig(model_name=name, context_window=200000))
    monkeypatch.setattr(provider_factory, "get_provider",
                        lambda provider: SimpleNamespace(get_model=lambda name: model))
    monkeypatch.setattr(code_gen_prompt, "get_skills_section", lambda *args, **kwargs: "# Skills\n\nSynthetic catalog.")

    @function_tool
    async def synthetic_integration() -> str:
        """Represent an optional integration registered by the parent coding agent."""
        return "unused"

    monkeypatch.setattr(coding, "get_available_lark_tools", lambda: [synthetic_integration])
    original_context = interactive_agent.create_production_context

    def create_context(name, workspace):
        route, run_config, context = original_context(name, workspace)
        captured.append(context)
        return route, run_config, context

    monkeypatch.setattr(interactive_agent, "create_production_context", create_context)
    return model, captured, configured


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name, native_patch", [
    ("claude-sonnet-5", False),
    ("gpt-5.4", True),
    ("gpt-6-astra", True),
    ("gpt-6-sol", True),
    ("glm-5.3", False),
    ("kimi-k3", False),
    ("vendor-gpt-7-nova", True),
])
async def test_page_run_inherits_model_prompt_tools_and_hooks(tmp_path, page_run, model_name, native_patch):
    model, contexts, config = page_run
    config["model"] = model_name
    data = {"application": {"type": "topic", "content": "Synthetic saved topic", "sources": []}}
    await interactive_agent.generate_interactive_page(tmp_path, data)
    context = contexts[0]
    parent = CodeGenAgent()
    parent.configure_tools_for_context(context)
    base_prompt = await parent.get_system_prompt(SimpleNamespace(context=context))
    expected_tools = {getattr(tool, "name", None) for tool in parent.tools}

    assert len(model.requests) == 4
    for request in model.requests:
        prompt = request["instructions"]
        assert prompt.startswith("# Journal task\n")
        assert prompt.count("# Journal task\n") == 1
        assert prompt.startswith("# Journal task\n" + base_prompt + "\n\n## Task\n")
        assert "## Instruction scope" in prompt and "## Browser contract" in prompt
        assert "an extension derived from the topic" not in prompt
        assert "Write as the user's own concise notes" in prompt
        assert "Keep the user as the implicit subject" in prompt
        assert "State actions, intentions and reflections directly." in prompt
        assert data["application"]["content"] not in prompt
        assert request["tools"] == expected_tools
        assert "synthetic_integration" in request["tools"]
        assert "run_subtask" not in request["tools"] and "search_memory" not in request["tools"]
        assert ("apply_patch" in request["tools"]) is native_patch
        assert ("edit_file" in request["tools"]) is not native_patch

    # Real tool execution and default hooks maintain background-local state.
    assert context.todos[0].content == "Build the page"
    assert context.session.state.usage.total_tokens == 30
    assert len(context.session.state.task_message_state.get_messages()) > 0
    assert context.session.checkpoint_tracker is None
    assert context.session.state.openai_session is None
    assert list(tmp_path.iterdir()) == []
    assert any(item.get("call_id") == "call-3" and item.get("type") == "function_call_output"
               for item in model.requests[-1]["input"])
    reminders = [item for item in model.requests[-1]["input"]
                 if "siada.runtime.repeated-tool" in str(item.get("content", ""))]
    assert len(reminders) == (1 if model_name == "glm-5.3" else 0)


@pytest.mark.asyncio
async def test_parent_prompt_updates_are_visible_on_every_page_request(tmp_path, page_run, monkeypatch):
    model, _, _ = page_run
    prompts = [f"# Parent revision {number}\nUse the coding tools." for number in range(4)]
    inherited = AsyncMock(side_effect=prompts)
    monkeypatch.setattr(CodeGenAgent, "get_system_prompt", inherited)
    await interactive_agent.generate_interactive_page(tmp_path, {"application": {"type": "review"}})
    assert inherited.await_count == 4
    assert all(request["instructions"].startswith("# Journal task\n" + prompt + "\n\n## Task\n")
               for request, prompt in zip(model.requests, prompts))

@pytest.mark.asyncio
async def test_supplement_scenario_and_original_input_reach_provider(tmp_path, page_run):
    model, _, _ = page_run
    data = {
        "application": {"type": "topic", "content": "Saved subject matter", "sources": []},
        "trigger_reason": "topic_supplement",
        "supplements": [{"run_id": "feedback-1", "content": "  Add a filter.\n"}],
    }
    await interactive_agent.generate_interactive_page(tmp_path, data)
    for request in model.requests:
        assert "this is a user supplement or modification scenario" in request["instructions"]
        assert "Add a filter" not in request["instructions"]
        assert any(
            item.get("role") == "user" and json.loads(item["content"]) == data
            for item in request["input"] if isinstance(item.get("content"), str)
        )


@pytest.mark.asyncio
async def test_supplement_decision_receives_original_input_at_provider(tmp_path, page_run):
    model, _, _ = page_run
    data = {
        "work_dir": str(tmp_path), "before": None,
        "after": {"type": "topic", "content": "Saved subject matter", "sources": []},
        "page_data": None, "trigger_reason": "topic_supplement",
        "supplements": [{"run_id": "feedback-1", "content": "  Add a filter.\n"}],
    }

    async def decide(system_instructions, input, *args, **kwargs):
        model.requests.append({"instructions": system_instructions, "input": copy.deepcopy(input)})
        output = ResponseOutputMessage(
            id="decision", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(type="output_text", annotations=[],
                                        text='{"should_update":true,"reason":"Requested filter."}')],
        )
        return ModelResponse(output=[output], usage=Usage(requests=1), response_id="decision")

    model.get_response = decide
    result = await interactive_agent.decide_interactive_page(data)
    assert result["should_update"] is True
    assert len(model.requests) == 1
    request = model.requests[0]
    assert "this is a user supplement or modification scenario" in request["instructions"]
    assert "Consider the current content, user requests and existing page context together." in request["instructions"]
    assert json.loads(request["input"][0]["content"]) == data


@pytest.mark.asyncio
async def test_page_hooks_extend_parent_and_reject_missing_prefix_before_delegation(monkeypatch):
    inherited = AsyncMock()
    monkeypatch.setattr(SiadaAgentHooks, "on_llm_start", inherited)
    hooks = interactive_agent.journal_page_hooks(coding=True)
    context = SimpleNamespace(context=None)
    agent = SimpleNamespace(name="JournalInteractiveCode")
    with pytest.raises(ValueError, match="Journal system prefix"):
        await hooks.on_llm_start(context, agent, "# Ordinary coding task", [])
    inherited.assert_not_awaited()
    await hooks.on_llm_start(context, agent, "# Journal task\nPage instructions", [])
    inherited.assert_awaited_once()


@pytest.mark.asyncio
async def test_page_run_retains_model_hallucination_reminder(tmp_path, page_run):
    model, _, config = page_run
    config["model"] = "deepseek-v4-flash"
    await interactive_agent.generate_interactive_page(tmp_path, {"application": {"type": "topic"}})
    assert any("Do not repeat the same action unchanged." in str(item.get("content", ""))
               for item in model.requests[0]["input"])


@pytest.mark.asyncio
async def test_cancellation_reaches_inherited_model_call_without_retry_or_tool_execution(tmp_path, page_run):
    model, contexts, _ = page_run
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def blocked(*args, **kwargs):
        calls.append(kwargs)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    model.get_response = blocked
    task = asyncio.create_task(interactive_agent.generate_interactive_page(tmp_path, {"application": {"type": "topic"}}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set() and len(calls) == 1
        assert contexts[0].todos == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)