"""Keep retained images native throughout summary projection and admission."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agents.models.chatcmpl_converter import Converter
from openai.types.responses import ResponseInputMessageItem

from siada.agent_hub.context_filter import compaction_strategy as shared
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.context_filter.turn_prune_compaction_strategy import TurnPruneSummaryCompaction
from siada.provider.token_counting import TokenCountingInfo
from tests.agent_hub.context_filter.test_compaction_task_continuity import _response
from tests.session.baseline.conftest import baseline


def inline_image(padding: int = 0) -> dict:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    # Synthetic trailing bytes increase payload size without changing dimensions.
    encoded = base64.b64encode(png + b"synthetic-image-padding" * padding).decode("ascii")
    return {"type": "input_image", "image_url": "data:image/png;base64," + encoded, "detail": "low"}


def request(image: dict, text: str = "Continue implementing the attached design.") -> dict:
    return {"role": "user", "content": [{"type": "input_text", "text": text}, image]}


def prompt_text(content: str | list) -> str:
    return content if isinstance(content, str) else content[0]["text"]


def understanding_context(content: str | list) -> dict:
    return json.loads(prompt_text(content).split("\n# Understanding Context\n", 1)[1])


@pytest.fixture
def completion(baseline, monkeypatch):
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setattr(
        shared, "token_counting_info_from_config",
        lambda config, **kwargs: TokenCountingInfo(
            kwargs.get("model_name", config.model_name), getattr(config, "protocol", "chat"),
        ),
    )
    client = AsyncMock(return_value=_response("<context>Continue the retained design request.</context>"))
    monkeypatch.setattr(shared, "one_shot_completion", client)
    return client


@pytest.mark.parametrize("field", ["content", "output"])
@pytest.mark.parametrize("image", [
    inline_image(),
    {"type": "input_image", "image_url": "https://synthetic.invalid/design.png", "detail": "low"},
    {"type": "input_image", "file_id": "synthetic-image-file", "detail": "auto"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,c3ludGhldGlj", "detail": "low"}},
    {"type": "image_url", "image_url": "data:image/png;base64,c3ludGhldGlj", "detail": "low"},
], ids=["inline", "url", "file", "legacy", "legacy-string"])
def test_image_payloads_are_referenced_in_json_and_attached_in_order(field, image):
    item = {"role": "user", field: [{"type": "input_text", "text": "Preserve this constraint."}, image]}
    original = copy.deepcopy(item)
    content = TurnPruneSummaryCompaction()._build_compaction_user_prompt(
        retained_recent=[item], current_instructions="# Scope\nDo not publish.", compaction_prompt="generic",
    )

    assert isinstance(content, list)
    context = understanding_context(content)
    excerpt = context["retained_recent_interactions"][0][field]
    assert excerpt[0] == item[field][0]
    assert "Retained image 1" in json.dumps(excerpt[1])
    assert "understanding" in json.dumps(excerpt[1])
    assert "image_url" not in prompt_text(content) and "synthetic-image-file" not in prompt_text(content)
    if image["type"] == "input_image":
        expected = image
    elif isinstance(image["image_url"], str):
        expected = {"type": "input_image", "image_url": image["image_url"], "detail": image["detail"]}
    else:
        expected = {
            "type": "input_image", "image_url": image["image_url"]["url"], "detail": image["image_url"]["detail"],
        }
    assert content[1:] == [expected]
    assert context["current_instructions"] == "# Scope\nDo not publish."
    assert item == original


def test_sdk_message_images_keep_order_and_provider_metadata_stays_out_of_excerpt():
    first, second = inline_image(), inline_image(1)
    message = ResponseInputMessageItem.model_validate({
        **request(first), "id": "synthetic-input", "type": "message", "status": "completed",
    })
    tool_output = {
        "type": "function_call_output", "call_id": "synthetic-call", "output": [second],
        "provider_data": {"private": "synthetic-provider-carrier"},
    }
    original = copy.deepcopy((message, tool_output))
    content = SummarizeWithHeaderCompaction()._build_compaction_user_prompt(
        retained_recent=[message, tool_output], current_instructions=None, compaction_prompt="gpt",
    )

    assert isinstance(content, list)
    assert content[1] == message.model_dump(mode="json")["content"][1]
    assert content[2] == second
    assert "Retained image 1" in prompt_text(content) and "Retained image 2" in prompt_text(content)
    assert "synthetic-provider-carrier" not in prompt_text(content)
    assert (message, tool_output) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_type", [SummarizeWithHeaderCompaction, TurnPruneSummaryCompaction])
@pytest.mark.parametrize(("model", "protocol"), [
    ("gpt-4o", "chat"), ("tencent-deepseek-v4.1-flash-1017", "chat"), ("gpt-5.4", "responses"),
    ("gemini-3.5-flash", "gemini"),
])
async def test_large_retained_image_compacts_with_native_budget_and_unchanged_source(
    completion, strategy_type, model, protocol,
):
    image = inline_image(80_000)
    latest = request(image)
    history = [
        {"role": "user", "content": "Earlier scope, superseded by the design."}, latest,
        {"type": "function_call", "call_id": "latest", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "latest", "output": "Current implementation evidence."},
    ]
    original = copy.deepcopy(history)
    config = SimpleNamespace(model_name=model, provider="synthetic", context_window=100_000, protocol=protocol)
    info = TokenCountingInfo(model, protocol)
    strategy = strategy_type(recent_tokens=1)

    result = await strategy.compact(
        config, history, fixed_overhead_tokens=2_000,
        current_instructions="# Scope\nImplement only phase one.", counting_info=info,
    )

    assert result.compacted
    completion.assert_awaited_once()
    call = completion.await_args
    content = call.args[0][-1]["content"]
    assert isinstance(content, list) and content[1:] == [image]
    assert len(prompt_text(content)) < 10_000
    assert "base64," not in prompt_text(content)
    assert understanding_context(content)["retained_recent_interactions"][0]["content"][0] == latest["content"][0]
    admitted = [{"role": "system", "content": call.kwargs["system_instructions"]}] + call.args[0]
    assert shared.calculate_tokens(model, admitted, counting_info=info) < 75_000
    assert result.messages[-3:] == history[1:]
    assert history == original
    if protocol == "chat":
        converted = Converter.items_to_messages(call.args[0], model=model)
        assert converted[-1]["content"][1] == {
            "type": "image_url", "image_url": {"url": image["image_url"], "detail": "low"},
        }


@pytest.mark.asyncio
async def test_history_pruning_rebuilds_the_same_native_image_attachments(completion):
    image = inline_image(80_000)
    recent = [request(image)]
    history = []
    for index in range(20):
        history.extend([
            {"role": "user", "content": f"Earlier request {index}."},
            {"role": "assistant", "content": "Historical evidence " * 500},
        ])
    original = copy.deepcopy((history, recent))
    config = SimpleNamespace(model_name="gpt-4o", provider="synthetic", context_window=100_000)
    budget = 4_000

    summary = await TurnPruneSummaryCompaction().call_llm_to_compact(
        config, history, retained_recent=recent, budget_tokens=budget,
    )

    assert summary is not None
    completion.assert_awaited_once()
    call = completion.await_args
    content = call.args[0][-1]["content"]
    assert isinstance(content, list) and content[1:] == [image]
    context = understanding_context(content)
    assert 0 < context["replacement_history_omitted_items"] < len(history)
    admitted = [{"role": "system", "content": call.kwargs["system_instructions"]}] + call.args[0]
    assert shared.calculate_tokens("gpt-4o", admitted, counting_info=TokenCountingInfo("gpt-4o")) <= budget
    assert (history, recent) == original


@pytest.mark.asyncio
async def test_native_image_cost_is_included_in_overhead_admission(completion):
    config = SimpleNamespace(model_name="gpt-4o", provider="synthetic", context_window=100_000)
    strategy = SummarizeWithHeaderCompaction()
    recent = [request(inline_image())]
    content = strategy._build_compaction_user_prompt(
        retained_recent=recent, current_instructions=None, compaction_prompt="generic",
    )
    system = {"role": "system", "content": strategy._get_compaction_system_prompt()}
    native_cost = shared.calculate_tokens("gpt-4o", [system, {"role": "user", "content": content}])
    text_cost = shared.calculate_tokens("gpt-4o", [system, {"role": "user", "content": prompt_text(content)}])
    assert native_cost > text_cost

    with pytest.raises(shared.CompactionError, match="understanding context exceeds"):
        await strategy.call_llm_to_compact(
            config, [{"role": "user", "content": "Earlier task."}],
            retained_recent=recent, budget_tokens=native_cost - 1,
        )
    completion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "cancelled", "empty"])
async def test_failed_summary_can_retry_without_mutating_retained_images(completion, failure):
    image = inline_image(80_000)
    history = [{"role": "user", "content": "Earlier task."}, request(image)]
    original = copy.deepcopy(history)
    config = SimpleNamespace(model_name="gpt-4o", provider="synthetic", context_window=100_000)
    strategy = TurnPruneSummaryCompaction(recent_tokens=1)
    failed = {
        "exception": RuntimeError("Synthetic summary failure"),
        "cancelled": asyncio.CancelledError(),
        "empty": _response(""),
    }[failure]
    completion.side_effect = [failed, _response("<context>Retry the retained design.</context>")]

    if isinstance(failed, BaseException):
        with pytest.raises(type(failed)):
            await strategy.compact(config, history)
    else:
        first = await strategy.compact(config, history)
        assert not first.compacted and first.messages is history
    assert history == original

    result = await strategy.compact(config, history)

    assert result.compacted and result.messages[-1] == history[-1]
    assert completion.await_count == 2
    for call in completion.await_args_list:
        content = call.args[0][-1]["content"]
        assert isinstance(content, list) and content[1:] == [image]
        assert content[1] is not image
    assert history == original


@pytest.mark.asyncio
async def test_concurrent_summary_calls_do_not_share_image_attachments(completion):
    config = SimpleNamespace(model_name="gpt-4o", provider="synthetic", context_window=100_000)
    strategy = TurnPruneSummaryCompaction()
    images = [inline_image(), inline_image(1)]
    requests = []
    both_entered = asyncio.Event()

    async def summarize(input, **kwargs):
        requests.append(copy.deepcopy(input))
        if len(requests) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2)
        return _response("<context>Current synthetic request.</context>")

    completion.side_effect = summarize
    results = await asyncio.gather(*(
        strategy.call_llm_to_compact(
            config, [{"role": "user", "content": "Earlier task."}],
            retained_recent=[request(image, f"Current design {index}.")], budget_tokens=75_000,
        )
        for index, image in enumerate(images)
    ))

    assert all(results) and completion.await_count == 2
    for index, items in enumerate(requests):
        content = items[-1]["content"]
        assert isinstance(content, list) and content[1:] == [images[index]]
        assert f"Current design {index}." in prompt_text(content)
