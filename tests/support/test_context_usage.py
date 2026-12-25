"""Committed context updates refresh the ACP token-usage status immediately."""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline
from siada.models import model_base_config
from siada.provider.token_counting import TokenCountingInfo
from siada.support import context_usage


def test_publish_context_usage_sends_estimate_and_configured_window(monkeypatch):
    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    context = SimpleNamespace(
        session=SimpleNamespace(siada_config=SimpleNamespace(io=io)),
        model_run_config=SimpleNamespace(model_name="test-model", context_window=200_000),
    )
    messages = [{"role": "user", "content": "compressed summary"}]
    tools = [object()]
    info = TokenCountingInfo(model_name="test-model")
    count = Mock(side_effect=[1200, 300])
    monkeypatch.setattr(context_usage, "context_token_counting_info", lambda _: info)
    monkeypatch.setattr(context_usage, "calculate_tokens", count)

    context_usage.publish_context_usage(
        context, messages, instructions="# Current rules", tools=tools,
    )

    assert count.call_args_list == [
        call("test-model", messages, tools=tools, counting_info=info),
        call("test-model", "# Current rules", counting_info=info),
    ]
    event = io._send_lifecycle_event.call_args.args[0]
    assert event["type"] == "token_usage"
    assert event["context_size"] == 1500
    assert event["context_max"] == 200_000
    assert event["message"] == "1,500 / 200,000 tokens"
    assert isinstance(event["timestamp"], float)


def test_publish_context_usage_does_not_count_without_explicit_acp(monkeypatch):
    count = Mock()
    monkeypatch.setattr(context_usage, "calculate_tokens", count)

    for acp_enabled in (False, Mock()):
        context = SimpleNamespace(
            session=SimpleNamespace(siada_config=SimpleNamespace(
                io=SimpleNamespace(acp_enabled=acp_enabled),
            )),
        )
        context_usage.publish_context_usage(context, [], instructions=None)

    count.assert_not_called()


@pytest.mark.parametrize("info", [
    TokenCountingInfo("wire-chat-model"),
    TokenCountingInfo("wire-responses-model", "responses", "siada_responses"),
    TokenCountingInfo("wire-gemini-model", "gemini", "siada_gemini", replay_domain="synthetic:gemini"),
    TokenCountingInfo("anthropic/synthetic-messages-model"),
], ids=["chat", "responses", "gemini", "messages-api-via-litellm"])
@pytest.mark.asyncio
async def test_resume_publishes_effective_context_without_counting_ui_history(monkeypatch, tmp_path, info):
    from siada.foundation import eval_observer
    from siada.services.file_session import FileSession
    from siada.services.session_management import SessionData
    from siada.session.session_models import SessionState

    monkeypatch.setattr(eval_observer, "_get_factory", lambda: None)
    store = FileSession("synthetic-resume", tmp_path)
    history = [{"role": "user", "content": "old conversation " * 1000}]
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    snapshot = store.get_context_snapshot_sync()
    effective = [{"role": "user", "content": "Current compacted context"}]
    store.replace_context_items_sync(effective, expected_version=snapshot["context_version"])
    state = SessionState()
    state.openai_session = store
    state.usage = object()
    state.context_token_baseline = object()
    state.pending_session_resume_note = "Pending resume notice"
    before = (state.usage, state.context_token_baseline, state.pending_session_resume_note)
    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    config = SimpleNamespace(model_name="configured-model", context_window=200_000)
    session = SimpleNamespace(session_id=store.session_id, state=state,
                              siada_config=SimpleNamespace(io=io, llm_config=config))
    data = SessionData(session_id=store.session_id, items=history, metadata={},
                       context_snapshot=store.get_context_snapshot_sync())
    count = Mock(side_effect=[1200, 0])
    routing = Mock(return_value=info)
    monkeypatch.setattr(context_usage, "context_token_counting_info", routing)
    monkeypatch.setattr(context_usage, "calculate_tokens", count)

    context_usage.publish_restored_context_usage(session, data)

    assert routing.call_args.args[0].model_run_config is config
    assert count.call_args_list == [
        call(info.model_name, effective, tools=None, counting_info=info),
        call(info.model_name, "", counting_info=info),
    ]
    event = io._send_lifecycle_event.call_args.args[0]
    assert event["context_size"] == 1200
    assert event["context_max"] == 200_000
    assert event["message"] == "1,200 / 200,000 tokens"
    assert (state.usage, state.context_token_baseline, state.pending_session_resume_note) == before
    assert store.get_history_items_sync() == history
    assert store.get_context_snapshot_sync()["items"] == effective


