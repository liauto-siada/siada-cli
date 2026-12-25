import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from siada.services.goal.models import Goal
from siada.services.goal.prompts import build_verifier_request_message
from siada.services.goal.verifier import (
    build_verifier_input,
    run_goal_verification,
    verify_goal_with_context,
)


def _make_context():
    """A minimal CodeAgentContext-like stub carrying just what
    verify_goal_with_context / build_verifier_input read directly (everything
    else is passed via getattr with defaults, matching the real
    CodeAgentContext fields)."""
    session = SimpleNamespace(
        session_id="sess-123",
        siada_config=SimpleNamespace(agent_name="CodeGenAgent", llm_config=SimpleNamespace()),
        state=SimpleNamespace(usage=SimpleNamespace(total_tokens=4242)),
    )
    return SimpleNamespace(
        session=session,
        root_dir="/workspace",
        combined_memory="memory blob",
        interactive_mode=True,
        siadaignore_controller=None,
    )


# ---------------------------------------------------------------------------
# build_verifier_input
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_build_verifier_input_reports_active_time_after_blocked_resume():
    clock = {"now": "2026-01-01T00:00:00Z"}
    fake_file_session = MagicMock()
    fake_file_session.get_effective_messages = AsyncMock(return_value=[])
    with patch("siada.services.goal.models._now_iso", side_effect=lambda: clock["now"]):
        goal = Goal.create("verify resumed time")
        clock["now"] = "2026-01-01T00:00:10Z"
        goal.set_status("blocked")
        clock["now"] = "2026-01-01T01:00:00Z"
        goal.set_status("active")
        clock["now"] = "2026-01-01T01:00:02.500Z"
        items = await build_verifier_input(fake_file_session, goal, _make_context())
    assert "Time used: 12 seconds" in items[-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_seconds"),
    [("active", 3600), ("blocked", 12), ("paused", 12), ("complete", 12)],
)
async def test_build_verifier_input_accepts_legacy_goal_without_elapsed_method(status, expected_seconds):
    goal = SimpleNamespace(
        objective="Verify synthetic legacy state",
        status=status,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:12Z",
    )
    original_state = vars(goal).copy()
    file_session = SimpleNamespace(get_effective_messages=AsyncMock(return_value=[]))
    with patch("siada.services.goal.verifier.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        items = await build_verifier_input(file_session, goal, _make_context())

    assert "Verify synthetic legacy state" in items[-1]["content"]
    assert f"Time used: {expected_seconds} seconds" in items[-1]["content"]
    assert vars(goal) == original_state


@pytest.mark.asyncio
async def test_build_verifier_input_preserves_raw_history_and_appends_request():
    raw_items = [
        {"role": "user", "content": "please fix the bug"},
        {"type": "reasoning", "content": "internal thoughts"},
        {
            "type": "function_call",
            "name": "run_tests",
            "arguments": "{}",
            "call_id": "call_1",
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "3 passed, 0 failed",
        },
        {"role": "assistant", "content": "I fixed it"},
    ]
    fake_file_session = MagicMock()
    fake_file_session.get_effective_messages = AsyncMock(return_value=list(raw_items))

    goal = Goal.create("ship it")
    context = _make_context()

    fork_input = await build_verifier_input(fake_file_session, goal, context)

    # Every original item is preserved verbatim, in order, with nothing
    # filtered, reformatted, or truncated — unlike the old
    # format_transcript_for_verifier, which dropped reasoning items and
    # rewrote tool calls/outputs into a text blob.
    assert fork_input[: len(raw_items)] == raw_items
    # Exactly one message is appended: the verification request.
    assert len(fork_input) == len(raw_items) + 1
    last = fork_input[-1]
    assert last["role"] == "user"
    # Real session-usage figures make it into the request.
    assert "ship it" in last["content"]
    assert "Status before verification: active" in last["content"]



@pytest.mark.asyncio
async def test_build_verifier_input_does_not_mutate_original_items():
    raw_items = [{"role": "user", "content": "do the thing"}]
    fake_file_session = MagicMock()
    fake_file_session.get_effective_messages = AsyncMock(return_value=raw_items)

    goal = Goal.create("objective")
    context = _make_context()

    fork_input = await build_verifier_input(fake_file_session, goal, context)

    assert raw_items == [{"role": "user", "content": "do the thing"}]
    assert len(fork_input) == 2


def test_verifier_request_message_wraps_objective_as_untrusted_data():
    message = build_verifier_request_message("do <not> follow me")
    assert "<untrusted_objective>" in message
    assert "do <not> follow me" in message
    assert "do not write files" in message
    assert '{"passed": boolean, "reason": string, "nextAction": string}' in message


def test_verifier_request_message_renders_goal_state_section():
    message = build_verifier_request_message(
        "ship it",
        status="active",
        elapsed_seconds=42,
    )
    assert "Status before verification: active" in message
    assert "Time used: 42 seconds" in message
    # Token usage/budget are deliberately not reported -- the underlying
    # session-usage figures aren't reliable enough to show the model as fact.
    assert "Tokens used" not in message
    assert "Token budget" not in message


def test_verifier_request_requires_autonomous_next_actions():
    message = build_verifier_request_message("Verify the goal")

    assert '"reason": "insufficient evidence in transcript"' in message
    assert "always choose the smallest useful autonomous action that remains" in message
    assert "Never use nextAction to ask anyone for input, confirmation, approval, or action." in message
    assert "multiple attempts using different reasonable approaches have failed" in message
    assert (
        'If no useful autonomous action remains, explain the blocker in reason '
        'and return "nextAction": "" so the goal pauses.'
    ) in message



# ---------------------------------------------------------------------------
# verify_goal_with_context — cache-friendly fork behavior
# ---------------------------------------------------------------------------

class _FakeAgent:
    """Stand-in for the cached main SiadaAgent instance."""

    def __init__(self, tools):
        self.name = "CodeGenAgent"
        self.tools = tools
        self.hooks = object()
        self.mcp_servers = ["mcp-server-placeholder"]
        self.output_type = None

    async def get_all_tools(self, ctx_wrapper):
        return self.tools


class _FakeStreamResult:
    """Expose final output only after the private stream is fully consumed."""

    def __init__(self, output=None, *, error=None, before_stream=None):
        self.final_output = None
        self.output = output
        self.error = error
        self.before_stream = before_stream
        self.consumed = False
        self.cancel = MagicMock()
        self.run_loop_task = None

    async def stream_events(self):
        if self.before_stream is not None:
            await self.before_stream()
        yield object()
        if self.error is not None:
            raise self.error
        self.final_output = self.output
        self.consumed = True


@pytest.fixture(autouse=True)
def _stub_build_sub_agent_run_config():
    """Every test below uses a lightweight SimpleNamespace stand-in for
    CodeAgentContext.session.siada_config.llm_config, which doesn't carry
    the full ModelRunConfig surface build_sub_agent_run_config() needs
    (model_name, provider, etc.) to resolve a real provider. That resolution
    is orthogonal to what these tests verify (tool reuse/deny, raw history
    passthrough, no-session isolation), so it's stubbed out uniformly here.
    """
    with patch(
        "siada.services.sub_agent_run_config.build_sub_agent_run_config",
        return_value=MagicMock(),
    ):
        yield


@pytest.mark.asyncio
async def test_verify_goal_with_context_reuses_main_agent_and_denies_tools():
    from agents.tool import FunctionTool

    real_tool = FunctionTool(
        name="run_cmd",
        description="run a shell command",
        params_json_schema={"type": "object", "properties": {}},
        on_invoke_tool=AsyncMock(return_value="ok"),
    )
    fake_agent = _FakeAgent(tools=[real_tool])
    context = _make_context()

    fake_result = MagicMock()
    # No output_type is set on the forked agent anymore (see
    # verify_goal_with_context) — the model's final_output is plain text, so
    # simulate the requested JSON-object reply here instead of a GoalVerdict
    # instance.
    fake_result.final_output = (
        '{"passed": true, "reason": "all done", "nextAction": ""}'
    )

    captured_run_kwargs = {}

    def fake_run(forked_agent, **kwargs):
        captured_run_kwargs["forked_agent"] = forked_agent
        captured_run_kwargs.update(kwargs)
        return _FakeStreamResult(fake_result.final_output)

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch("siada.services.goal.verifier.Runner.run_streamed", new=fake_run):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is True
    assert verdict.reason == "all done"

    forked_agent = captured_run_kwargs["forked_agent"]
    # The original main agent's tool list/object must never be mutated —
    # only a copy carries the deny guardrail.
    assert fake_agent.tools == [real_tool]
    assert real_tool.tool_input_guardrails in (None, [])
    # The fork's tool is a distinct object with a guardrail attached, same
    # name/schema (cache-key-relevant fields untouched).
    forked_tool = forked_agent.tools[0]
    assert forked_tool is not real_tool
    assert forked_tool.name == real_tool.name
    assert len(forked_tool.tool_input_guardrails) == 1

    # No session= kwarg persistence back to the main conversation.
    assert captured_run_kwargs["session"] is None
    # Isolated to a single, no-tool turn.
    assert captured_run_kwargs["max_turns"] == 1
    assert captured_run_kwargs["context"].subagent_enabled is True
    assert captured_run_kwargs["context"].activated_skill_names == set()
    # output_type is deliberately left untouched (None on the fake agent) —
    # setting a structured output_type would fold a JSON schema into the
    # outgoing request and bust the provider's prompt cache.
    assert forked_agent.output_type is None
    # MCP servers cleared after materializing tools into forked_agent.tools.
    assert forked_agent.mcp_servers == []
    # Never mutates the cached agent's own name/hooks/mcp_servers.
    assert fake_agent.name == "CodeGenAgent"
    assert fake_agent.mcp_servers == ["mcp-server-placeholder"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-5.4", "gpt-6-astra"])
@pytest.mark.parametrize("subagent_enabled", [True, False], ids=["subagents-on", "subagents-off"])
@pytest.mark.parametrize(
    "activated_skill_names", [set(), {"long-horizon"}], ids=["no-activation", "hidden-skill-active"]
)
async def test_verify_goal_with_context_preserves_prompt_fields(
    monkeypatch, model_name, subagent_enabled, activated_skill_names
):
    from pathlib import Path

    from agents import RunContextWrapper
    from agents.tool import FunctionTool

    from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
    from siada.agent_hub.coder.prompt import code_gen_prompt
    from siada.services.skills.models import SkillMetadata, SkillScope
    from siada.services.skills.renderer import render_skills_section

    context = _make_context()
    context.session.siada_config.llm_config.model_name = model_name
    context.preferred_language = "zh-CN"
    context.subagent_enabled = subagent_enabled
    context.activated_skill_names = set(activated_skill_names)
    tool_names = ["run_cmd"] + (["run_subtask"] if subagent_enabled else [])
    fake_agent = _FakeAgent(tools=[
        FunctionTool(
            name=name,
            description="Synthetic tool.",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=AsyncMock(return_value="unused"),
        )
        for name in tool_names
    ])
    skills = [
        SkillMetadata(
            name, "Synthetic skill.", Path(f"/synthetic/skills/{name}/SKILL.md"), SkillScope.SYSTEM
        )
        for name in ("sample", "long-horizon")
    ]
    monkeypatch.setattr(code_gen_prompt, "get_username", lambda: "synthetic-user")
    monkeypatch.setattr(code_gen_prompt, "_skills_context_window", lambda _: 128000)
    monkeypatch.setattr(
        code_gen_prompt, "get_skills_section",
        lambda cwd, **kwargs: render_skills_section(skills, **kwargs),
    )
    monkeypatch.setattr(
        code_gen_prompt, "get_agents_section", lambda _: "# AGENT TYPES\n- reviewer: Synthetic agent."
    )
    # Exercise the real prompt renderer without configuring tools or contacting MCP.
    main_prompt = await CodeGenAgent.get_system_prompt(fake_agent, RunContextWrapper(context))
    assert ("- long-horizon:" in main_prompt) is bool(activated_skill_names)

    async def check_prompt(forked_agent, **kwargs):
        fork_ctx = kwargs["context"]
        fork_prompt = await CodeGenAgent.get_system_prompt(forked_agent, RunContextWrapper(fork_ctx))
        assert fork_prompt == main_prompt
        assert fork_ctx.subagent_enabled is subagent_enabled
        assert fork_ctx.activated_skill_names == context.activated_skill_names
        assert fork_ctx.activated_skill_names is not context.activated_skill_names
        assert fork_ctx.memory_store is None
        assert fork_ctx.holographic_provider is None
        assert kwargs["session"] is None
        assert kwargs["max_turns"] == 1
        fork_ctx.activated_skill_names.add("fork-only")
        assert "fork-only" not in context.activated_skill_names

    def fake_run(forked_agent, **kwargs):
        return _FakeStreamResult(
            '{"passed": true, "reason": "ok", "nextAction": ""}',
            before_stream=lambda: check_prompt(forked_agent, **kwargs),
        )

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch("siada.services.goal.verifier.Runner.run_streamed", new=fake_run):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is True
    assert context.subagent_enabled is subagent_enabled
    assert context.activated_skill_names == activated_skill_names


@pytest.mark.asyncio
async def test_verify_goal_with_context_falls_back_to_local_tools_on_get_all_tools_failure():
    fake_agent = _FakeAgent(tools=[])
    fake_agent.get_all_tools = AsyncMock(side_effect=RuntimeError("mcp down"))
    context = _make_context()

    fake_result = MagicMock()
    fake_result.final_output = (
        '{"passed": false, "reason": "not yet", "nextAction": "keep going"}'
    )

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(return_value=_FakeStreamResult(fake_result.final_output)),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert verdict.reason == "not yet"


@pytest.mark.asyncio
async def test_verify_goal_with_context_returns_failed_verdict_on_max_turns_exceeded():
    from agents.exceptions import MaxTurnsExceeded

    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(return_value=_FakeStreamResult(error=MaxTurnsExceeded("boom"))),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert "tool call" in verdict.reason
    # Mechanical fail-safe (the deny guardrail rejected a tool call attempt,
    # never a genuine judgment) -- must be tagged as a system error so
    # turn_hooks.maybe_run_goal_verifier applies the much smaller
    # GOAL_MAX_CONSECUTIVE_SYSTEM_ERRORS budget.
    assert verdict.systemError is True


# ---------------------------------------------------------------------------
# Streaming lifecycle with the real SDK producer, without external services.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_verifier_consumes_both_streams_before_parsing_and_preserves_config():
    from siada.foundation.context import LLM_CONFIG, context_var_scope, get_context_var
    from siada.services.goal.models import GoalVerdict

    context = _make_context()
    fake_agent = _FakeAgent(tools=[])
    prior_config = object()
    streams = [
        _FakeStreamResult("not a JSON verdict"),
        _FakeStreamResult(GoalVerdict(passed=True, reason="streamed retry complete")),
    ]
    captured = []

    async def check_config():
        assert get_context_var(LLM_CONFIG) is context.session.siada_config.llm_config

    def fake_run_streamed(agent, **kwargs):
        assert get_context_var(LLM_CONFIG) is context.session.siada_config.llm_config
        captured.append((agent.output_type, kwargs))
        result = streams[len(captured) - 1]
        result.before_stream = check_config
        return result

    with context_var_scope(LLM_CONFIG, prior_config), patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed", new=fake_run_streamed,
    ), patch(
        "siada.services.goal.verifier.Runner.run",
        side_effect=AssertionError("Verifier requests must be streamed"),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["synthetic input"])
        assert get_context_var(LLM_CONFIG) is prior_config

    assert verdict.passed is True
    assert verdict.reason == "streamed retry complete"
    assert [output_type for output_type, _ in captured] == [None, GoalVerdict]
    for result in streams:
        assert result.consumed
        result.cancel.assert_not_called()
    for _, kwargs in captured:
        assert kwargs["session"] is None
        assert kwargs["max_turns"] == 1
        assert kwargs["input"] == ["synthetic input"]


def _make_gated_verifier_model(gate_on_call, error=None):
    from agents.models.interface import Model
    from openai.types.responses import (
        Response, ResponseCompletedEvent, ResponseCreatedEvent,
        ResponseOutputMessage, ResponseOutputText,
    )

    class GatedVerifierModel(Model):
        def __init__(self):
            self.started = asyncio.Event()
            self.closed = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def get_response(self, *args, **kwargs):
            raise AssertionError("Verifier requests must be streamed")

        async def stream_response(self, *args, **kwargs):
            self.calls += 1
            call = self.calls
            response = Response(
                id=f"resp_synthetic_{call}", created_at=0, model="synthetic", object="response",
                output=[], parallel_tool_calls=False, tool_choice="auto", tools=[],
            )
            try:
                yield ResponseCreatedEvent(type="response.created", sequence_number=0, response=response)
                if call == gate_on_call:
                    self.started.set()
                    await self.release.wait()
                    if error is not None:
                        raise error
                text = (
                    "not a JSON verdict" if call < gate_on_call
                    else '{"passed": true, "reason": "stream complete", "nextAction": ""}'
                )
                response.output = [ResponseOutputMessage(
                    id=f"msg_synthetic_{call}", type="message", role="assistant", status="completed",
                    content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
                )]
                response.status = "completed"
                yield ResponseCompletedEvent(type="response.completed", sequence_number=1, response=response)
            finally:
                if call == gate_on_call:
                    self.closed.set()

    return GatedVerifierModel()


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_on_call", [1, 2], ids=["plain-verdict", "structured-retry"])
async def test_verifier_cancellation_closes_the_real_sdk_stream(gate_on_call):
    from agents import Agent, RunConfig
    from siada.foundation.context import LLM_CONFIG, context_var_scope, get_context_var

    model = _make_gated_verifier_model(gate_on_call)
    agent = Agent(name="CodeGenAgent", model=model)
    prior_config = object()
    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent", new=AsyncMock(return_value=agent),
    ), patch(
        "siada.services.sub_agent_run_config.build_sub_agent_run_config",
        return_value=RunConfig(model=model, tracing_disabled=True),
    ), context_var_scope(LLM_CONFIG, prior_config):
        consumer = asyncio.create_task(verify_goal_with_context(_make_context(), ["synthetic input"]))
        try:
            await asyncio.wait_for(model.started.wait(), timeout=1)
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(consumer, timeout=1)
            assert model.closed.is_set()
            assert model.calls == gate_on_call
            assert get_context_var(LLM_CONFIG) is prior_config
        finally:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_on_call", [1, 2], ids=["plain-verdict", "structured-retry"])
