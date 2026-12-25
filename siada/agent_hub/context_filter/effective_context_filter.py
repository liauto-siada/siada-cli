"""Pure request processing for the default effective-context run.

The SDK bridge selects and commits the versioned input. This filter never
captures TaskMessageState or writes a legacy snapshot.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import TYPE_CHECKING

from siada.foundation.logging import logger
from .api_message_transfer_filter import ApiMessageTransferFilter
from .basic_compaction import BasicCompactionStats
from .malformed_tool_call_filter import MalformedToolCallFilter
from .tool_output_offload import ToolOutputOffloadFilter
from .request_token_estimator import estimate_request_tokens
from .compaction_threshold import get_compaction_token_threshold, get_compaction_threshold_rule

if TYPE_CHECKING:
    from agents.run import CallModelData, ModelInputData
    from siada.foundation.code_agent_context import CodeAgentContext
    from siada.services.compaction_event import CompactionEvent


async def effective_context_filter(
    data: CallModelData[CodeAgentContext], *, on_basic_compaction: Callable[[BasicCompactionStats], None] | None = None,
    compaction_event: CompactionEvent | None = None,
) -> ModelInputData:
    """Repair and compact authoritative input without falling back to SDK history."""
    model_data = data.model_data
    context = data.context
    transfer = ApiMessageTransferFilter(compaction_event)
    try:
        transfer._resolve_effective_context_window(context)
    except Exception as error:
        logger.warning(
            "[CTX-COMPACT][window] session=%s status=resolve_failed error_type=%s context_window=%s",
            context.session_id, type(error).__name__, context.model_run_config.context_window,
        )
    for processor in (ToolOutputOffloadFilter(), MalformedToolCallFilter()):
        await processor.filter(model_data, data.agent, context)
    model_data.input, _ = transfer._drop_orphan_function_call_outputs(model_data.input)
    if not context.auto_compact:
        logger.info(
            "[CTX-COMPACT][decision] session=%s action=skip reason=auto_compact_disabled "
            "request=%s model=%s context_window=%s threshold_rule=%s threshold=%d remaining=unavailable",
            context.session_id, getattr(getattr(context, "runtime_session", None), "request_identity", None),
            context.model_run_config.model_name, context.model_run_config.context_window,
            get_compaction_threshold_rule(context.model_run_config.context_window),
            get_compaction_token_threshold(context.model_run_config.context_window),
        )
        return model_data

    tools = getattr(data.agent, "tools", None)
    budget_diagnostics = {}
    tokens_count = estimate_request_tokens(
        context, data.agent, model_data.input, model_data.instructions, diagnostics=budget_diagnostics,
    )
    record_budget = getattr(getattr(context, "runtime_session", None), "record_request_budget", None)
    if callable(record_budget):
        record_budget(
            tokens_count, budget_diagnostics["token_mode"], budget_diagnostics["protocol"],
            model_data.input, model_data.instructions,
        )
    # Background memory work owns a detached pre-compaction snapshot, never a
    # handle that could later read the compacted current session file.
    # Check the master switch before building the scheduler: the lazy factory
    # imports the memory stack (including tokenizer dependencies), which must
    # not run when memory is disabled.
    if getattr(context, "memory_tools_enabled", True):
        try:
            from siada.services.memory.memory_update import get_memory_scheduler

            scheduler = get_memory_scheduler(context.session_id)
            if scheduler is not None:
                await scheduler.run(
                    context=context, tokens_count=tokens_count,
                    real_api_messages=copy.deepcopy(model_data.input),
                )
        except Exception as error:
            logger.warning("Pre-compaction memory update failed: %s", error)

    original = model_data.input
    compacted, instructions, basic_stats = await transfer.compact_with_fallback(
        context, data.agent, original, tokens_count, model_data.instructions, tools=tools,
    )
    if compacted is not original:
        model_data.instructions = instructions
        logger.info(
            "[CTX-COMPACT][filter] session=%s stage=prepared before_items=%d after_items=%d",
            context.session_id, len(original), len(compacted),
        )
    if basic_stats is not None and on_basic_compaction is not None:
        on_basic_compaction(basic_stats)
    model_data.input = compacted
    return model_data