@pytest.mark.parametrize("tail", [[], [{"role": "user", "content": "Unanchored input"}]])
def test_resume_publishes_server_baseline_and_counts_only_tail(monkeypatch, tail):
    from siada.services.session_management import SessionData

    prefix = [{"type": "reasoning", "encrypted_content": "opaque"}, {"role": "assistant", "content": "Reply"}]
    session_id = "synthetic-resume"
    baseline = RequestTokenBaseline("test", prefix, 108_043, session_id, restore_generation=2, response_tokens=84)
    state = SimpleNamespace(openai_session=None, context_token_baseline=baseline)
    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    config = SimpleNamespace(model_name="configured-model", context_window=560_000)
    session = SimpleNamespace(session_id=session_id, state=state,
                              siada_config=SimpleNamespace(io=io, llm_config=config))
    data = SessionData(
        session_id=session_id, items=[{"role": "user", "content": "Full history"}],
        metadata={"model_name": config.model_name},
        context_snapshot={"session_id": session_id, "items": prefix + tail, "restore_generation": 2},
    )
    info = TokenCountingInfo("wire-model", "responses", "siada_responses")
    monkeypatch.setattr(context_usage, "context_token_counting_info", lambda _: info)
    monkeypatch.setattr(model_base_config, "get_extended_context_window", lambda _: None)
    count = Mock(return_value=24)
    monkeypatch.setattr(context_usage, "calculate_tokens", count)

    context_usage.publish_restored_context_usage(session, data)

    if tail:
        count.assert_called_once_with(info.model_name, tail, counting_info=info)
    else:
        count.assert_not_called()
    event = io._send_lifecycle_event.call_args.args[0]
    assert event["context_size"] == 108_127 + (24 if tail else 0)
    assert event["context_max"] == 560_000
    assert state.context_token_baseline is baseline


@pytest.mark.parametrize(
    ("anchor_owner", "generation", "prefix", "saved_model"),
    [
        ("different-session", 2, "Current context", "current-model"),
        ("synthetic-resume", 1, "Current context", "current-model"),
        ("synthetic-resume", 2, "Replaced context", "current-model"),
        ("synthetic-resume", 2, "Current context", "previous-model"),
    ],
)
def test_resume_recounts_when_the_baseline_cannot_describe_the_snapshot(
    monkeypatch, anchor_owner, generation, prefix, saved_model,
):
    from siada.services.session_management import SessionData

    session_id = "synthetic-resume"
    messages = [{"role": "user", "content": "Current context"}]
    baseline = RequestTokenBaseline(
        "test", [{"role": "user", "content": prefix}], 108_127, anchor_owner, restore_generation=generation,
    )
    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    session = SimpleNamespace(
        session_id=session_id, state=SimpleNamespace(openai_session=None, context_token_baseline=baseline),
        siada_config=SimpleNamespace(io=io, llm_config=SimpleNamespace(model_name="current-model")),
    )
    data = SessionData(session_id=session_id, items=[], metadata={"model_name": saved_model},
                       context_snapshot={"session_id": session_id, "items": messages, "restore_generation": 2})
    publish = Mock()
    monkeypatch.setattr(context_usage, "publish_context_usage", publish)

    context_usage.publish_restored_context_usage(session, data)

    publish.assert_called_once()
    assert publish.call_args.args[1] == messages
    assert publish.call_args.kwargs == {"instructions": None}
    io._send_lifecycle_event.assert_not_called()