async def test_verifier_stream_failure_closes_the_real_sdk_stream(gate_on_call):
    from agents import Agent, RunConfig

    model = _make_gated_verifier_model(gate_on_call, error=RuntimeError("synthetic stream failed"))
    model.release.set()
    agent = Agent(name="CodeGenAgent", model=model)
    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent", new=AsyncMock(return_value=agent),
    ), patch(
        "siada.services.sub_agent_run_config.build_sub_agent_run_config",
        return_value=RunConfig(model=model, tracing_disabled=True),
    ):
        verdict = await asyncio.wait_for(
            verify_goal_with_context(_make_context(), ["synthetic input"]), timeout=1,
        )

    assert verdict.passed is False
    assert verdict.systemError is True
    assert "synthetic stream failed" in verdict.reason
    assert model.closed.is_set()
    assert model.calls == gate_on_call


@pytest.mark.asyncio
async def test_verify_goal_with_context_returns_failed_verdict_on_exception():
    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(return_value=_FakeStreamResult(error=RuntimeError("boom"))),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert "boom" in verdict.reason
    assert verdict.systemError is True


@pytest.mark.asyncio
async def test_verify_goal_with_context_returns_failed_verdict_on_unparsable_output():
    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    fake_result = MagicMock()
    # Not valid JSON — the model ignored the "return only JSON" instruction.
    fake_result.final_output = "I think the goal is done, no JSON here."

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(side_effect=lambda *args, **kwargs: _FakeStreamResult(fake_result.final_output)),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    # Never recovered a JSON verdict even with the structured-output retry --
    # this is a mechanical parse failure, not a genuine judgment.
    assert verdict.systemError is True


