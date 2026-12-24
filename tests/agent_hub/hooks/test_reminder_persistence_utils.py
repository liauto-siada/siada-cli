"""Idempotent pending-reminder replay shared by all reminder processors."""

from types import SimpleNamespace

import pytest

from siada.agent_hub.hooks.processors.reminder_persistence_utils import replay_uncommitted_reminder


_QUEUES = [
    "pending_reminder_items",
    "pending_hallucination_reminder_items",
    "pending_repeated_tool_reminder_items",
]


@pytest.mark.parametrize("field", _QUEUES)
@pytest.mark.parametrize("result", [
    {"type": "function_call_output", "call_id": "latest", "output": "done"},
    {"type": "apply_patch_call_output", "call_id": "latest", "output": "done"},
    {"role": "tool", "tool_call_id": "latest", "content": "done"},
])
def test_replay_twenty_times_appends_once_and_preserves_pending_queue(field, result):
    reminder = {"role": "user", "content": "<system-reminder>Pending notice</system-reminder>"}
    context = SimpleNamespace(runtime_session=object(), **{field: [reminder]})
    items = [dict(reminder), result]

    for _ in range(20):
        assert replay_uncommitted_reminder(context, items, field)
        assert items == [reminder, result, reminder]
        assert getattr(context, field) == [reminder]
        assert items[-1] is not reminder


@pytest.mark.parametrize("field", _QUEUES)
def test_replay_multiple_pending_items_does_not_duplicate_an_existing_tail(field):
    first = {"role": "user", "content": "<system-reminder>First</system-reminder>"}
    second = {"role": "user", "content": "<system-reminder>Second</system-reminder>"}
    context = SimpleNamespace(runtime_session=object(), **{field: [first, second]})
    items = [dict(first)]

    assert replay_uncommitted_reminder(context, items, field)
    assert replay_uncommitted_reminder(context, items, field)
    assert items == [first, second]
    assert getattr(context, field) == [first, second]


@pytest.mark.parametrize("field", _QUEUES)
def test_legacy_replay_remains_disabled(field):
    reminder = {"role": "user", "content": "<system-reminder>Legacy notice</system-reminder>"}
    context = SimpleNamespace(**{field: [reminder]})
    items = []

    assert not replay_uncommitted_reminder(context, items, field)
    assert items == []
    assert getattr(context, field) == [reminder]
