"""The memory scheduler is only built when the memory master switch is ON.

Building the scheduler lazily imports the memory service stack, including
optional tokenizer dependencies. With ``memory.enabled: false`` the filters
must skip the build entirely so a missing dependency never logs a build
failure on every request.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from siada.agent_hub.context_filter import effective_context_filter as effective_module
from siada.agent_hub.context_filter.api_message_transfer_filter import (
    ApiMessageTransferFilter,
)
from siada.agent_hub.context_filter.effective_context_filter import (
    effective_context_filter,
)


def _context(memory_tools_enabled: bool):
    return SimpleNamespace(
        session_id="sess-memory-switch",
        auto_compact=True,
        memory_tools_enabled=memory_tools_enabled,
        root_dir=None,
        runtime_session=None,
        model_run_config=SimpleNamespace(model_name="synthetic-model", context_window=128_000),
        task_message_state=SimpleNamespace(set_real_messages=Mock()),
    )


def _patch_scheduler(monkeypatch, scheduler):
    get_scheduler = Mock(return_value=scheduler)
    monkeypatch.setattr(
        "siada.services.memory.memory_update.get_memory_scheduler", get_scheduler,
    )
    return get_scheduler


def _patch_effective_path(monkeypatch):
    monkeypatch.setattr(
        ApiMessageTransferFilter,
        "_resolve_effective_context_window",
        lambda self, context: None,
    )

    async def compact_with_fallback(
        self, context, agent, original, tokens_count, instructions, *, tools=None, path="automatic",
    ):
        return original, instructions, None

    monkeypatch.setattr(
        ApiMessageTransferFilter, "compact_with_fallback", compact_with_fallback,
    )

    def estimate(context, agent, input_items, instructions, diagnostics):
        diagnostics.update(token_mode="synthetic", protocol="synthetic")
        return 10

    monkeypatch.setattr(effective_module, "estimate_request_tokens", estimate)


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_tools_enabled", [False, True])
async def test_effective_context_filter_respects_memory_master_switch(
    monkeypatch, memory_tools_enabled,
):
    _patch_effective_path(monkeypatch)
    scheduler = SimpleNamespace(run=AsyncMock())
    get_scheduler = _patch_scheduler(monkeypatch, scheduler)
    context = _context(memory_tools_enabled)
    model_data = SimpleNamespace(input=[{"role": "user", "content": "hi"}], instructions="inst")
    data = SimpleNamespace(
        model_data=model_data, agent=SimpleNamespace(tools=None), context=context,
    )

    await effective_context_filter(data)

    if memory_tools_enabled:
        get_scheduler.assert_called_once_with(context.session_id)
        scheduler.run.assert_awaited_once()
    else:
        get_scheduler.assert_not_called()
        scheduler.run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_tools_enabled", [False, True])
async def test_legacy_filter_respects_memory_master_switch(
    monkeypatch, memory_tools_enabled,
):
    messages = [
        {"role": "user", "content": "first turn"},
        {"role": "assistant", "content": "first answer"},
    ]
    context = _context(memory_tools_enabled)
    filter_ = ApiMessageTransferFilter()
    monkeypatch.setattr(filter_, "_resolve_effective_context_window", lambda _: None)
    monkeypatch.setattr(
        filter_,
        "_build_real_message_state",
        AsyncMock(return_value=(messages, 100, len(messages), "signature")),
    )

    async def compact_with_fallback(
        context, agent, original, tokens_count, instructions, *, tools=None, path="automatic",
    ):
        return original, instructions, None

    monkeypatch.setattr(filter_, "compact_with_fallback", compact_with_fallback)
    monkeypatch.setattr(filter_, "_sync_api_message_to_file", Mock())
    scheduler = SimpleNamespace(run=AsyncMock())
    get_scheduler = _patch_scheduler(monkeypatch, scheduler)
    model_data = SimpleNamespace(input=messages, instructions="inst")

    await filter_.filter(model_data, SimpleNamespace(tools=None), context)

    if memory_tools_enabled:
        get_scheduler.assert_called_once_with(context.session_id)
        scheduler.run.assert_awaited_once()
    else:
        get_scheduler.assert_not_called()
        scheduler.run.assert_not_awaited()