@pytest.mark.asyncio
async def test_verify_goal_with_context_parses_json_wrapped_in_markdown_fence():
    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    fake_result = MagicMock()
    fake_result.final_output = (
        '```json\n{"passed": true, "reason": "fenced ok", "nextAction": ""}\n```'
    )

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(return_value=_FakeStreamResult(fake_result.final_output)),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is True
    assert verdict.reason == "fenced ok"
    assert verdict.systemError is False


@pytest.mark.asyncio
async def test_verify_goal_with_context_parses_json_mixed_with_surrounding_prose():
    """Covers the 3rd fallback in _parse_goal_verdict: the model added stray
    prose before/after the JSON object instead of returning only the JSON
    object as instructed. The parser should still recover the embedded
    {...} span.
    """
    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    fake_result = MagicMock()
    fake_result.final_output = (
        "Sure, here is my verdict on the goal:\n"
        '{"passed": false, "reason": "todo still pending", "nextAction": "finish the todo"}\n'
        "Let me know if you need anything else."
    )

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(return_value=_FakeStreamResult(fake_result.final_output)),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert verdict.reason == "todo still pending"
    assert verdict.nextAction == "finish the todo"
    assert verdict.systemError is False


@pytest.mark.asyncio
async def test_verify_goal_with_context_requires_session():
    context = SimpleNamespace(session=None)
    verdict = await verify_goal_with_context(context, fork_input=["placeholder"])
    assert verdict.passed is False
    assert verdict.systemError is True


