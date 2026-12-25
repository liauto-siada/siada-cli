"""Turn hooks stage context before execution and stop without a model call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from siada.entrypoint.interaction.turn_policy import TurnPolicy
from siada.services.plugins.types import HookResponse
from siada.session.session_models import SessionState


def make_policy(monkeypatch, responses):
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)
    monkeypatch.setattr("siada.services.plugins.hook_runner.set_active", Mock())
    io = SimpleNamespace(print_hook=Mock(), print_warning=Mock())
    runner = SimpleNamespace(set_workspace=Mock(), run_with_result=AsyncMock(
        side_effect=lambda event, *args: responses.get(event, []),
    ))
    policy = TurnPolicy(SimpleNamespace(io=io), SimpleNamespace(hook_runner=runner), Mock())
    monkeypatch.setattr(policy, "_maybe_reset_goal_on_new_turn", Mock())
    monkeypatch.setattr(policy, "_maybe_run_goal_verifier", AsyncMock(side_effect=lambda t, s, d, r: r))
    monkeypatch.setattr(policy, "_maybe_await_background_subtask_summary", AsyncMock(side_effect=lambda t, s, r: r))
    session = SimpleNamespace(session_id="synthetic", siada_config=SimpleNamespace(workspace=None), state=SessionState())
    return policy, session, runner, io


@pytest.mark.asyncio
async def test_preturn_and_prompt_context_is_ready_before_turn(monkeypatch):
    policy, session, runner, io = make_policy(monkeypatch, {
        "PreTurn": [HookResponse(message="UI only"), HookResponse(additional_context="pre", message="")],
        "UserPromptSubmit": [HookResponse(additional_context="prompt")],
        "Stop": [HookResponse(additional_context="stop")],
        "PostTurn": [HookResponse(additional_context="post")],
    })

    async def execute(_):
        assert session.state.pending_runtime_state["pending_notifications"] == ["pre", "prompt"]
        return None

    await policy.execute(SimpleNamespace(execute=execute), "hello", session)
    assert session.state.pending_runtime_state["pending_notifications"] == ["pre", "prompt"]
    assert [call.args[0] for call in io.print_hook.call_args_list] == ["UI only", "prompt", "stop", "post"]
    assert [call.args[0] for call in runner.run_with_result.call_args_list] == [
        "PreTurn", "UserPromptSubmit", "Stop", "PostTurn",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["PreTurn", "UserPromptSubmit"])
async def test_hook_stop_prevents_turn_execution(event, monkeypatch):
    policy, session, runner, io = make_policy(monkeypatch, {
        event: [HookResponse(continue_=False, stop_reason="synthetic blocked")],
    })
    turn = SimpleNamespace(execute=AsyncMock())
    assert await policy.execute(turn, "hello", session) is None
    turn.execute.assert_not_awaited()
    assert "Stop" not in [call.args[0] for call in runner.run_with_result.call_args_list]
    io.print_hook.assert_called_once_with("synthetic blocked", event, status="stopped")


@pytest.mark.asyncio
async def test_staging_failure_prevents_turn_execution(monkeypatch):
    policy, session, _, _ = make_policy(monkeypatch, {
        "PreTurn": [HookResponse(additional_context="synthetic notice")],
    })
    monkeypatch.setattr("siada.services.session_runtime_state.stage_session_notification_async",
                        AsyncMock(side_effect=OSError("synthetic storage failure")))
    turn = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(OSError, match="storage failure"):
        await policy.execute(turn, "hello", session)
    turn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_start_output_is_staged_and_session_end_is_display_only(monkeypatch):
    policy, session, _, io = make_policy(monkeypatch, {
        "SessionStart": [HookResponse(additional_context="startup")],
        "SessionEnd": [HookResponse(additional_context="finished")],
    })
    monkeypatch.setattr(policy, "_pause_goal_on_interrupt", Mock())
    await policy.start_session(session)
    await policy.end_session(session, "normal")
    assert session.state.pending_runtime_state["pending_notifications"] == ["startup"]
    assert [call.args[0] for call in io.print_hook.call_args_list] == ["startup", "finished"]


@pytest.mark.asyncio
async def test_on_error_output_is_display_only(monkeypatch):
    policy, session, _, io = make_policy(monkeypatch, {
        "OnError": [HookResponse(additional_context="failure notice")],
    })
    turn = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError("synthetic turn failure")))

    with pytest.raises(RuntimeError, match="synthetic turn failure"):
        await policy.execute(turn, "hello", session)

    assert session.state.pending_runtime_state is None
    assert [call.args[0] for call in io.print_hook.call_args_list] == ["failure notice"]


@pytest.mark.asyncio
async def test_session_start_stop_prevents_model_calls(monkeypatch):
    policy, session, _, _ = make_policy(monkeypatch, {
        "SessionStart": [HookResponse(continue_=False, stop_reason="startup rejected")],
    })
    await policy.start_session(session)
    turn = SimpleNamespace(execute=AsyncMock())
    assert await policy.execute(turn, "hello", session) is None
    turn.execute.assert_not_awaited()