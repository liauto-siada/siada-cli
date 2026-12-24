import asyncio

import pytest

from agents import RawResponsesStreamEvent, RunItemStreamEvent, ToolCallOutputItem
from openai.types.responses import (
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseTextDeltaEvent,
)

from siada.acp_server.runtime import SiadaTurnRunner


@pytest.fixture(autouse=True)
def isolated_conf(monkeypatch, tmp_path):
    """Model switches and startup must only access a synthetic configuration."""
    config_path = tmp_path / "conf.yaml"
    config_path.write_text(
        "# Keep this comment\n"
        "llm_config:\n"
        "  model: claude-sonnet-4.6\n"
        "  provider: anthropic\n"
        "  thinking: false\n"
        "preferred_language: en\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("siada.config.conf_store.get_conf_path", lambda: config_path)
    return config_path


class _DummyAgent:
    """Minimal weakref-able stand-in for a real agents.Agent instance."""


def test_runtime_creates_isolated_session_and_uses_streaming_runner(monkeypatch, tmp_path):
    runner = SiadaTurnRunner(agent_name="test-agent")
    calls = []

    class EmptyStreamResult:
        async def stream_events(self):
            if False:
                yield None

    async def fake_run_agent(**kwargs):
        calls.append(kwargs)
        return EmptyStreamResult()

    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", fake_run_agent)

    runner.create_session("acp-1", str(tmp_path))
    async def collect():
        return [chunk async for chunk in runner("acp-1", "hello")]

    result = asyncio.run(collect())

    assert result == []
    assert calls[0]["agent_name"] == "test-agent"
    # Raw ACP client text is wrapped in <user_input> tags at the runtime
    # entry point, mirroring the TUI entry points (see marker.wrap_user_input).
    assert calls[0]["user_input"] == "<user_input>hello</user_input>"
    assert calls[0]["workspace"] == str(tmp_path)
    assert calls[0]["stream"] is True


def _install_fake_slash_commands(runner, session_id, switch_event):
    """Bind a fake SlashCommands whose run() always returns switch_event."""

    class FakeSlashCommands:
        def run(self, session, text):
            return switch_event

    runner._slash_commands[session_id] = FakeSlashCommands()


def _collect_slash_updates(runner, session_id, text):
    # NOTE: a different async ``_collect`` (for runner __call__) already
    # exists further down this module — this helper must keep its own name
    # or the later definition shadows it.
    async def _run():
        return [update async for update in runner.run_slash_command(session_id, text)]

    return asyncio.run(_run())

def test_diff_command_returns_text_without_checkpoint_or_model_execution(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from siada.acp_server.runtime import AcpRuntimeSession
    from siada.services import workspace_diff
    from siada.support.slash_commands import SlashCommands

    class WorkspaceSession:
        siada_config = SimpleNamespace(workspace=str(tmp_path), io=Mock())

        @property
        def checkpoint_tracker(self):
            raise AssertionError("Diff must not access checkpoints")

        @property
        def checkpoint_service(self):
            raise AssertionError("Diff must not access checkpoints")

    runner = SiadaTurnRunner(agent_name="test-agent")
    current = WorkspaceSession()
    runner._sessions["diff-session"] = AcpRuntimeSession(str(tmp_path), current)
    slash = SlashCommands.__new__(SlashCommands)
    slash.io = current.siada_config.io
    runner._slash_commands["diff-session"] = slash
    reader = AsyncMock(return_value="diff --git a/a.txt b/a.txt\n+new")
    summary = AsyncMock(return_value=[])
    model = AsyncMock()
    monkeypatch.setattr(workspace_diff, "get_workspace_diff_summary", summary)
    monkeypatch.setattr(workspace_diff, "get_workspace_diff", reader)
    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", model)

    updates = _collect_slash_updates(runner, "diff-session", "/diff")

    assert "/diff" in slash.get_commands()
    assert len(updates) == 1
    assert updates[0].content.text == "diff --git a/a.txt b/a.txt\n+new"
    summary.assert_awaited_once_with(str(tmp_path))
    reader.assert_awaited_once_with(str(tmp_path))
    model.assert_not_called()
    current.siada_config.io.print_info.assert_not_called()
    current.siada_config.io.print_error.assert_not_called()


@pytest.mark.parametrize("prompt", ["/diff --staged", "/diff src/"])
def test_diff_command_rejects_arguments_without_starting_git(monkeypatch, tmp_path, prompt):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from siada.acp_server.runtime import AcpRuntimeSession
    from siada.services import workspace_diff
    from siada.support.slash_commands import SlashCommands

    current = SimpleNamespace(siada_config=SimpleNamespace(workspace=str(tmp_path), io=Mock()))
    runner = SiadaTurnRunner(agent_name="test-agent")
    runner._sessions["diff-session"] = AcpRuntimeSession(str(tmp_path), current)
    slash = SlashCommands.__new__(SlashCommands)
    runner._slash_commands["diff-session"] = slash
    reader = AsyncMock()
    monkeypatch.setattr(workspace_diff, "get_workspace_diff", reader)

    updates = _collect_slash_updates(runner, "diff-session", prompt)

    assert len(updates) == 1 and updates[0].content.text == "Error: Usage: /diff"
    reader.assert_not_awaited()


class _RecordingConnection:
    def __init__(self, *, fail: bool = False):
        self.notifications: list[tuple[str, dict]] = []
        self.fail = fail

    async def ext_notification(self, method, params):
        if self.fail:
            raise ConnectionError("synthetic disconnect")
        self.notifications.append((method, params))


def _collect_diff_updates(runner, request_id):
    async def _run():
        return [update async for update in runner.run_slash_command(
            "diff-session", "/diff", request_id,
        )]

    return asyncio.run(_run())


def _diff_runner(monkeypatch, tmp_path, *, read_failure: bool = False):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from siada.acp_server.runtime import AcpRuntimeSession
    from siada.services import workspace_diff
    from siada.services.workspace_diff import (
        WorkspaceCommit,
        WorkspaceDiffError,
        WorkspaceDiffFile,
    )
    from siada.support.slash_commands import SlashCommands

    current = SimpleNamespace(siada_config=SimpleNamespace(workspace=str(tmp_path), io=Mock()))
    runner = SiadaTurnRunner(agent_name="test-agent")
    runner._sessions["diff-session"] = AcpRuntimeSession(str(tmp_path), current)
    slash = SlashCommands.__new__(SlashCommands)
    runner._slash_commands["diff-session"] = slash

    async def summary(*_args):
        if read_failure:
            raise WorkspaceDiffError("synthetic read failure")
        return [WorkspaceDiffFile("a.txt", "M", 1, 0, False)]

    async def read(*_args):
        if read_failure:
            raise WorkspaceDiffError("synthetic read failure")
        return "diff --git a/a.txt b/a.txt\n+new"

    async def history(*_args, **_kwargs):
        return [WorkspaceCommit(
            "a" * 40, "a" * 7, (), "Ada", 1_700_000_000, "Add parser", "HEAD -> main",
        )]

    monkeypatch.setattr(workspace_diff, "get_workspace_diff_summary", summary)
    monkeypatch.setattr(workspace_diff, "get_workspace_diff", read)
    monkeypatch.setattr(workspace_diff, "get_commit_history", history)
    return runner


def test_diff_result_uses_the_correlated_command_result_notification(monkeypatch, tmp_path):
    runner = _diff_runner(monkeypatch, tmp_path)
    conn = _RecordingConnection()
    runner.set_connection(conn)

    updates = _collect_diff_updates(runner, "request-1")

    assert updates == []
    assert len(conn.notifications) == 1
    method, params = conn.notifications[0]
    assert method == "ui/commandResult"
    assert params["requestId"] == "request-1"
    assert params["command"] == "diff"
    assert params["content"] == "diff --git a/a.txt b/a.txt\n+new"
    assert params["files"] == [{
        "path": "a.txt", "status": "M", "additions": 1, "deletions": 0, "binary": False,
    }]
    assert params["commits"] == [{
        "hash": "a" * 40, "shortHash": "a" * 7, "parents": [], "author": "Ada",
        "authorTime": 1_700_000_000, "subject": "Add parser", "refs": "HEAD -> main",
    }]
    assert params["error"] is False
    assert params["queueId"] is None
    assert isinstance(params["commandId"], str) and params["commandId"]


def test_diff_read_failure_is_reported_inside_the_diff_view(monkeypatch, tmp_path):
    runner = _diff_runner(monkeypatch, tmp_path, read_failure=True)
    conn = _RecordingConnection()
    runner.set_connection(conn)

    assert _collect_diff_updates(runner, "request-1") == []
    method, params = conn.notifications[0]
    assert method == "ui/commandResult"
    assert params["content"] == "synthetic read failure"
    assert params["error"] is True


def test_diff_falls_back_to_an_agent_message_when_delivery_fails(monkeypatch, tmp_path):
    runner = _diff_runner(monkeypatch, tmp_path)
    runner.set_connection(_RecordingConnection(fail=True))

    updates = _collect_diff_updates(runner, "request-1")

    assert [update.content.text for update in updates] == [
        "diff --git a/a.txt b/a.txt\n+new",
    ]


def test_goal_command_handoff_replays_full_goal_text_wrapped(monkeypatch, tmp_path):
    """ACP /goal kickoff must persist the full "/goal <objective>" text wrapped
    in <user_input> tags — mirroring the CLI loop's
    Controller._build_pending_input_for_ai_analysis, so resumed/replayed
    history shows exactly what the human invoked instead of a bare objective."""
    from siada.support.slash_commands import SwitchEvent

    runner = SiadaTurnRunner(agent_name="test-agent")
    calls = []

    class EmptyStreamResult:
        async def stream_events(self):
            if False:
                yield None

    async def fake_run_agent(**kwargs):
        calls.append(kwargs)
        return EmptyStreamResult()

    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", fake_run_agent)

    runner.create_session("acp-goal", str(tmp_path))
    _install_fake_slash_commands(
        runner, "acp-goal",
        SwitchEvent(ai_analysis_prompt="使用worktree 增加功能", goal_command=True),
    )

    updates = _collect_slash_updates(runner, "acp-goal", "/goal 使用worktree 增加功能")

    assert updates == []
    assert calls[0]["user_input"] == "<user_input>/goal 使用worktree 增加功能</user_input>"


def test_non_goal_ai_analysis_handoff_stays_a_bare_wrapped_prompt(monkeypatch, tmp_path):
    """/init-style SwitchEvent handoffs (no goal_command marker) must keep the
    bare prompt unchanged — only the standard <user_input> wrap from
    __call__ applies, matching the CLI loop's goal_command=False branch."""
    from siada.support.slash_commands import SwitchEvent

    runner = SiadaTurnRunner(agent_name="test-agent")
    calls = []

    class EmptyStreamResult:
        async def stream_events(self):
            if False:
                yield None

    async def fake_run_agent(**kwargs):
        calls.append(kwargs)
        return EmptyStreamResult()

    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", fake_run_agent)

    runner.create_session("acp-init", str(tmp_path))
    _install_fake_slash_commands(
        runner, "acp-init",
        SwitchEvent(ai_analysis_prompt="analyze this codebase"),
    )

    updates = _collect_slash_updates(runner, "acp-init", "/init")

    assert updates == []
    assert calls[0]["user_input"] == "<user_input>analyze this codebase</user_input>"


@pytest.mark.parametrize("prompt", [
    "<system-reminder>Completion verifier result: not passed.</system-reminder>",
    '<system-reminder source="siada.runtime.retry">Continue.</system-reminder>',
    "<system_reminder>Continue verification.</system_reminder>",
])
def test_internal_reminder_handoff_reaches_runner_without_user_input_wrapper(
    monkeypatch, tmp_path, prompt,
):
    from siada.support.message_classifier import format_native_items_for_display
    from siada.support.slash_commands import SwitchEvent

    runner = SiadaTurnRunner(agent_name="test-agent")
    calls = []

    class EmptyStreamResult:
        async def stream_events(self):
            if False:
                yield None

    async def fake_run_agent(**kwargs):
        calls.append(kwargs)
        return EmptyStreamResult()

    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", fake_run_agent)
    runner.create_session("acp-retry", str(tmp_path))
    _install_fake_slash_commands(
        runner, "acp-retry", SwitchEvent(ai_analysis_prompt=prompt),
    )

    updates = _collect_slash_updates(runner, "acp-retry", "/retry")

    assert updates == []
    assert len(calls) == 1
    assert calls[0]["user_input"] == prompt
    assert format_native_items_for_display([
        {"role": "user", "content": calls[0]["user_input"]},
    ]) == []


def _make_stream_result(monkeypatch, events):
    class FakeStreamResult:
        async def stream_events(self):
            for event in events:
                yield event

    async def fake_run_agent(**_kwargs):
        return FakeStreamResult()

    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", fake_run_agent)


def test_runtime_maps_text_delta_to_agent_message_chunk(monkeypatch, tmp_path):
    runner = SiadaTurnRunner(agent_name="test-agent")
    _make_stream_result(
        monkeypatch,
        [
            RawResponsesStreamEvent(
                data=ResponseTextDeltaEvent(
                    content_index=0,
                    delta="Hello",
                    item_id="item-1",
                    logprobs=[],
                    output_index=0,
                    sequence_number=0,
                    type="response.output_text.delta",
                )
            )
        ],
    )
    runner.create_session("acp-1", str(tmp_path))

    updates = asyncio.run(_collect(runner, "acp-1", "hi"))

    assert len(updates) == 1
    assert updates[0].session_update == "agent_message_chunk"
    assert updates[0].content.text == "Hello"


def test_runtime_maps_reasoning_delta_to_agent_thought_chunk(monkeypatch, tmp_path):
    runner = SiadaTurnRunner(agent_name="test-agent")
    _make_stream_result(
        monkeypatch,
        [
            RawResponsesStreamEvent(
                data=ResponseReasoningSummaryTextDeltaEvent(
                    delta="thinking...",
                    item_id="item-1",
                    output_index=0,
                    sequence_number=0,
                    summary_index=0,
                    type="response.reasoning_summary_text.delta",
                )
            )
        ],
    )
    runner.create_session("acp-1", str(tmp_path))

    updates = asyncio.run(_collect(runner, "acp-1", "hi"))

    assert len(updates) == 1
    assert updates[0].session_update == "agent_thought_chunk"
    assert updates[0].content.text == "thinking..."


def test_runtime_maps_tool_call_lifecycle(monkeypatch, tmp_path):
    tool_call = ResponseFunctionToolCall(
        arguments="",
        call_id="call-1",
        name="read_file",
        type="function_call",
        status="in_progress",
    )
    completed_call = tool_call.model_copy(update={"arguments": '{"path":"a.py"}'})

    runner = SiadaTurnRunner(agent_name="test-agent")
    _make_stream_result(
        monkeypatch,
        [
            RawResponsesStreamEvent(
                data=ResponseOutputItemAddedEvent(
                    item=tool_call, output_index=0, sequence_number=0, type="response.output_item.added"
                )
            ),
            RawResponsesStreamEvent(
                data=ResponseFunctionCallArgumentsDeltaEvent(
                    delta='{"path":"a.py"}',
                    item_id="item-1",
                    output_index=0,
                    sequence_number=1,
                    type="response.function_call_arguments.delta",
                )
            ),
            RawResponsesStreamEvent(
                data=ResponseOutputItemDoneEvent(
                    item=completed_call, output_index=0, sequence_number=2, type="response.output_item.done"
                )
            ),
            RunItemStreamEvent(
                name="tool_output",
                item=ToolCallOutputItem(
                    agent=_DummyAgent(),
                    raw_item={"call_id": "call-1"},
                    output="file contents",
                ),
            ),
        ],
    )
    runner.create_session("acp-1", str(tmp_path))

    updates = asyncio.run(_collect(runner, "acp-1", "hi"))

    assert [u.session_update for u in updates] == ["tool_call", "tool_call_update", "tool_call_update"]
    start, in_progress, completed = updates
    assert start.tool_call_id == "call-1"
    assert start.title == "read_file"
    assert start.status == "pending"
    assert in_progress.tool_call_id == "call-1"
    assert in_progress.status == "in_progress"
    assert in_progress.raw_input == {"path": "a.py"}
    assert completed.tool_call_id == "call-1"
    assert completed.status == "completed"
    assert completed.raw_output == "file contents"
    assert completed.content[0].content.text == "file contents"


async def _collect(runner, session_id, prompt):
    return [chunk async for chunk in runner(session_id, prompt)]


def test_list_available_models_returns_known_model_names():
    runner = SiadaTurnRunner()

    models = runner.list_available_models()

    assert "claude-sonnet-4.6" in models


def test_set_model_switches_the_session_llm_config(tmp_path):
    runner = SiadaTurnRunner()
    runner.create_session("acp-1", str(tmp_path))
    original_model = runner.get_model("acp-1")

    other_model = next(m for m in runner.list_available_models() if m != original_model)
    runner.set_model("acp-1", other_model)

    assert runner.get_model("acp-1") == other_model


def test_set_model_preserves_the_configured_provider(tmp_path):
    """Regression test: switching models must not wipe out `provider`
    (e.g. "li"), otherwise `get_provider(None)` blows up on the next prompt.
    """
    runner = SiadaTurnRunner()
    runner.create_session("acp-1", str(tmp_path))
    session = runner._sessions["acp-1"].session
    original_provider = session.siada_config.llm_config.provider
    assert original_provider

    other_model = next(
        m for m in runner.list_available_models()
        if m != runner.get_model("acp-1")
    )
    runner.set_model("acp-1", other_model)

    assert session.siada_config.llm_config.provider == original_provider


def test_acp_model_selection_persists_and_survives_runtime_restart(tmp_path, isolated_conf):
    from siada.acp_server.acp_agent import SiadaAcpAgent
    from siada.config.conf_store import read_conf_dict

    runner = SiadaTurnRunner()
    agent = SiadaAcpAgent(
        turn_runner=runner,
        session_creator=runner.create_session,
        model_lister=runner.list_available_models,
        model_getter=runner.get_model,
        model_setter=runner.set_model,
    )
    session = asyncio.run(agent.new_session(cwd=str(tmp_path)))
    other_model = next(
        m for m in runner.list_available_models()
        if m != runner.get_model(session.session_id)
    )
    before = read_conf_dict()

    response = asyncio.run(agent.set_config_option(
        config_id="model", session_id=session.session_id, value=other_model,
    ))

    assert response.config_options[0].current_value == other_model
    before["llm_config"]["model"] = other_model
    assert read_conf_dict() == before
    assert "# Keep this comment" in isolated_conf.read_text(encoding="utf-8")

    restarted = SiadaTurnRunner()
    restarted.create_session("acp-restarted", str(tmp_path))
    assert restarted.get_model("acp-restarted") == other_model


def test_set_model_save_failure_keeps_live_model_and_reports_error(monkeypatch, tmp_path):
    runner = SiadaTurnRunner()
    runner.create_session("acp-1", str(tmp_path))
    original_config = runner._sessions["acp-1"].session.siada_config.llm_config
    other_model = next(
        m for m in runner.list_available_models()
        if m != original_config.model_name
    )
    monkeypatch.setattr("siada.config.conf_store.save_conf_fields", lambda _fields: False)

    with pytest.raises(RuntimeError, match="Failed to save selected model to conf.yaml"):
        runner.set_model("acp-1", other_model)

    assert runner._sessions["acp-1"].session.siada_config.llm_config is original_config
