"""Contracts for hidden DeepSeek reminders and their existing lifecycle."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.agent_hub.hooks.processors.model_hallucination_suppression_processor import (
    ModelHallucinationSuppressionProcessor,
)
from siada.foundation.code_agent_context import CodeAgentContext
from siada.services.memory.holographic.marker import wrap_user_input
from siada.support.message_classifier import format_native_items_for_display


def _make_context(model_name: str | None, call_count: int = 0) -> CodeAgentContext:
    context = CodeAgentContext()
    context.session = SimpleNamespace(
        siada_config=SimpleNamespace(llm_config=SimpleNamespace(model_name=model_name)),
        state=SimpleNamespace(
            hallucination_suppression_state={"llm_call_count": call_count},
            openai_session=SimpleNamespace(add_items=AsyncMock()),
        ),
    )
    return context


async def _run(processor, context, items):
    await processor.on_llm_start(SimpleNamespace(context=context), None, None, items)


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", [
    "kivy-deepseek-v4-flash",
    "kivy-deepseek-v4-flash-0731",
    "baidu-deepseek-v4-flash-0731",
])
async def test_target_model_gets_hidden_user_reminder(model_name):
    context = _make_context(model_name)
    human_input = {"role": "user", "content": "Review the synthetic change"}
    items = [human_input]

    await _run(ModelHallucinationSuppressionProcessor(), context, items)

    assert len(items) == 2
    reminder = items[-1]
    assert reminder["role"] == "user"
    assert reminder["content"] == (
        "<system-reminder>\n"
        "Do not repeat the same action unchanged. Vary the tool arguments or "
        "method, inspect the latest result, or ask the user for the missing "
        "information and avoid repeating the same output.\n"
        "</system-reminder>"
    )
    assert wrap_user_input(reminder["content"]) == reminder["content"]
    assert context.pending_hallucination_reminder_items == [reminder]
    assert context.pending_hallucination_reminder_items[0] is not reminder
    assert format_native_items_for_display(items) == [human_input]


@pytest.mark.asyncio
@pytest.mark.parametrize(("call_count", "expected_reminders"), [(1, 0), (9, 0), (10, 1)])
async def test_reminder_interval_is_unchanged(call_count, expected_reminders):
    context = _make_context("kivy-deepseek-v4-flash", call_count)
    items = []

    await _run(ModelHallucinationSuppressionProcessor(), context, items)

    assert len(items) == expected_reminders
    assert context.session.state.hallucination_suppression_state["llm_call_count"] == call_count + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["synthetic-other-model", None])
async def test_other_models_do_not_get_reminders(model_name):
    context = _make_context(model_name)
    items = []

    await _run(ModelHallucinationSuppressionProcessor(), context, items)

    assert items == []
    assert context.pending_hallucination_reminder_items == []


@pytest.mark.asyncio
async def test_legacy_end_hook_persists_wrapped_reminder_once():
    context = _make_context("kivy-deepseek-v4-flash")
    processor = ModelHallucinationSuppressionProcessor()
    items = []
    await _run(processor, context, items)
    reminder = items[0]

    await processor.on_llm_end(SimpleNamespace(context=context), None, None)
    await processor.on_llm_end(SimpleNamespace(context=context), None, None)

    context.session.state.openai_session.add_items.assert_awaited_once_with([reminder])
    assert context.pending_hallucination_reminder_items == []


@pytest.mark.asyncio
async def test_uncommitted_reminder_replays_without_rewrapping_or_advancing_counter():
    context = _make_context("kivy-deepseek-v4-flash")
    processor = ModelHallucinationSuppressionProcessor()
    items = []
    await _run(processor, context, items)
    context.runtime_session = SimpleNamespace()
    retried_items = []

    await _run(processor, context, retried_items)

    assert retried_items == items
    assert retried_items[0] is not items[0]
    assert retried_items[0]["content"].count("<system-reminder>") == 1
    assert context.session.state.hallucination_suppression_state["llm_call_count"] == 1


@pytest.mark.asyncio
async def test_main_agent_replays_legacy_uncommitted_reminder_after_cutover():
    context = _make_context("kivy-deepseek-v4-flash")
    processor = ModelHallucinationSuppressionProcessor()
    items = []
    await _run(processor, context, items)
    context.runtime_session = SimpleNamespace()
    retried_items = []

    await processor.on_llm_start(
        SimpleNamespace(context=context), SimpleNamespace(name="CodeGenAgent"), None, retried_items,
    )

    assert retried_items == items
    assert context.pending_hallucination_reminder_items == items
    assert context.session.state.hallucination_suppression_state["llm_call_count"] == 1