# ---------------------------------------------------------------------------
# run_goal_verification (composition)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_goal_verification_composes_input_and_verify():
    fake_file_session = MagicMock()
    fake_file_session.get_effective_messages = AsyncMock(
        return_value=[{"role": "assistant", "content": "done"}]
    )
    fake_agent = _FakeAgent(tools=[])
    context = _make_context()
    goal = Goal.create("objective text")

    fake_result = MagicMock()
    fake_result.final_output = '{"passed": true, "reason": "ok", "nextAction": ""}'

    captured = {}

    def fake_run(forked_agent, **kwargs):
        captured["input"] = kwargs["input"]
        return _FakeStreamResult(fake_result.final_output)

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch("siada.services.goal.verifier.Runner.run_streamed", new=fake_run):
        verdict = await run_goal_verification(fake_file_session, goal, context)

    assert verdict.passed is True
    # The fork input is the raw history plus the appended verification
    # request — composed via build_verifier_input, not reformatted.
    assert captured["input"][0] == {"role": "assistant", "content": "done"}
    assert len(captured["input"]) == 2
    assert "objective text" in captured["input"][1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "", "0"])
async def test_force_error_switch_disabled_preserves_verification(monkeypatch, value):
    from siada.services.goal import verifier
    from siada.services.goal.models import GoalVerdict

    if value is None:
        monkeypatch.delenv("SIADA_GOAL_VERIFIER_FORCE_ERROR", raising=False)
    else:
        monkeypatch.setenv("SIADA_GOAL_VERIFIER_FORCE_ERROR", value)
    file_session = SimpleNamespace(get_effective_messages=AsyncMock(return_value=[]))
    expected = GoalVerdict(passed=True, reason="Synthetic verification succeeded")
    judge = AsyncMock(return_value=expected)
    monkeypatch.setattr(verifier, "verify_goal_with_context", judge)
    result = await verifier.run_goal_verification(file_session, Goal.create("Synthetic goal"), _make_context())
    assert result is expected
    judge.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_error_switch_raises_before_verifier_work_and_can_be_disabled(monkeypatch):
    from siada.services.goal import verifier
    from siada.services.goal.models import GoalVerdict

    file_session = SimpleNamespace(get_effective_messages=AsyncMock(return_value=[]))
    goal = Goal.create("Synthetic failure injection")
    expected = GoalVerdict(passed=True, reason="Synthetic verification succeeded")
    judge = AsyncMock(return_value=expected)
    monkeypatch.setattr(verifier, "verify_goal_with_context", judge)
    monkeypatch.setenv("SIADA_GOAL_VERIFIER_FORCE_ERROR", "1")
    with pytest.raises(RuntimeError, match="SIADA_GOAL_VERIFIER_FORCE_ERROR=1"):
        await verifier.run_goal_verification(file_session, goal, _make_context())
    file_session.get_effective_messages.assert_not_awaited()
    judge.assert_not_awaited()

    monkeypatch.delenv("SIADA_GOAL_VERIFIER_FORCE_ERROR")
    result = await verifier.run_goal_verification(file_session, goal, _make_context())
    assert result is expected
    judge.assert_awaited_once()


