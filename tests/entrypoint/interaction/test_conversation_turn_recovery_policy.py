"""Recovery budgets, admission failures, and cancellation stay bounded."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import httpx2
import pytest
from agents.exceptions import ModelBehaviorError
from openai import APIError

from siada.entrypoint.interaction.turn.conversation_turn import ConversationTurn
from siada.provider.retry import MissingFinalResponseError
from siada.services.session_storage import ContextVersionConflict
from siada.services.siada_runner import SiadaRunner


def make_turn(monkeypatch, commitments=()):
    turn = ConversationTurn.__new__(ConversationTurn)
    turn.config = SimpleNamespace(
        agent_name="synthetic", workspace=".", io=SimpleNamespace(print_warning=Mock()),
    )
    turn.session = SimpleNamespace(openai_session=object())
    bridge = SimpleNamespace(input_was_committed=AsyncMock(side_effect=commitments)) if commitments else None
    monkeypatch.setattr(
        "siada.services.effective_context_session.capture_effective_run",
        lambda storage: nullcontext(SimpleNamespace(bridge=bridge)),
    )
    turn._current_message_id = "old-message"
    turn._stream_start_id = "old-stream"
    turn.got_content_part = True
    turn.got_function_call_part = False
    turn._emit_message_end = Mock()
    return turn


def missing():
    return MissingFinalResponseError(
        model="synthetic", response_id="resp-test",
        last_event="response.output_text.delta", output_exposed=True,
    )


def test_continuation_notice_is_hidden_from_resumed_user_history():
    from siada.support.message_classifier import _is_whole_system_reminder

    assert _is_whole_system_reminder(ConversationTurn._STREAM_RECOVERY_INPUT)


@pytest.mark.asyncio
async def test_checkpoint_restore_preserves_original_error_without_replay(monkeypatch):
    turn = make_turn(monkeypatch, [ContextVersionConflict("restored during run")])
    error = missing()
    run = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    turn.output_stream_content = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as caught:
        await turn._run_stream_with_recovery("original task")
    assert caught.value is error
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_unsupported_input_shape_preserves_original_error(monkeypatch):
    turn = make_turn(monkeypatch)
    error = missing()
    run = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    turn.output_stream_content = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as caught:
        await turn._run_stream_with_recovery(["unsupported item"])
    assert caught.value is error
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_committed_input_uses_continuation(monkeypatch):
    turn = make_turn(monkeypatch, [True])
    final = SimpleNamespace(final_output="ok")
    run = AsyncMock(side_effect=[httpx.ConnectError("interrupted"), final])
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    turn.output_stream_content = AsyncMock()
    assert await turn._run_stream_with_recovery("task") is final
    assert run.await_args.kwargs["user_input"] == turn._STREAM_RECOVERY_INPUT


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    missing(),
    httpx.ReadTimeout("interrupted"),
    httpx2.ReadTimeout("interrupted"),
    httpx2.ConnectError("interrupted"),
    httpx2.RemoteProtocolError("interrupted"),
    APIError(
        "Connection prematurely closed DURING response",
        request=httpx.Request("POST", "https://model.test"),
        body={"code": "stream_error", "type": "server_error"},
    ),
])
async def test_exhaustion_preserves_last_error_and_durable_input(error, monkeypatch):
    turn = make_turn(monkeypatch, [True, True])
    run = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    turn.output_stream_content = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as caught:
        await turn._run_stream_with_recovery("task")
    assert caught.value is error
    assert run.await_count == 3
    assert [call.kwargs["user_input"] for call in run.await_args_list] == [
        "task", turn._STREAM_RECOVERY_INPUT, turn._STREAM_RECOVERY_INPUT,
    ]
    assert [call.args[0] for call in sleep.await_args_list] == [1, 2]
    first, second, third = [call.kwargs["throughput_turn"] for call in run.await_args_list]
    assert first is second is third
    assert turn._stream_start_id is None
    turn._emit_message_end.assert_called_with("answer")


@pytest.mark.asyncio
async def test_setup_failure_before_admission_reuses_original_multimodal_input(monkeypatch):
    turn = make_turn(monkeypatch)
    final = SimpleNamespace(final_output="ok")
    run = AsyncMock(side_effect=[httpx.ConnectError("setup failed"), final])
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    turn.output_stream_content = AsyncMock()
    original = [{"role": "user", "content": [{"type": "input_text", "text": "task"}]}]
    assert await turn._run_stream_with_recovery(original) is final
    assert all(call.kwargs["user_input"] is original for call in run.await_args_list)
    assert turn.current_result is final
    assert not hasattr(turn, "_result_ready")


@pytest.mark.asyncio
async def test_missing_receipts_reuse_the_original_input(monkeypatch):
    turn = make_turn(monkeypatch, [False])
    final = SimpleNamespace(final_output="ok")
    run = AsyncMock(side_effect=[httpx.ConnectError("setup failed"), final])
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    turn.output_stream_content = AsyncMock()
    assert await turn._run_stream_with_recovery("original task") is final
    assert [call.kwargs["user_input"] for call in run.await_args_list] == [
        "original task", "original task",
    ]


@pytest.mark.asyncio
async def test_storage_read_failure_prevents_continuation(monkeypatch):
    turn = make_turn(monkeypatch, [OSError("storage unavailable")])
    run = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    turn.output_stream_content = AsyncMock(side_effect=missing())
    with pytest.raises(OSError, match="storage unavailable"):
        await turn._run_stream_with_recovery("task")
    assert run.await_count == 1
    turn.config.io.print_warning.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("invalid"), ModelBehaviorError("unrelated"),
                                 httpx2.LocalProtocolError("invalid request"),
                                 asyncio.CancelledError()])
async def test_nontransport_errors_and_cancellation_do_not_recover(error, monkeypatch):
    turn = make_turn(monkeypatch)
    run = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    turn.output_stream_content = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        await turn._run_stream_with_recovery("task")
    assert run.await_count == 1
    turn.config.io.print_warning.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_during_backoff_prevents_new_run(monkeypatch):
    turn = make_turn(monkeypatch, [True])
    run = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(SiadaRunner, "run_agent", run)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError()))
    turn.output_stream_content = AsyncMock(side_effect=missing())
    with pytest.raises(asyncio.CancelledError):
        await turn._run_stream_with_recovery("task")
    assert run.await_count == 1
    assert turn.current_result is None
    assert not hasattr(turn, "_result_ready")