"""Deterministic fallback for automatic compaction; never calls a model."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from siada.services.compaction_recovery import append_runtime_snapshot, log_recovery_event
from siada.provider.reasoning_replay import strip_anthropic_reasoning_items

from .compaction_strategy import require_request_fits
from .compaction_threshold import get_compaction_target, get_request_token_limit
from .recent_history import RetentionBudget, RetentionBudgetError, retention_budget
from .turn_prune_compaction_strategy import TurnPruneSummaryCompaction
from .utils import calculate_tokens

if TYPE_CHECKING:
    from siada.models.model_run_config import ModelRunConfig
    from siada.provider.token_counting import TokenCountingInfo


@dataclass(frozen=True)
class BasicCompactionStats:
    before_items: int
    after_items: int
    before_tokens: int
    after_tokens: int

    def notify_committed(self, context: Any, *, path: str, notice_context: Any = None) -> None:
        log_recovery_event(
            context, "basic_compaction_committed", path=path, before_items=self.before_items,
            after_items=self.after_items, before_tokens=self.before_tokens, after_tokens=self.after_tokens,
        )
        from .api_message_transfer_filter import ApiMessageTransferFilter

        ApiMessageTransferFilter._notify_compaction(
            notice_context if notice_context is not None else context,
            f"Basic compaction: {self.before_items} → {self.after_items} messages "
            f"({self.before_tokens} → {self.after_tokens} estimated tokens)",
        )


def recover_without_summary(
    original: list, config: ModelRunConfig, counting_info: TokenCountingInfo,
    *, tokens_before: int, fixed_overhead: int, instructions: str | None, context: Any, path: str,
    compaction_failed: bool,
    count_request: Callable[[list], int] | None = None,
) -> tuple[list, BasicCompactionStats] | None:
    """Return a fitting fallback or raise before an oversized request can be sent."""
    request_limit = get_request_token_limit(config.context_window)
    if not compaction_failed and tokens_before <= request_limit:
        return None
    try:
        result = try_basic_compaction(
            original, config, counting_info, tokens_before=tokens_before, fixed_overhead=fixed_overhead,
            instructions=instructions, context=context, path=path, count_request=count_request,
        )
    except Exception as error:
        log_recovery_event(context, "basic_compaction_aborted", path=path, error_type=type(error).__name__)
    else:
        if result is not None:
            return result
        log_recovery_event(context, "basic_compaction_skipped", path=path, reason="no_fitting_reduction")
    if tokens_before > request_limit:
        log_recovery_event(
            context, "request_budget_blocked", path=path, request_tokens=tokens_before,
            request_limit=request_limit, protocol=counting_info.protocol,
        )
    require_request_fits(tokens_before, config)
    return None


def try_basic_compaction(
    original: list, config: ModelRunConfig, counting_info: TokenCountingInfo,
    *, tokens_before: int, fixed_overhead: int, instructions: str | None, context: Any, path: str,
    count_request: Callable[[list], int] | None = None,
) -> tuple[list, BasicCompactionStats] | None:
    """Trim whole groups first; shorten tool result text only if required groups don't fit."""
    limit = min(get_request_token_limit(config.context_window), tokens_before - 1)
    if limit <= fixed_overhead:
        return None
    strategy = TurnPruneSummaryCompaction()
    raw = strip_anthropic_reasoning_items(
        [item for item in original if strategy.checkpoint_kind(item) is None],
        getattr(config, "model_name", None), counting_info.model_name,
    )
    if not raw:
        return None
    checkpoint = next((item for item in reversed(original) if strategy.checkpoint_kind(item) == "checkpoint"), None)
    prefix = [{
        "role": "user", "type": "message",
        "content": [{"type": "input_text", "text": (
            "Earlier context was trimmed without a summary. Some conversation and tool history is missing. "
            "Continue from the retained request without assuming what was removed."
        )}],
        "provider_data": {"siada_compaction": {"version": 1, "kind": "basic_trim", "retained_request_count": 0}},
    }]
    goal = getattr(context, "goal", None)
    suffix = append_runtime_snapshot([], context, instructions=instructions, path=path)

    def assemble(items: list, retained_checkpoint: list) -> list:
        candidate = [*retained_checkpoint, *prefix, *items]
        if path != "subagent" and getattr(goal, "status", None) == "active":
            from siada.services.goal.prompts import append_goal_reminder_to_messages

            candidate = append_goal_reminder_to_messages(candidate, goal)
        return [*candidate, *suffix]

    def estimate_request(items: list) -> int:
        return fixed_overhead + calculate_tokens(
            counting_info.model_name, items, counting_info=counting_info,
        )

    request_tokens = count_request if count_request is not None else estimate_request
    recent_target = retention_budget(config.context_window, fixed_overhead).target

    def select(items: list) -> tuple[list, list]:
        def select_with_checkpoint(retained_checkpoint: list) -> tuple[list, list]:
            def count(candidate: list) -> int:
                return request_tokens(assemble(candidate, retained_checkpoint))

            target = min(count([]) + recent_target, get_compaction_target(config.context_window), limit)
            return strategy.select_recent_items(items, count, RetentionBudget(target, limit)), retained_checkpoint

        if checkpoint is not None:
            try:
                return select_with_checkpoint([checkpoint])
            except RetentionBudgetError:
                pass
        return select_with_checkpoint([])

    try:
        kept, retained_checkpoint = select(raw)
    except RetentionBudgetError:
        # Budget a small share per result, keeping each result adjacent to its call.
        result_count = sum(1 for item in raw if strategy.is_function_response(item))
        per_result = (limit - fixed_overhead) // max(1, result_count)
        for max_chars in dict.fromkeys((max(64, min(2_000, per_result)), 64)):
            limited = [
                strategy._truncate_single_tool_result(item, max_chars) if strategy.is_function_response(item) else item
                for item in raw
            ]
            if limited == raw:
                continue
            try:
                kept, retained_checkpoint = select(limited)
                break
            except RetentionBudgetError:
                continue
        else:
            return None
    # A change must remove or shorten real history (or an old checkpoint),
    # not simply replace an existing runtime snapshot with a newer timestamp.
    if [*retained_checkpoint, *kept] == [
        item for item in original if strategy.checkpoint_kind(item) not in ("ack", "runtime_snapshot", "basic_trim")
    ]:
        return None
    prefix[0]["provider_data"]["siada_compaction"]["retained_request_count"] = sum(
        strategy._is_explicit_request(item) for item in kept
    )
    candidate = assemble(kept, retained_checkpoint)
    after = request_tokens(candidate)
    if after > limit:
        return None
    return candidate, BasicCompactionStats(len(original), len(candidate), tokens_before, after)