def test_resume_estimates_legacy_snapshot_plus_native_tail(monkeypatch):
    from siada.services.session_management import SessionData
    from siada.session.task_message_state import RealApiMessage, TaskMessageState

    compressed = [{"role": "user", "content": "Compressed summary"}]
    tail = {"role": "assistant", "content": "Latest reply"}
    history = [
        {"role": "user", "content": "Old request"},
        {"role": "assistant", "content": "Cross-session row", "_injected": True},
        tail,
    ]
    task_state = TaskMessageState()
    task_state.reset_message_history(history)
    task_state.set_real_messages(RealApiMessage(real_api_history=compressed, last_index=0))
    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    session = SimpleNamespace(session_id="synthetic-resume", state=SimpleNamespace(
        openai_session=None, task_message_state=task_state,
    ), siada_config=SimpleNamespace(io=io, llm_config=SimpleNamespace()))
    data = SessionData(session_id=session.session_id, items=history, metadata={})
    publish = Mock()
    monkeypatch.setattr(context_usage, "publish_context_usage", publish)

    context_usage.publish_restored_context_usage(session, data)

    assert publish.call_args.args[1] == compressed + [tail]
    assert publish.call_args.kwargs == {"instructions": None}


def test_resume_without_acp_does_not_read_or_count_context(monkeypatch):
    count = Mock()
    monkeypatch.setattr(context_usage, "calculate_tokens", count)
    session = SimpleNamespace(siada_config=SimpleNamespace(io=SimpleNamespace(acp_enabled=False)))

    context_usage.publish_restored_context_usage(session, object())

    count.assert_not_called()


def test_resume_empty_prepared_context_does_not_fall_back_to_ui_history(monkeypatch):
    from siada.services.session_management import SessionData

    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    session = SimpleNamespace(session_id="synthetic-resume", state=SimpleNamespace(openai_session=None),
                              siada_config=SimpleNamespace(io=io, llm_config=SimpleNamespace()))
    data = SessionData(session_id=session.session_id, items=[{"role": "user", "content": "Old history"}],
                       metadata={}, context_snapshot={"session_id": session.session_id, "items": []})
    publish = Mock()
    monkeypatch.setattr(context_usage, "publish_context_usage", publish)

    context_usage.publish_restored_context_usage(session, data)

    assert publish.call_args.args[1] == []


def test_resume_owner_mismatch_does_not_publish_another_sessions_usage(monkeypatch):
    from siada.services.session_management import SessionData

    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    session = SimpleNamespace(session_id="current-session", siada_config=SimpleNamespace(io=io))
    publish = Mock()
    monkeypatch.setattr(context_usage, "publish_context_usage", publish)

    context_usage.publish_restored_context_usage(session, SessionData(session_id="old-session", items=[], metadata={}))

    publish.assert_not_called()


def test_resume_snapshot_failure_does_not_abort_or_publish_stale_usage(monkeypatch, tmp_path):
    from siada.foundation import eval_observer
    from siada.services.file_session import FileSession
    from siada.services.session_management import SessionData

    monkeypatch.setattr(eval_observer, "_get_factory", lambda: None)
    store = FileSession("synthetic-resume", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    monkeypatch.setattr(store, "get_context_snapshot_sync", Mock(side_effect=RuntimeError("Synthetic read failure")))
    io = SimpleNamespace(acp_enabled=True, _send_lifecycle_event=Mock())
    session = SimpleNamespace(session_id=store.session_id, state=SimpleNamespace(openai_session=store),
                              siada_config=SimpleNamespace(io=io))
    data = SessionData(session_id=store.session_id, items=[], metadata={})

    context_usage.publish_restored_context_usage(session, data)

    io._send_lifecycle_event.assert_not_called()
