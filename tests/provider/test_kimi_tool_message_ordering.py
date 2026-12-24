"""Tool-result pairing across Kimi assistant message groups."""

from copy import deepcopy
from typing import Any

import pytest

from siada.provider.chat_completions import repair_kimi_tool_message_ordering


def assistant(*ids: str, content: str | None = None) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
            for call_id in ids
        ],
    }


def result(call_id: str, content: str) -> dict[str, str]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def test_already_paired_groups_keep_their_result_order_and_identity():
    a = result("a", "a")
    b = result("b", "b")
    later_a = result("a", "later a")
    history = [assistant("a", "b"), b, a, assistant("a"), later_a]

    assert repair_kimi_tool_message_ordering(history) is history


def test_repairs_each_completed_block_independently_when_call_ids_repeat():
    first = {**assistant("a", "b", content="first"), "reasoning_content": "thinking"}
    first_a, first_b, first_c = (result(call_id, f"first {call_id}") for call_id in "abc")
    other = assistant("c", content="second")
    later = assistant("a", "b")
    later_a, later_b = (result(call_id, f"later {call_id}") for call_id in "ab")
    aside = {"role": "assistant", "content": "text-only fragment"}
    history = [first, first_b, other, first_a, first_c, later, aside, later_a, later_b]
    original = deepcopy(history)

    repaired = repair_kimi_tool_message_ordering(history)

    assert repaired == [first, first_a, first_b, other, first_c, later, later_a, later_b, aside]
    assert repaired[0] is first
    assert repaired[1] is first_a
    assert repair_kimi_tool_message_ordering(repaired) is repaired
    assert history == original


@pytest.mark.parametrize("barrier_role", ["user", "system", "developer"])
def test_tool_result_cannot_be_taken_across_a_message_boundary(barrier_role):
    barrier = {"role": barrier_role, "content": "next input"}
    earlier = assistant("a", "b")
    later, other = assistant("a"), assistant("b")
    a, b = result("a", "later a"), result("b", "later b")
    history = [earlier, barrier, later, other, a, b]

    assert repair_kimi_tool_message_ordering(history) == [earlier, barrier, later, a, other, b]


@pytest.mark.parametrize(
    "history",
    [
        [assistant("missing"), assistant("a"), result("a", "found")],
        [assistant("a"), assistant("a"), result("a", "first"), result("a", "second")],
        [assistant("a"), assistant("b"), result("orphan", "unknown"), result("a", "a"), result("b", "b")],
    ],
)
def test_leaves_incomplete_or_ambiguous_blocks_intact(history):
    assert repair_kimi_tool_message_ordering(history) is history