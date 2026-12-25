"""Offline checkpoint input, output, and budget contracts."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agents import ModelResponse
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage

from siada.agent_hub.context_filter import compaction_strategy as shared
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.context_filter.turn_prune_compaction_strategy import TurnPruneSummaryCompaction
from siada.provider.token_counting import TokenCountingInfo


def _response(text: str, *, status: str = "completed") -> ModelResponse:
    return ModelResponse(
        output=[ResponseOutputMessage.model_validate({
            "id": "synthetic-summary",
            "type": "message",
            "role": "assistant",
            "status": status,
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })],
        usage=Usage(),
        response_id="synthetic-response",
    )


def _config() -> SimpleNamespace:
    return SimpleNamespace(model_name="gpt-4o", provider="synthetic", context_window=100_000)


def _count_tokens(model, data, **kwargs) -> int:
    """A deterministic counter that charges prompts and quoted context too."""
    return max(1, len(json.dumps(data, ensure_ascii=False)) // 4)


def _understanding_context(call) -> dict:
    return json.loads(call.args[0][-1]["content"].split("\n# Understanding Context\n", 1)[1])


@pytest.fixture
def completion(monkeypatch):
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setattr(shared, "calculate_tokens", _count_tokens)
    monkeypatch.setattr(
        shared, "token_counting_info_from_config",
        lambda config, **kwargs: TokenCountingInfo(kwargs.get("model_name", config.model_name), "chat"),
    )
    client = AsyncMock(return_value=_response("<context>Continue the current task.</context>"))
    monkeypatch.setattr(shared, "one_shot_completion", client)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_type", [SummarizeWithHeaderCompaction, TurnPruneSummaryCompaction])
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
async def test_current_request_corrections_constraints_and_evidence_reach_summarizer(
    completion, strategy_type, prompt,
):
    history = [
        {"role": "user", "content": "原始任务"},
        {"role": "user", "content": "Implement both phases."},
        {"type": "function_call", "call_id": "check-17", "name": "run_cmd",
         "arguments": '{"command":"npm run build -- --noEmit","cwd":"src/new path"}'},
        {"type": "function_call_output", "call_id": "check-17",
         "output": "exit=1; Error: UNKNOWN_FIELD; budget=12.50 MiB; signature=f(value: int) -> str"},
    ]
    recent = [
        {"role": "user", "content": "纠正：仅实现第一阶段，不要发布；第二阶段另做。"},
        {"role": "user", "content": "保留 src/new path/config.py 和 --noEmit，测试后代码又改过。"},
    ]
    instructions = "# Active Scope\nImplement phase one only.\nDo not publish without explicit authorization."
    original = copy.deepcopy((history, recent))
    strategy = strategy_type(compaction_prompt=prompt)

    assert await strategy.call_llm_to_compact(
        _config(), history,
        retained_recent=recent,
        current_instructions=instructions, budget_tokens=20_000,
    ) == "<context>Continue the current task.</context>"

    call = completion.await_args
    assert call.args[0][:-1] == history
    understanding = _understanding_context(call)
    assert understanding["retained_recent_interactions"] == recent
    assert understanding["current_instructions"] == instructions
    assert understanding["current_instructions_available"] is True
    assert understanding["replacement_history_omitted_items"] == 0
    assert "retained_header" not in understanding
    assert history[0] in call.args[0][:-1]
    request = call.args[0][-1]["content"]
    assert "understanding-only" in request
    assert "history eligible for replacement" in request
    assert "verified work" in request
    assert "safety constraints verbatim" in request
    marker = "CONTEXT CHECKPOINT COMPACTION" if prompt == "gpt" else "# Continuity and Brevity"
    assert marker in request
    assert call.kwargs["agent_name"] == shared.COMPACTION_AGENT_NAME
    assert call.kwargs["stream"] is True
    assert "tools" not in call.kwargs
    assert (history, recent) == original


@pytest.mark.asyncio
async def test_claude_summary_keeps_tool_history_without_tool_definitions(completion, monkeypatch):
    config = SimpleNamespace(
        model_name="anthropic/oceanbase-claude-fable-5-2",
        provider="synthetic",
        context_window=100_000,
    )
    reasoning = {
        "type": "reasoning",
        "id": "rs-claude",
        "encrypted_content": "synthetic-signature",
        "provider_data": {"thinking_blocks": [{
            "type": "thinking", "thinking": "Old reasoning", "signature": "synthetic-signature",
        }]},
    }
    history = [
        {"role": "user", "content": "Inspect the project"},
        reasoning,
        {"type": "function_call", "call_id": "call-1", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call-1", "output": [
            {"type": "input_text", "text": "done"},
            {"type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj", "detail": "low"},
        ]},
    ]
    original = copy.deepcopy(history)
    counted_tools = []

    def count_summary(model, data, **kwargs):
        counted_tools.append(kwargs.get("tools"))
        return _count_tokens(model, data, **kwargs)

    monkeypatch.setattr(shared, "calculate_tokens", count_summary)

    assert await SummarizeWithHeaderCompaction().call_llm_to_compact(config, history) is not None

    call = completion.await_args
    assert call.args[0][:-1] == [history[0], *history[2:]]
    assert "tools" not in call.kwargs
    assert counted_tools and all(value is None for value in counted_tools)
    assert history == original


@pytest.mark.asyncio
async def test_unavailable_instructions_are_explicit_and_native_retained_items_are_serializable(completion):
    message = _response("Recent assistant output").output[0]
    await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
        _config(), [{"role": "user", "content": "earlier task"}],
        retained_recent=[message],
    )
    context = _understanding_context(completion.await_args)
    assert context["current_instructions"] is None
    assert context["current_instructions_available"] is False
    assert context["retained_recent_interactions"] == [message.model_dump(mode="json")]


@pytest.mark.asyncio
async def test_quoted_retained_reasoning_omits_opaque_replay_carriers(completion):
    recent = [
        {"role": "user", "content": "current task"},
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "decision context"}],
         "encrypted_content": "synthetic-opaque-carrier", "provider_data": {"origin": "synthetic"}},
        {"type": "function_call", "call_id": "latest", "name": "run_cmd", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "latest", "output": "verified result"},
    ]
    original = copy.deepcopy(recent)
    await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
        _config(), [{"role": "user", "content": "earlier task"}], retained_recent=recent,
    )
    context = _understanding_context(completion.await_args)
    assert "synthetic-opaque-carrier" not in completion.await_args.args[0][-1]["content"]
    assert context["retained_recent_interactions"][1] == {
        "type": "reasoning", "summary": [{"type": "summary_text", "text": "decision context"}],
    }
    assert recent == original


@pytest.mark.asyncio
async def test_summary_budget_counts_understanding_context_and_marks_pruned_history(completion, monkeypatch):
    config = _config()
    monkeypatch.setenv("SIADA_COMPACT_MODEL", "synthetic-summary-model")
    history = []
    for index in range(10):
        history.extend([
            {"role": "user", "content": f"Historical request {index}"},
            {"role": "assistant", "content": f"Evidence {index}: " + "x" * 900},
        ])
    original = copy.deepcopy(history)
    latest = [{"role": "user", "content": "Only phase one; preserve the latest correction."}]
    budget = 2_500
    await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
        config, history, retained_recent=latest,
        current_instructions="# Scope\nOnly phase one.", budget_tokens=budget,
    )
    call = completion.await_args
    context = _understanding_context(call)
    assert context["retained_recent_interactions"] == latest
    assert 0 < context["replacement_history_omitted_items"] < len(history)
    assert call.args[0][-2] == history[-1]
    assert call.kwargs["model"] == "synthetic-summary-model"
    assert _count_tokens(
        call.kwargs["model"],
        [{"role": "system", "content": call.kwargs["system_instructions"]}] + call.args[0],
    ) <= budget
    assert config.model_name == "gpt-4o"
    assert history == original
    assert "CONTEXT CHECKPOINT COMPACTION" in call.args[0][-1]["content"]


@pytest.mark.asyncio
async def test_understanding_context_over_budget_prevents_summary_call(completion):
    history = [{"role": "user", "content": "earlier task"}]
    with pytest.raises(shared.CompactionError, match="understanding context exceeds"):
        await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
            _config(), history,
            retained_recent=[{"role": "user", "content": "latest correction"}],
            budget_tokens=10,
        )
    completion.assert_not_awaited()
    assert history == [{"role": "user", "content": "earlier task"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", " \n\t", "<context></context>", "<context>\n \t</context>"])
async def test_empty_checkpoints_are_not_accepted(completion, text):
    completion.return_value = _response(text)
    assert await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
        _config(), [{"role": "user", "content": "task"}],
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "plain summary",
    "<context>truncated checkpoint",
    "checkpoint</context>",
    "preface\n<context>checkpoint</context>",
    "<context>checkpoint</context>\nextra",
    "<context>first</context><context>second</context>",
    "<context><context>nested</context></context>",
    "<context/>",
    "```xml\n<context>checkpoint</context>\n```",
])
async def test_malformed_and_truncated_checkpoints_fail_before_replacement(completion, text):
    completion.return_value = _response(text)
    history = [{"role": "user", "content": "task"}]
    with pytest.raises(shared.CompactionError, match="context"):
        await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(_config(), history)
    assert history == [{"role": "user", "content": "task"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "<context>\n# Syntax\nKeep the `<context>` and `</context>` tags.\n</context>",
    '<context>\n# Syntax\n```python\ncheckpoint = "<context>task</context>"\n```\n</context>',
    "<context>\n# Syntax\n~~~xml\n<context>example</context>\n~~~\n</context>",
])
async def test_context_tag_literals_in_markdown_code_preserve_exact_evidence(completion, text):
    completion.return_value = _response(text)
    assert await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
        _config(), [{"role": "user", "content": "Preserve the checkpoint syntax."}],
    ) == text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["incomplete", "in_progress"])
async def test_incomplete_output_is_rejected_even_with_a_closed_context_block(completion, status):
    completion.return_value = _response("<context>apparently complete</context>", status=status)
    with pytest.raises(shared.CompactionError, match="incomplete output"):
        await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
            _config(), [{"role": "user", "content": "task"}],
        )


@pytest.mark.asyncio
async def test_unexpected_tool_output_cannot_be_a_checkpoint(completion):
    completion.return_value = ModelResponse(
        output=[ResponseFunctionToolCall(
            id="synthetic-tool", call_id="synthetic-call", name="unexpected_tool",
            arguments="{}", type="function_call", status="completed",
        )],
        usage=Usage(), response_id="synthetic-unexpected-tool",
    )
    with pytest.raises(shared.CompactionError, match="unexpected non-summary"):
        await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(
            _config(), [{"role": "user", "content": "task"}],
        )


@pytest.mark.asyncio
async def test_cancelled_summary_keeps_caller_history_and_propagates(completion):
    completion.side_effect = asyncio.CancelledError()
    history = [{"role": "user", "content": "task"}]
    with pytest.raises(asyncio.CancelledError):
        await SummarizeWithHeaderCompaction(recent_tokens=1).call_llm_to_compact(_config(), history)
    assert history == [{"role": "user", "content": "task"}]


@pytest.mark.asyncio
async def test_checkpoint_reports_only_final_retained_tail_and_summarizes_removed_groups(completion, monkeypatch):
    strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
    history = [{"role": "user", "content": "original task"}]
    history.extend([
        {"role": "user", "content": "older request"},
        {"role": "assistant", "content": "older answer"},
        {"role": "user", "content": "Only phase one."},
    ])
    for identity in ("old-a", "old-b", "latest"):
        history.extend([
            {"type": "function_call", "call_id": identity, "name": "run_cmd", "arguments": "{}"},
            {"type": "function_call_output", "call_id": identity, "output": f"Evidence for {identity}"},
        ])
    original = copy.deepcopy(history)
    monkeypatch.setattr(strategy, "find_index_after_fraction", lambda **kwargs: 3)
    monkeypatch.setattr(strategy, "_trim_kept_history", lambda messages, *args: [messages[0], *messages[-2:]])
    config = _config()
    config.context_window = 10_000

    result = await strategy.compact(config, history, current_instructions="# Scope\nOnly phase one.")

    assert result.compacted
    context = _understanding_context(completion.await_args)
    assert context["retained_recent_interactions"] == [history[3], *history[-2:]]
    assert "retained_header" not in context
    sent_history = completion.await_args.args[0][:-1]
    assert history[0] in sent_history
    assert strategy.checkpoint_text(result.messages[0]) == result.summary
    assert history[0] not in result.messages
    summarized_calls = {
        item["call_id"] for item in completion.await_args.args[0][:-1]
        if item.get("type") == "function_call"
    }
    assert summarized_calls == {"old-a", "old-b"}
    assert {"old-a", "old-b"}.isdisjoint({
        item["call_id"] for item in result.messages if item.get("type") == "function_call"
    })
    assert history == original


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
@pytest.mark.parametrize("opening", [
    "Implement both phases.",
    "<context>Previous checkpoint: implement both phases.</context>",
])
async def test_repeated_compaction_replaces_opening_and_consolidates_previous_checkpoint(
    completion, monkeypatch, prompt, opening,
):
    strategy = SummarizeWithHeaderCompaction(compaction_prompt=prompt, recent_tokens=1)
    history = [
        {"role": "user", "content": opening},
        {"role": "assistant", "content": "Initial answer."},
        {"role": "user", "content": "Earlier work."},
        {"role": "assistant", "content": "Verified the earlier version."},
        {"role": "user", "content": "Correction: phase one only; changed after verification."},
        {"type": "function_call", "call_id": "latest", "name": "run_cmd", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "latest", "output": "exit=1; UNKNOWN_FIELD"},
    ]
    original = copy.deepcopy(history)
    recent = history[-3:]
    summaries = [
        "<context>Phase one only; current changes remain unverified.</context>",
        "<context>Consolidated checkpoint: phase one only; resolve UNKNOWN_FIELD.</context>",
    ]
    completion.side_effect = [_response(summary) for summary in summaries]
    monkeypatch.setattr(strategy, "find_index_after_fraction", lambda history, fraction: len(history) - 3)

    first = await strategy.compact(_config(), history)
    second = await strategy.compact(_config(), first.messages)

    assert first.compacted and second.compacted
    assert completion.await_args_list[0].args[0][:-1] == history[:-3]
    second_source = completion.await_args_list[1].args[0][:-1]
    assert _understanding_context(completion.await_args_list[1])["previous_checkpoints"] == [summaries[0][9:-10]]
    assert history[0] not in second_source
    for result, summary in zip((first, second), summaries):
        assert strategy.checkpoint_text(result.messages[0]) == summary
        assert result.messages[-3:] == recent
        assert history[0] not in result.messages
        assert history[1] not in result.messages
        assert sum(strategy.checkpoint_kind(item) == "checkpoint" for item in result.messages) == 1
    assert first.messages[0] not in second.messages
    for call in completion.await_args_list:
        understanding = _understanding_context(call)
        assert "retained_header" not in understanding
        assert understanding["retained_recent_interactions"] == recent
    assert history == original


@pytest.mark.asyncio
async def test_single_old_message_can_be_replaced_without_a_fixed_header(completion, monkeypatch):
    strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
    history = [
        {"role": "user", "content": "Old direction."},
        {"role": "user", "content": "Current correction."},
        {"type": "function_call", "call_id": "latest", "name": "run_cmd", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "latest", "output": "current evidence"},
    ]
    monkeypatch.setattr(strategy, "find_index_after_fraction", lambda **kwargs: 1)

    result = await strategy.compact(_config(), history)

    assert result.compacted
    assert completion.await_args.args[0][:-1] == history[:1]
    assert strategy.checkpoint_text(result.messages[0]) == result.summary
    assert history[0] not in result.messages
    assert result.messages[-3:] == history[1:]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_summary", ["", "<context>truncated"])
async def test_invalid_checkpoint_does_not_remove_opening_messages(completion, invalid_summary):
    strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
    history = []
    for index in range(8):
        history.extend([
            {"role": "user", "content": f"Request {index}"},
            {"role": "assistant", "content": f"Answer {index}"},
        ])
    original = copy.deepcopy(history)
    completion.return_value = _response(invalid_summary)

    if invalid_summary:
        with pytest.raises(shared.CompactionError):
            await strategy.compact(_config(), history)
    else:
        result = await strategy.compact(_config(), history)
        assert not result.compacted and result.messages is history
    assert history == original
    assert history[0] in completion.await_args.args[0][:-1]


def test_replacement_partition_preserves_identical_message_occurrences():
    first = {"role": "user", "content": "same"}
    replaced = {"role": "user", "content": "same"}
    retained = {"role": "user", "content": "same"}
    history = [first, replaced, retained]
    result = shared.CompactionStrategy._history_to_replace(history, [retained])
    assert len(result) == 2
    assert result[0] is first
    assert result[1] is replaced


@pytest.mark.asyncio
async def test_concurrent_subagent_filters_keep_prompt_and_understanding_context_isolated(completion, monkeypatch):
    from siada.tools.agent import sub_agent_compaction_filter as subagent

    monkeypatch.setattr(subagent, "calculate_tokens", _count_tokens)
    monkeypatch.setattr(
        subagent, "token_counting_info_from_config",
        lambda config: TokenCountingInfo(config.model_name, "chat"),
    )
    config = _config()
    config.context_window = 10_000
    filters = []
    sessions = []
    for prompt in ("generic", "gpt"):
        session = subagent.InMemorySession()
        history = [{"role": "user", "content": f"Original {prompt} task"}]
        for index in range(8):
            history.extend([
                {"role": "user", "content": f"{prompt} request {index}"},
                {"role": "assistant", "content": f"{prompt} evidence {index}: " + "x" * 900},
            ])
        history.append({"role": "user", "content": f"Latest {prompt} correction"})
        await session.add_items(history)
        sessions.append(session)
        filters.append(subagent.make_sub_agent_compaction_filter(config, session, compaction_prompt=prompt))

    async def complete(input, **kwargs):
        await asyncio.sleep(0)
        prompt = "gpt" if "CONTEXT CHECKPOINT COMPACTION" in input[-1]["content"] else "generic"
        return _response(f"<context>Continue {prompt} task.</context>")

    completion.side_effect = complete
    results = await asyncio.gather(*[
        filter_(SimpleNamespace(model_data=SimpleNamespace(input=[], instructions=f"# Current {prompt} constraints")))
        for filter_, prompt in zip(filters, ("generic", "gpt"))
    ])

    for result, session, prompt in zip(results, sessions, ("generic", "gpt")):
        assert subagent._STRATEGY.checkpoint_text(result.input[0]) == f"<context>Continue {prompt} task.</context>"
        assert result.input == await session.get_items()
        own_calls = [
            call for call in completion.await_args_list
            if _understanding_context(call)["current_instructions"] == f"# Current {prompt} constraints"
        ]
        assert len(own_calls) == 1
        assert {"role": "user", "content": f"Latest {prompt} correction"} in _understanding_context(
            own_calls[0]
        )["retained_recent_interactions"]
    assert subagent._STRATEGY.compaction_prompt == "generic"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_type", ["function", "apply_patch", "custom_tool"])
@pytest.mark.parametrize("width", [1, 3])
async def test_summary_pruning_keeps_complete_latest_groups_and_current_request(completion, tool_type, width):
    request = {"role": "user", "content": "Correction: only phase one; do not publish."}
    history = [request]
    for group in range(12):
        for member in range(width):
            identity = f"group-{group}-{member}"
            call = {"type": f"{tool_type}_call", "call_id": identity}
            if tool_type == "function":
                call.update(name="run_cmd", arguments="{}")
            elif tool_type == "apply_patch":
                call.update(status="completed", operation={"type": "update_file", "path": "sample.py", "diff": "@@"})
            else:
                call.update(name="custom", input="synthetic input")
            history.append(call)
        history.extend([
            {"type": f"{tool_type}_call_output", "call_id": f"group-{group}-{member}", "output": "x" * 500}
            for member in reversed(range(width))
        ])
    original = copy.deepcopy(history)
    strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
    budget = 2_800
    await strategy.call_llm_to_compact(_config(), history, budget_tokens=budget)
    sent = completion.await_args.args[0][:-1]
    context = _understanding_context(completion.await_args)
    assert sent[0] == request
    assert context["replacement_history_omitted_items"] > 0
    calls = {item["call_id"] for item in sent if item.get("type") == f"{tool_type}_call"}
    outputs = {item["call_id"] for item in sent if item.get("type") == f"{tool_type}_call_output"}
    assert calls == outputs
    assert {f"group-11-{member}" for member in range(width)} <= calls
    assert len(calls) % width == 0
    assert _count_tokens("gpt-4o", [
        {"role": "system", "content": completion.await_args.kwargs["system_instructions"]},
        *completion.await_args.args[0],
    ]) <= budget
    assert history == original


@pytest.mark.asyncio
async def test_im_preprocessing_omission_is_reported_without_changing_recent_history(completion, monkeypatch):
    history = []
    for index in range(12):
        history.extend([
            {"role": "user", "content": f"Request {index}"},
            {"role": "assistant", "content": f"Answer {index}"},
        ])
    strategy = TurnPruneSummaryCompaction(recent_tokens=1)
    recent, replaced = strategy.select_recent_history(history, _config())
    result = await strategy.compact(_config(), history)
    assert result.compacted
    context = _understanding_context(completion.await_args)
    assert context["replacement_history_omitted_items"] == 0
    assert completion.await_args.args[0][:-1] == replaced
    assert result.messages[-len(recent):] == recent
    assert all(item in recent for item in context["retained_recent_interactions"])
    assert context["retained_recent_omitted_items"] == len(recent) - len(context["retained_recent_interactions"])