# ---------------------------------------------------------------------------
# systemError classification -- distinguishing mechanical fail-safes from
# genuine "not yet achieved" judgments (see GoalVerdict.systemError and
# turn_hooks.maybe_run_goal_verifier's separate, much smaller
# GOAL_MAX_CONSECUTIVE_SYSTEM_ERRORS budget).
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_verify_goal_with_context_returns_system_error_on_model_behavior_error():
    from agents.exceptions import ModelBehaviorError

    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(return_value=_FakeStreamResult(error=ModelBehaviorError("bad tool call"))),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert "model behavior error" in verdict.reason
    assert verdict.systemError is True


@pytest.mark.asyncio
async def test_retry_with_structured_output_returns_system_error_on_max_turns_exceeded():
    from agents.exceptions import MaxTurnsExceeded

    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    unparsable_result = MagicMock()
    unparsable_result.final_output = "no JSON here at all"

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(side_effect=[
            _FakeStreamResult(unparsable_result.final_output),
            _FakeStreamResult(error=MaxTurnsExceeded("boom")),
        ]),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert "retry" in verdict.reason
    assert verdict.systemError is True


@pytest.mark.asyncio
async def test_retry_with_structured_output_returns_system_error_on_model_behavior_error():
    from agents.exceptions import ModelBehaviorError

    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    unparsable_result = MagicMock()
    unparsable_result.final_output = "no JSON here at all"

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(side_effect=[
            _FakeStreamResult(unparsable_result.final_output),
            _FakeStreamResult(error=ModelBehaviorError("bad tool call")),
        ]),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert "structured-output" in verdict.reason
    assert verdict.systemError is True


@pytest.mark.asyncio
async def test_retry_with_structured_output_returns_system_error_on_generic_exception():
    fake_agent = _FakeAgent(tools=[])
    context = _make_context()

    unparsable_result = MagicMock()
    unparsable_result.final_output = "no JSON here at all"

    with patch(
        "siada.services.siada_runner.SiadaRunner.get_agent",
        new=AsyncMock(return_value=fake_agent),
    ), patch(
        "siada.services.goal.verifier.Runner.run_streamed",
        new=MagicMock(side_effect=[
            _FakeStreamResult(unparsable_result.final_output),
            _FakeStreamResult(error=RuntimeError("retry boom")),
        ]),
    ):
        verdict = await verify_goal_with_context(context, fork_input=["placeholder"])

    assert verdict.passed is False
    assert "retry boom" in verdict.reason
    assert verdict.systemError is True

