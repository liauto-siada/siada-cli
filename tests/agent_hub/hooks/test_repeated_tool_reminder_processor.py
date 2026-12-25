"""Tests for the shared GLM and DeepSeek repeated-tool reminder.

Contract:
- Exactly 3, 5 and 8 completed, sequential, single-call model turns with the
  same tool and equivalent arguments earn escalating hidden ``role=user``
  reminders appended after the latest tool result.
- Different arguments/tools, parallel batches, fewer than three calls, a
  non-threshold counts, calls without results and a new human turn never
  trigger it; hidden runtime user items are transparent. Truncated scans with
  unknown streak boundaries fail closed.
- Only main and notebook page coding agents on GLM-5.2-and-later and DeepSeek models.
  Arguments and tool output never reach the reminder text.
- A retried call stages a single pending item or reuses an admitted reminder.
  Legacy runs persist through on_llm_end; the bridge owns request-time writes.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.hooks.processors.repeated_tool_reminder_processor import (
    RepeatedToolReminderProcessor,
    RepeatedToolStreak,
    build_repeated_tool_reminder_text,
    find_repeated_tool_call,
)
from siada.foundation.code_agent_context import CodeAgentContext
from siada.support.message_classifier import format_native_items_for_display

_SECRET_ARG = "secret-token-123"
_REPRESENTATIVE_MODELS = ["lpai-glm-5.3", "kivy-deepseek-v4-flash-0731", "deepseek-v4-pro"]


def _call(call_id, name="run_cmd", args=None):
    arguments = args if isinstance(args, str) else json.dumps(args or {"command": f"cat {_SECRET_ARG}"})
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}


def _output(call_id, output="same output"):
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def _turns(*calls):
    """Sequential single-call model turns, each followed by its result."""
    items = []
    for call in calls:
        items.extend([call, _output(call["call_id"])])
    return items


def _human(text="fix the failing test"):
    return {"role": "user", "content": text}


def _context(model_name="lpai-glm-5.3", is_subagent=False):
    context = CodeAgentContext()
    context.is_subagent = is_subagent
    openai_session = SimpleNamespace(add_items=AsyncMock())
    context.session = SimpleNamespace(
        siada_config=SimpleNamespace(llm_config=SimpleNamespace(model_name=model_name)),
        state=SimpleNamespace(openai_session=openai_session),
    )
    return context, openai_session


def _agent(name="CodeGenAgent", tools=("run_cmd", "edit_file", "todo_write")):
    return SimpleNamespace(name=name, tools=[SimpleNamespace(name=t) for t in tools])


async def _start(processor, context, input_items, agent=None):
    await processor.on_llm_start(
        SimpleNamespace(context=context), agent or _agent(), None, input_items
    )


def _reminders(input_items):
    return [
        item for item in input_items
        if isinstance(item, dict) and "siada.runtime.repeated-tool" in str(item.get("content", ""))
    ]


# --------------------------------------------------------------------------- #
# Detection
# --------------------------------------------------------------------------- #

def test_three_equivalent_sequential_calls_are_detected():
    items = [_human(), *_turns(_call("a"), _call("b"), _call("c"))]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", 3)


def test_argument_normalization_ignores_key_order_and_spacing():
    items = [
        _human(),
        *_turns(
            _call("a", args='{"path": "x.py", "command": "view"}'),
            _call("b", args='{"command":"view","path":"x.py"}'),
            _call("c", args='{ "command" : "view", "path" : "x.py" }'),
        ),
    ]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", 3)


@pytest.mark.parametrize("completed_calls", range(3, 13))
def test_streak_count_is_capped_beyond_the_final_threshold(completed_calls):
    items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", min(completed_calls, 9))


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize("output", ["Denied by permission check", "Synthetic tool error"])
def test_completed_error_or_denied_results_still_count(completed_calls, output):
    items = [_human()]
    for i in range(completed_calls):
        items.extend([_call(str(i)), _output(str(i), output)])
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", completed_calls)


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
def test_nested_argument_normalization_preserves_array_order(completed_calls):
    calls = [
        _call(str(i), args=(
            '{"options":{"b":2,"a":1},"paths":["a","b"]}' if i % 2
            else '{"paths":["a","b"],"options":{"a":1,"b":2}}'
        ))
        for i in range(completed_calls)
    ]
    items = [_human(), *_turns(*calls)]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", completed_calls)
    items.extend(_turns(_call("changed", args={"paths": ["b", "a"], "options": {"a": 1, "b": 2}})))
    assert find_repeated_tool_call(items) is None


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
def test_truncated_scan_with_unknown_start_does_not_invent_a_threshold(completed_calls):
    items = [
        _human(), *_turns(_call("old")),
        *[{"type": "reasoning"}] * 400,
        *_turns(*[_call(str(i)) for i in range(completed_calls)]),
    ]
    assert find_repeated_tool_call(items) is None


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize("boundary", ["human", "arguments", "tool", "parallel"])
def test_known_boundary_inside_truncated_scan_still_allows_detection(completed_calls, boundary):
    boundaries = {
        "human": [_human("new request")],
        "arguments": _turns(_call("changed", args={"command": "ls"})),
        "tool": _turns(_call("changed", name="edit_file")),
        "parallel": [_call("p1"), _call("p2"), _output("p1"), _output("p2")],
    }
    items = [
        _human(), *_turns(_call("old")),
        *[{"type": "reasoning"}] * 400,
        *boundaries[boundary],
        *_turns(*[_call(str(i)) for i in range(completed_calls)]),
    ]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", completed_calls)


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
def test_missing_latest_result_prevents_detection_at_every_threshold(completed_calls):
    items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]
    items.pop()
    assert find_repeated_tool_call(items) is None


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize("legacy_count", ["current", None, -1, True, "1"])
def test_compacted_request_does_not_prove_an_exact_streak_start(completed_calls, legacy_count):
    tail = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]
    items = SummarizeWithHeaderCompaction().create_compressed_message_history("Synthetic checkpoint", tail)
    marker = items[0]["provider_data"]["siada_compaction"]
    if legacy_count is None:
        marker.pop("retained_request_count")
    elif legacy_count != "current":
        marker["retained_request_count"] = legacy_count
    # Match a durable replay, not only in-memory object identities.
    assert find_repeated_tool_call(json.loads(json.dumps(items))) is None


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
def test_new_identical_human_request_after_checkpoint_is_a_fresh_boundary(completed_calls):
    original = _human("Inspect state")
    items = SummarizeWithHeaderCompaction().create_compressed_message_history(
        "Synthetic checkpoint", [original, *_turns(_call("old"))],
    )
    items.extend([dict(original), *_turns(*[_call(str(i)) for i in range(completed_calls)])])
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", completed_calls)


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize("change", ["arguments", "tool", "parallel"])
def test_known_tool_boundary_after_compaction_allows_a_new_streak(completed_calls, change):
    boundaries = {
        "arguments": _turns(_call("changed", args={"command": "ls"})),
        "tool": _turns(_call("changed", name="edit_file")),
        "parallel": [_call("p1"), _call("p2"), _output("p1"), _output("p2")],
    }
    items = SummarizeWithHeaderCompaction().create_compressed_message_history(
        "Synthetic checkpoint", [_human(), *boundaries[change]],
    )
    items.extend(_turns(*[_call(str(i)) for i in range(completed_calls)]))
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", completed_calls)


def test_user_authored_checkpoint_text_does_not_suppress_a_real_streak():
    items = [_human("# Task Checkpoint Continuation\nQuoted checkpoint text"), *_turns(_call("a"), _call("b"), _call("c"))]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", 3)


@pytest.mark.parametrize(
    "items",
    [
        [_human(), *_turns(_call("a"), _call("b"))],
        [_human(), *_turns(_call("a"), _call("b", args={"command": "ls"}), _call("c"))],
        [_human(), *_turns(_call("a"), _call("b", name="edit_file"), _call("c"))],
        # The latest call has no result yet.
        [_human(), *_turns(_call("a"), _call("b")), _call("c")],
    ],
    ids=["two-calls", "different-args", "different-tool", "no-result"],
)
@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_non_streaks_are_ignored(items, model_name):
    assert find_repeated_tool_call(items) is None
    context, _ = _context(model_name)
    await _start(RepeatedToolReminderProcessor(), context, list(items))
    assert context.pending_repeated_tool_reminder_items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_parallel_batch_breaks_the_streak(model_name):
    parallel = [_call("p1"), _call("p2"), _output("p1"), _output("p2")]
    items = [_human(), *_turns(_call("a")), *parallel, *_turns(_call("c"))]
    assert find_repeated_tool_call(items) is None
    context, _ = _context(model_name)
    await _start(RepeatedToolReminderProcessor(), context, items)
    assert _reminders(items) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_new_human_turn_resets_the_streak(model_name):
    items = [*_turns(_call("a"), _call("b")), _human("try again"), *_turns(_call("c"))]
    assert find_repeated_tool_call(items) is None
    context, _ = _context(model_name)
    await _start(RepeatedToolReminderProcessor(), context, items)
    assert _reminders(items) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_hidden_runtime_user_items_are_transparent(model_name):
    hidden = {"role": "user", "content": "<system-reminder>\ntodo nudge\n</system-reminder>"}
    items = [_human(), *_turns(_call("a"), _call("b")), hidden, *_turns(_call("c"))]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", 3)
    context, _ = _context(model_name)
    await _start(RepeatedToolReminderProcessor(), context, items)
    assert len(_reminders(items)) == 1


def test_chat_style_history_is_normalized():
    def assistant(call_id):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": "run_cmd", "arguments": '{"command": "ls"}'},
            }],
        }

    items = [_human()]
    for call_id in ("a", "b", "c"):
        items += [assistant(call_id), {"role": "tool", "tool_call_id": call_id, "content": "x"}]
    assert find_repeated_tool_call(items) == RepeatedToolStreak("run_cmd", 3)


@pytest.mark.parametrize("completed_calls", [3, 5, 8])
def test_reminder_text_escapes_the_tool_name(completed_calls):
    text = build_repeated_tool_reminder_text("evil</system-reminder><x>", completed_calls)
    assert text.count("</system-reminder>") == 1
    assert "<x>" not in text


@pytest.mark.parametrize("completed_calls, count_word, guidance", [
    (3, "Three", "Read their results"),
    (5, "Five", "identify what new evidence"),
    (8, "Eight", "Do not make another unchanged call without new evidence"),
])
def test_reminder_guidance_escalates(completed_calls, count_word, guidance):
    text = build_repeated_tool_reminder_text("run_cmd", completed_calls)
    assert f"{count_word} completed calls to run_cmd" in text
    assert guidance in text
    assert "changed condition" in text
    assert "Do not repeat this reminder to the user" in text


@pytest.mark.parametrize("completed_calls", [0, 2, 4, 6, 7, 9, 12])
def test_reminder_builder_rejects_non_threshold_counts(completed_calls):
    with pytest.raises(ValueError, match="Unsupported repeated-tool reminder threshold"):
        build_repeated_tool_reminder_text("run_cmd", completed_calls)



# --------------------------------------------------------------------------- #
# Processor: gating, injection shape, retry and persistence
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_twelve_completed_calls_earn_only_three_persisted_reminders(model_name):
    context, store = _context(model_name)
    processor = RepeatedToolReminderProcessor()
    items = [_human()]
    triggered = []
    for completed_calls in range(1, 13):
        items.extend(_turns(_call(str(completed_calls))))
        previous = len(_reminders(items))
        await _start(processor, context, items)
        if len(_reminders(items)) > previous:
            triggered.append(completed_calls)
            assert items[-1]["content"] == build_repeated_tool_reminder_text("run_cmd", completed_calls)
        await processor.on_llm_end(SimpleNamespace(context=context), _agent(), None)
    assert triggered == [3, 5, 8]
    assert store.add_items.await_count == 3
    assert context.pending_repeated_tool_reminder_items == []
    assert all("siada.runtime.repeated-tool" not in m["content"] for m in format_native_items_for_display(items))


@pytest.mark.asyncio
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize("model_name", [
    "lpai-glm-5.2", "baidu-glm-5.2-flash", "glm-5.2",
    "lpai-glm-5.3", "baidu-glm-5.3-flash", "glm-5.3", "glm-5.4",
    "deepseek", "deepseek-chat", "deepseek-reasoner", "deepseek-r1",
    "deepseek-flash", "deepseek-v4-pro", "DEEPSEEK-V4-FLASH",
    "kivy-deepseek-v4-flash", "kivy-deepseek-v4-flash-0731",
    "baidu-deepseek-v4-flash-0731", "openai/deepseek-v4-pro", "vendor_deepseek_v4",
])
async def test_injects_one_hidden_user_reminder_after_the_tool_result(model_name, completed_calls):
    context, _ = _context(model_name)
    input_items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]

    await _start(RepeatedToolReminderProcessor(), context, input_items)

    reminders = _reminders(input_items)
    assert len(reminders) == 1
    reminder = reminders[0]
    assert reminder["role"] == "user"
    # Placed right after the latest tool result, i.e. at a legal boundary.
    assert input_items[-2]["type"] == "function_call_output"
    assert input_items[-1] is reminder
    assert reminder["content"].startswith('<system-reminder source="siada.runtime.repeated-tool">')
    assert "run_cmd" in reminder["content"]
    assert _SECRET_ARG not in reminder["content"]
    assert "same output" not in reminder["content"]
    assert reminder["content"] == build_repeated_tool_reminder_text("run_cmd", completed_calls)
    assert context.pending_repeated_tool_reminder_items == [reminder]


@pytest.mark.asyncio
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize(
    "model_name, agent, is_subagent",
    [
        ("kivy-glm-5.1", _agent(), False),
        ("claude-sonnet-5", _agent(), False),
        ("lpai-glm-5.2", _agent(name="GerritIssueFixAgent"), False),
        ("lpai-glm-5.2", _agent(), True),
        ("lpai-glm-5.3", _agent(name="GerritIssueFixAgent"), False),
        ("lpai-glm-5.3", _agent(), True),
        # Tool that is not registered for this run.
        ("lpai-glm-5.3", _agent(tools=("edit_file",)), False),
        ("xdeepseek-v4", _agent(), False),
        ("vendor-gpt-6-deepseek-v4", _agent(), False),
        ("deepseek-v4-pro", _agent(name="GerritIssueFixAgent"), False),
        ("deepseek-v4-pro", _agent(), True),
        ("deepseek-v4-pro", _agent(tools=("edit_file",)), False),
    ],
    ids=["glm-5.1", "other-family", "glm-5.2-other-agent", "glm-5.2-sub-agent",
         "other-agent", "sub-agent", "unregistered-tool", "unrelated-name", "conflicting-gpt-name",
         "deepseek-other-agent", "deepseek-sub-agent", "deepseek-unregistered-tool"],
)
async def test_gating(model_name, agent, is_subagent, completed_calls):
    context, _ = _context(model_name, is_subagent=is_subagent)
    input_items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]

    await _start(RepeatedToolReminderProcessor(), context, input_items, agent=agent)

    assert _reminders(input_items) == []
    assert context.pending_repeated_tool_reminder_items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
@pytest.mark.parametrize("is_subagent", [False, True])
async def test_notebook_coding_entry_point_reuses_reminder_and_keeps_subagent_gate(
    model_name, completed_calls, is_subagent,
):
    context, _ = _context(model_name, is_subagent=is_subagent)
    input_items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]
    await _start(RepeatedToolReminderProcessor(), context, input_items,
                 agent=_agent(name="JournalInteractiveCode"))
    assert len(_reminders(input_items)) == (0 if is_subagent else 1)
    if not is_subagent:
        assert _reminders(input_items)[0]["content"] == build_repeated_tool_reminder_text(
            "run_cmd", completed_calls,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["lpai-glm-5.2", "lpai-glm-5.3"])
async def test_obsolete_switch_does_not_disable_the_reminder(monkeypatch, model_name):
    monkeypatch.setenv("SIADA_GLM_REPEATED_TOOL_REMINDER", "off")
    context, _ = _context(model_name)
    input_items = [_human(), *_turns(_call("a"), _call("b"), _call("c"))]

    await _start(RepeatedToolReminderProcessor(), context, input_items)

    assert len(_reminders(input_items)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
async def test_retry_persists_exactly_one_reminder_after_success(model_name, completed_calls):
    processor = RepeatedToolReminderProcessor()
    context, openai_session = _context(model_name)
    history = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]

    # First attempt fails before on_llm_end; the SDK retries the same call.
    await _start(processor, context, list(history))
    retry_input = list(history)
    await _start(processor, context, retry_input)
    assert len(_reminders(retry_input)) == 1
    assert len(context.pending_repeated_tool_reminder_items) == 1

    await processor.on_llm_end(SimpleNamespace(context=context), _agent(), None)

    openai_session.add_items.assert_awaited_once()
    (persisted,), _ = openai_session.add_items.await_args
    assert persisted == _reminders(retry_input)
    assert context.pending_repeated_tool_reminder_items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
async def test_repeated_dispatch_on_same_input_replays_only_one_pending_reminder(completed_calls):
    context, _ = _context("deepseek-v4-pro")
    context.runtime_session = SimpleNamespace()
    processor = RepeatedToolReminderProcessor()
    items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)])]
    for _ in range(20):
        await _start(processor, context, items)
        assert len(_reminders(items)) == 1
        assert context.pending_repeated_tool_reminder_items == _reminders(items)


@pytest.mark.asyncio
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
async def test_pending_replay_is_not_suppressed_by_an_identical_old_reminder(completed_calls):
    context, _ = _context("deepseek-v4-pro")
    context.runtime_session = SimpleNamespace()
    reminder = {"role": "user", "content": build_repeated_tool_reminder_text("run_cmd", completed_calls)}
    context.pending_repeated_tool_reminder_items = [dict(reminder)]
    items = [_human(), reminder, *_turns(_call("latest"))]
    await _start(RepeatedToolReminderProcessor(), context, items)
    assert items[-1] == reminder
    assert len(_reminders(items)) == 2
    assert context.pending_repeated_tool_reminder_items == [reminder]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_undelivered_reminder_never_leaks_into_a_later_call(model_name):
    processor = RepeatedToolReminderProcessor()
    context, openai_session = _context(model_name)

    await _start(processor, context, [_human(), *_turns(_call("a"), _call("b"), _call("c"))])
    # The call never succeeded; the next call has no streak.
    await _start(processor, context, [_human("something else")])
    await processor.on_llm_end(SimpleNamespace(context=context), _agent(), None)

    openai_session.add_items.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_persisted_reminder_stays_hidden_and_does_not_retrigger(model_name):
    processor = RepeatedToolReminderProcessor()
    context, _ = _context(model_name)
    input_items = [_human(), *_turns(_call("a"), _call("b"), _call("c"))]
    await _start(processor, context, input_items)

    # Next call: the model repeated the call once more after the reminder.
    next_input = [*input_items, *_turns(_call("d"))]
    await _start(processor, context, next_input)
    assert len(_reminders(next_input)) == 1  # only the persisted one

    # Session replay never shows the reminder as a chat bubble.
    displayed = format_native_items_for_display(next_input)
    assert all("siada.runtime.repeated-tool" not in m["content"] for m in displayed)


@pytest.mark.asyncio
@pytest.mark.parametrize("call_count", [0, 3, 4, 5, 6, 7, 8, 9])
async def test_deepseek_default_hooks_use_only_event_triggered_reminder(call_count):
    from siada.agent_hub.hooks.processors.model_hallucination_suppression_processor import (
        ModelHallucinationSuppressionProcessor,
    )
    from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks

    context, _ = _context("kivy-deepseek-v4-flash-0731")
    context.session.state.hallucination_suppression_state = {"llm_call_count": 0}
    items = [_human(), *_turns(*[_call(str(index)) for index in range(call_count)])]
    processors = [processor for processor in SiadaAgentHooks().processors if isinstance(
        processor, (ModelHallucinationSuppressionProcessor, RepeatedToolReminderProcessor),
    )]
    assert any(isinstance(processor, RepeatedToolReminderProcessor) for processor in processors)

    for processor in processors:
        await _start(processor, context, items)

    assert len(items) == 1 + call_count * 2 + (call_count in (3, 5, 8))
    assert len(_reminders(items)) == (call_count in (3, 5, 8))
    assert context.pending_hallucination_reminder_items == []
    assert context.session.state.hallucination_suppression_state["llm_call_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
@pytest.mark.parametrize("content_list", [False, True])
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
async def test_retry_reuses_reminder_already_delivered_after_latest_result(model_name, content_list, completed_calls):
    context, store = _context(model_name)
    text = build_repeated_tool_reminder_text("run_cmd", completed_calls)
    content = [{"type": "input_text", "text": text}] if content_list else text
    delivered = {"role": "user", "content": content}
    items = [_human(), *_turns(*[_call(str(i)) for i in range(completed_calls)]), delivered]
    processor = RepeatedToolReminderProcessor()

    await _start(processor, context, items)
    await processor.on_llm_end(SimpleNamespace(context=context), _agent(), None)

    assert _reminders(items) == [delivered]
    assert context.pending_repeated_tool_reminder_items == []
    store.add_items.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", _REPRESENTATIVE_MODELS)
async def test_old_reminder_does_not_suppress_a_new_streak(model_name):
    context, _ = _context(model_name)
    delivered = {"role": "user", "content": build_repeated_tool_reminder_text("run_cmd")}
    items = [
        _human(), *_turns(_call("a"), _call("b"), _call("c")), delivered,
        *_turns(_call("changed", args={"command": "ls"})),
        *_turns(_call("d"), _call("e"), _call("f")),
    ]

    await _start(RepeatedToolReminderProcessor(), context, items)

    assert len(_reminders(items)) == 2
    assert len(context.pending_repeated_tool_reminder_items) == 1
