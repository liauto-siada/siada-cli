"""Token-budgeted retention shared by main SDK and sub-agent compaction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .compaction_threshold import get_compaction_target, get_request_token_limit


class RetentionBudgetError(ValueError):
    """Required raw context cannot safely fit the retention budget."""


@dataclass(frozen=True)
class RetentionBudget:
    target: int
    hard_limit: int


def retention_budget(window: int, overhead: int = 0, configured: int | None = None) -> RetentionBudget:
    """Reserve room for the checkpoint and runtime state in the soft target.

    Required groups may exceed that target, but not the request limit. The
    checkpoint and runtime state are counted after they have been assembled.
    """
    if configured is not None and (type(configured) is not int or configured <= 0):
        raise ValueError("Recent-history token target must be a positive integer or None")
    soft_limit = get_compaction_target(window) - overhead - window * 15 // 100
    hard_limit = get_request_token_limit(window) - overhead
    if hard_limit <= 0:
        raise RetentionBudgetError("Fixed overhead leaves no room for recent history")
    target = configured if configured is not None else min(16_384, max(1, int(window * 0.15)))
    return RetentionBudget(min(target, max(0, soft_limit)), hard_limit)


def select_recent_indices(
    messages: list,
    *,
    count_tokens: Callable[[list], int],
    budget: RetentionBudget,
    is_request: Callable[[Any], bool],
    is_assistant: Callable[[Any], bool],
    call_ids: Callable[[Any], set],
    result_ids: Callable[[Any], set],
) -> list[int]:
    """Retain the latest request and whole response/tool groups in source order.

    A group includes adjacent assistant reasoning/text and all parallel calls
    until every result arrives. Interleaved requests stay in an open group.
    Unfinished groups are mandatory; orphan results fail closed. The latest
    completed tool group is mandatory even when a newer user request follows.
    """
    groups: list[tuple[int, int, bool]] = []
    pending: set = set()
    start = 0
    has_calls = False
    latest_tool_group = None
    for index, message in enumerate(messages):
        calls, results = call_ids(message), result_ids(message)
        if calls & pending:
            raise RetentionBudgetError("Cannot compact ambiguous overlapping tool-call identities")
        if results - pending:
            raise RetentionBudgetError("Cannot compact history containing orphan tool results")
        if index > start and not pending:
            previous = messages[index - 1]
            same_response = is_assistant(previous) and is_assistant(message)
            if not same_response and not results:
                groups.append((start, index, has_calls))
                if has_calls:
                    latest_tool_group = len(groups) - 1
                start, has_calls = index, False
        pending.update(calls)
        pending.difference_update(results)
        has_calls = has_calls or bool(calls)
    if messages:
        groups.append((start, len(messages), has_calls))
        if has_calls and not pending:
            latest_tool_group = len(groups) - 1

    latest_request = next((i for i in range(len(messages) - 1, -1, -1) if is_request(messages[i])), None)
    selected: set[int] = set()
    if groups:
        selected.add(len(groups) - 1)
    if latest_tool_group is not None:
        selected.add(latest_tool_group)
    if latest_request is not None:
        selected.update(i for i, (lo, hi, _) in enumerate(groups) if lo <= latest_request < hi)

    def indices(group_ids: set[int]) -> list[int]:
        return [j for i, (lo, hi, _) in enumerate(groups) if i in group_ids for j in range(lo, hi)]

    required = indices(selected)
    if count_tokens([messages[i] for i in required]) > budget.hard_limit:
        raise RetentionBudgetError("Latest request or required tool group exceeds the retention hard budget")
    if budget.target == 0:
        return required
    # Once a suffix group does not fit, do not substitute older smaller groups.
    for group in range(len(groups) - 1, -1, -1):
        if group in selected:
            continue
        candidate = selected | {group}
        if count_tokens([messages[i] for i in indices(candidate)]) > budget.target:
            break
        selected = candidate
    return indices(selected)