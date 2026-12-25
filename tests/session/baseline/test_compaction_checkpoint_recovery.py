"""Checkpoint failures and retries through real prepared session entrypoints."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents import Agent, ModelResponse, function_tool

from siada.agent_hub.context_filter import api_message_transfer_filter as transfer
from siada.agent_hub.context_filter import compaction_strategy as shared
from siada.agent_hub.context_filter import compaction_threshold as threshold
from siada.provider import provider_factory
from siada.provider.token_counting import TokenCountingInfo
from siada.services.siada_runner import SiadaRunner
from siada.support.slash_commands import SlashCommands
from tests.session.baseline.test_default_context_cutover import run_default


_REAL_TRY_COMPACT = transfer.ApiMessageTransferFilter._try_compact_real_api_messages


@pytest.fixture(autouse=True)
def small_retention_budget(monkeypatch):
    from siada.agent_hub.context_filter import recent_history

    original = recent_history.retention_budget
    monkeypatch.setattr(
        recent_history, "retention_budget",
        lambda window, overhead=0, configured=None: original(window, overhead, configured=1),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstreamed", "streamed"])
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
@pytest.mark.parametrize("invalid_summary", [
    "",
    "<context> \n </context>",
    "<context>truncated",
    "<context>first</context><context>second</context>",
])
async def test_invalid_checkpoint_is_not_published_and_retry_commits_once(
    baseline, monkeypatch, stream, prompt, invalid_summary,
):
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_try_compact_real_api_messages", _REAL_TRY_COMPACT)
    monkeypatch.setattr(
        provider_factory, "get_provider",
        lambda _: SimpleNamespace(get_token_counting_info=TokenCountingInfo),
    )
    session = baseline.session()
    config = session.siada_config.llm_config
    config.model_name = "gpt-4o" if prompt == "gpt" else "synthetic-model"
    config.provider = "synthetic"
    config.context_window = 100_000
    monkeypatch.setattr(threshold, "COMPACTION_HEADROOM_TOKENS", config.context_window)
    store = session.openai_session
    original = [
        {"role": "user", "content": "Implement both phases."},
        baseline.text("Start with the existing design.", "header").model_dump(),
    ]
    for index in range(8):
        original.extend([
            {"role": "user", "content": f"Earlier work {index}: " + "old context " * 1_100},
            baseline.text(f"Evidence {index}", f"old-{index}").model_dump(),
        ])
    correction = {"role": "user", "content": "仅实现第一阶段，不要发布。测试后还改过代码，尚未重新验证。"}
    original.append(correction)
    await store.add_items(original)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    valid_summary = "<context>\n# 当前任务\n仅实现第一阶段；不要发布。当前代码尚未重新验证。\n</context>"
    responses = [
        ModelResponse(output=[baseline.text(text, f"checkpoint-{index}")],
                      usage=baseline.usage(), response_id=f"summary-{index}")
        for index, text in enumerate((invalid_summary, valid_summary))
    ]
    completion = AsyncMock(side_effect=responses)
    monkeypatch.setattr(shared, "one_shot_completion", completion)

    first_model = baseline.model(session, [[baseline.text("first continuation", "first-final")]])
    await run_default(baseline, session, first_model, stream=stream, context=context, input=[])

    sent_first = first_model.requests[0]["input"]
    assert "trimmed without a summary" in shared.CompactionStrategy.checkpoint_text(sent_first[0])
    assert correction in sent_first and original[0] not in sent_first
    after_failure = store.get_context_snapshot_sync()["items"]
    assert after_failure[:len(sent_first)] == sent_first
    assert await store.get_history_items() == first_model.requests[0]["history"] + [
        baseline.text("first continuation", "first-final").model_dump(exclude_unset=True),
    ]
    assert not any(item.get("content") == invalid_summary for item in after_failure)

    second_model = baseline.model(session, [[baseline.text("second continuation", "second-final")]])
    await run_default(baseline, session, second_model, stream=stream, context=context, input=[])

    committed = store.get_context_snapshot_sync()["items"]
    assert sum(shared.CompactionStrategy.checkpoint_kind(item) == "checkpoint" for item in committed) == 1
    assert shared.CompactionStrategy.checkpoint_text(committed[0]) == valid_summary
    checkpoint = committed[0]
    assert checkpoint in second_model.requests[0]["input"]
    assert correction in second_model.requests[0]["input"]
    assert committed[0] == checkpoint
    assert original[0] not in committed
    assert original[1] not in committed
    assert original[0] in completion.await_args_list[0].args[0][:-1]
    assert original[0] not in completion.await_args_list[1].args[0][:-1]
    assert (await store.get_history_items())[:len(original)] == original
    assert checkpoint not in await store.get_history_items()
    assert completion.await_count == 2
    assert not (store.session_folder / "api_messages.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstreamed", "streamed"])
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
async def test_summary_overhead_over_budget_uses_basic_trim_without_a_summary_call(
    baseline, monkeypatch, stream, prompt,
):
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_try_compact_real_api_messages", _REAL_TRY_COMPACT)
    monkeypatch.setattr(
        provider_factory, "get_provider",
        lambda _: SimpleNamespace(get_token_counting_info=TokenCountingInfo),
    )
    session = baseline.session()
    config = session.siada_config.llm_config
    config.model_name = "gpt-4o" if prompt == "gpt" else "synthetic-model"
    config.provider, config.context_window = "synthetic", 500
    store = session.openai_session
    original = [{"role": "user", "content": "Original task"}]
    for index in range(8):
        original.extend([
            {"role": "user", "content": f"Older work {index}: " + "x" * 700},
            baseline.text(f"Evidence {index}", f"old-budget-{index}").model_dump(),
        ])
    original.append({"role": "user", "content": "Only phase one; do not publish."})
    await store.add_items(original)
    await store.migrate_legacy_context(allow_history_only=True)
    completion = AsyncMock()
    monkeypatch.setattr(shared, "one_shot_completion", completion)
    model = baseline.model(session, [[baseline.text("continued", "budget-final")]])

    await run_default(baseline, session, model, stream=stream, input=[])

    completion.assert_not_awaited()
    sent = model.requests[0]["input"]
    assert "trimmed without a summary" in sent[0]["content"][0]["text"]
    assert original[-1] in sent and original[0] not in sent
    assert store.get_context_snapshot_sync()["items"][:len(sent)] == sent
    assert (await store.get_history_items())[:len(original)] == original


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "oceanbase-claude-fable-5-2"])
async def test_manual_compaction_uses_current_instructions_without_tools(baseline, monkeypatch, model_name):
    @function_tool
    def read_evidence(path: str) -> str:
        return path

    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setattr(
        provider_factory, "get_provider",
        lambda _: SimpleNamespace(get_token_counting_info=TokenCountingInfo),
    )
    session = baseline.session()
    config = session.siada_config.llm_config
    config.model_name, config.provider, config.context_window = model_name, "synthetic", 100_000
    store = session.openai_session
    original = [{"role": "user", "content": "Original task"}]
    for index in range(8):
        original.extend([
            {"role": "user", "content": f"Older work {index}: " + "x" * 700},
            baseline.text(f"Evidence {index}", f"manual-{index}").model_dump(),
        ])
    original.append({"role": "user", "content": "Only phase one."})
    for call_id in ("previous", "latest"):
        original.extend([
            {"type": "function_call", "call_id": call_id, "name": "read_evidence", "arguments": "{}"},
            {"type": "function_call_output", "call_id": call_id, "output": "Synthetic evidence"},
        ])
    await store.add_items(original)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    instructions = "# Current Constraints\nOnly phase one. Do not publish."
    cached_agent = Agent(name="manual", instructions=instructions, tools=[read_evidence])
    monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: cached_agent})
    monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
    completion = AsyncMock(return_value=ModelResponse(
        output=[baseline.text("<context>Only phase one.</context>")],
        usage=baseline.usage(), response_id="manual-summary",
    ))
    monkeypatch.setattr(shared, "one_shot_completion", completion)
    io = MagicMock()

    SlashCommands(io=io).cmd_compact(session, "")

    assert not io.print_error.called
    completion.assert_awaited_once()
    assert any(item.get("call_id") == "previous" for item in completion.await_args.args[0])
    assert "tools" not in completion.await_args.kwargs
    understanding = json.loads(
        completion.await_args.args[0][-1]["content"].split("\n# Understanding Context\n", 1)[1],
    )
    assert understanding["current_instructions"] == instructions
    assert understanding["current_instructions_available"] is True
    assert shared.CompactionStrategy.checkpoint_text(store.get_context_snapshot_sync()["items"][0]) == "<context>Only phase one.</context>"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
async def test_native_summary_replays_signed_replacement_groups_without_retaining_opening(monkeypatch, prompt):
    from google.genai import types
    from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
    from siada.provider import one_shot
    from siada.provider.gemini import GeminiModel
    from siada.provider.gemini.stream_handler import GeminiResponseAssembly
    from siada.provider.gemini.transport import GeminiTransport

    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    origin = {"provider": "google", "model": "gemini-3.5-flash", "backend": "gemini_api"}
    history = [{"role": "user", "content": "Original task"}]
    for turn in range(9):
        assembly = GeminiResponseAssembly(origin)
        assembly.add(types.GenerateContentResponse.model_validate({
            "candidates": [{"content": {"role": "model", "parts": [
                {"text": f"Evidence {turn}", "thoughtSignature": "dGV4dA=="},
                {"functionCall": {"name": "lookup", "args": {"turn": turn}}, "thoughtSignature": "dG9vbA=="},
            ]}, "finishReason": "STOP"}],
        }))
        items = [item.model_dump(mode="json", exclude_unset=True) for item in assembly.finalize()]
        history.extend(items)
        history.append({"type": "function_call_output", "call_id": items[-1]["call_id"], "output": f"Result {turn}"})
    history.append({"role": "user", "content": "Correction: only phase one."})
    original = copy.deepcopy(history)

    class Transport(GeminiTransport):
        def __init__(self):
            super().__init__()
            self.requests = []

        async def generate(self, model, contents, config):
            self.requests.append(copy.deepcopy(contents))
            return types.GenerateContentResponse.model_validate({
                "candidates": [{"content": {"role": "model", "parts": [
                    {"text": "<context>Continue phase one.</context>"},
                ]}, "finishReason": "STOP"}],
            })

        async def stream(self, model, contents, config):
            yield await self.generate(model, contents, config)

    transport = Transport()
    model = GeminiModel("gemini-3.5-flash", transport=transport)
    provider = SimpleNamespace(
        get_model=lambda _: model,
        get_token_counting_info=lambda name: TokenCountingInfo(name, "gemini"),
    )
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: provider)
    monkeypatch.setattr(one_shot, "get_provider", lambda _: provider)
    config = SimpleNamespace(model_name="gemini-3.5-flash", provider="synthetic", context_window=100_000)

    result = await SummarizeWithHeaderCompaction(compaction_prompt=prompt, recent_tokens=1).compact(
        config, history, current_instructions="# Scope\nOnly phase one.",
    )

    assert result.compacted and result.summary == "<context>Continue phase one.</context>"
    assert history == original
    assert len(transport.requests) == 1
    calls = [part for content in transport.requests[0] for part in content.parts if part.function_call]
    assert calls and all(part.thought_signature == b"tool" for part in calls)
    assert shared.CompactionStrategy.checkpoint_text(result.messages[0]) == result.summary
    assert original[0] not in result.messages
    assert original[1] not in result.messages
    assert "Original task" in json.dumps([content.model_dump(mode="json") for content in transport.requests[0]])
    assert original[-1] in result.messages
