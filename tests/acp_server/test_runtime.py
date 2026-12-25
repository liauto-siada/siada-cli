import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from acp import RequestError
from acp.schema import Implementation
from agents import RawResponsesStreamEvent, RunItemStreamEvent, ToolCallOutputItem
from filelock import FileLock
from openai.types.responses import (
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseTextDeltaEvent,
)

from siada.acp_server.acp_agent import SiadaAcpAgent
from siada.acp_server.prompt_content import AcpPrompt
from siada.acp_server.runtime import SiadaTurnRunner
from siada.services.background_task_state import ActiveSessionError
from siada.services.cache_usage import CacheUsage
from siada.services.file_session import FileSession
from siada.services.response_throughput import ResponseTimingSample, ThroughputTurn
from siada.session.session_manager import RunningSessionManager
from siada.session.ownership import SessionOwner, SessionOwnershipManager
from siada.utils import DirectoryUtils


@pytest.fixture(autouse=True)
def isolated_conf(monkeypatch, tmp_path):
    """Isolate configuration and persisted sessions from the user's history."""
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path / "sessions-data"))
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


@pytest.mark.asyncio
async def test_desktop_status_uses_session_metrics_and_caches_balance(monkeypatch, tmp_path):
    from agents.usage import InputTokensDetails, Usage

    monkeypatch.setattr(RunningSessionManager, "_create_telemetry_hook", lambda *_: None)
    quota = Mock(return_value="74.25%")
    monkeypatch.setattr("siada.services.quota_service.get_quota_usage", quota)
    runner = SiadaTurnRunner()
    agent = SiadaAcpAgent(runner, runner.create_session, status_getter=runner.get_conversation_status)
    greeting = await agent.initialize(1, client_info=Implementation(name="siada-desktop", version="1"))
    assert greeting.agent_capabilities.field_meta["siada"]["conversationStatus"] is True
    first = (await agent.new_session(str(tmp_path))).session_id
    second = (await agent.new_session(str(tmp_path))).session_id
    first_session = runner._sessions[first].session
    first_session.siada_config.llm_config.context_window = 200_000
    runner._sessions[second].session.siada_config.auto_compact = False
    state = first_session.state
    state.usage = Usage(
        input_tokens=800, input_tokens_details=InputTokensDetails(cached_tokens=400, cache_write_tokens=0),
    )
    state.cache_usage = CacheUsage(cache_read=1800, prompt_total=3000)
    state.throughput_turn = ThroughputTurn()
    state.throughput_turn.add(ResponseTimingSample(100, 3, 0.5, 1))
    state.ttft_samples.extend([0.3, 0.5, 0.7])

    used, empty = await asyncio.gather(*[
        agent.ext_method("session/status", {"sessionId": session_id}) for session_id in (first, second)
    ])
    assert used == {
        "balance": "74.25%", "contextTokens": 1200, "contextLimit": used["contextLimit"],
        "contextCompactionThreshold": 140_000,
        "tokensPerSecond": 50, "ttftP90Seconds": 0.7, "cacheHitPercent": 60,
    }
    assert used["contextLimit"] > used["contextTokens"]
    assert empty == {
        "balance": "74.25%", "contextTokens": None, "contextLimit": empty["contextLimit"],
        "contextCompactionThreshold": None,
        "tokensPerSecond": None, "ttftP90Seconds": None, "cacheHitPercent": None,
    }
    quota.assert_called_once_with()
    with pytest.raises(RequestError, match="Unknown session"):
        await agent.ext_method("session/status", {"sessionId": "unknown"})
    greeting = await agent.initialize(1, client_info=Implementation(name="siada-web", version="1"))
    assert "conversationStatus" not in greeting.agent_capabilities.field_meta["siada"]
    with pytest.raises(RequestError, match="Method not supported"):
        await agent.ext_method("session/status", {"sessionId": first})


@pytest.mark.asyncio
async def test_recent_sessions_report_creation_source_and_resume_visibility(monkeypatch, tmp_path):
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path / "sessions-data"))
    monkeypatch.setattr(RunningSessionManager, "_create_telemetry_hook", lambda *_: None)
    cwd = str(tmp_path.resolve())
    runner = SiadaTurnRunner()
    desktop = SiadaAcpAgent(
        runner, runner.create_session, session_lister=runner.list_sessions,
        session_restorer=runner.restore_session, history_store=runner.history_store,
    )
    cli = SiadaAcpAgent(runner, runner.create_session, history_store=runner.history_store)
    await desktop.initialize(1, client_info=Implementation(name="siada-desktop", version="1.0"))
    desktop_id = (await desktop.new_session(cwd)).session_id
    empty_id = (await desktop.new_session(cwd)).session_id
    cli_id = (await cli.new_session(cwd)).session_id
    for session_id, text in [(desktop_id, "Desktop question"), (cli_id, "CLI question")]:
        await runner.history_store(session_id).add_items([{"role": "user", "content": text}])

    await desktop.resume_session(cwd=cwd, session_id=cli_id)
    desktop_metadata = runner.history_store(desktop_id).metadata_file
    cli_metadata = runner.history_store(cli_id).metadata_file
    assert json.loads(desktop_metadata.read_bytes())["session_source"] == "desktop"
    assert "session_source" not in json.loads(cli_metadata.read_bytes())

    # A fresh runner only has the saved metadata, as on an app restart.
    fresh_runner = SiadaTurnRunner()
    fresh = SiadaAcpAgent(fresh_runner, session_lister=fresh_runner.list_sessions)
    expected = {
        desktop_id: {"sessionSource": "desktop", "empty": False},
        empty_id: {"sessionSource": "desktop", "empty": True},
        cli_id: {"sessionSource": "cli", "empty": False},
    }
    for scope in (None, cwd):
        response = await fresh.list_sessions(cwd=scope)
        sessions = response.model_dump(by_alias=True)["sessions"]
        assert {entry["sessionId"]: entry["_meta"]["siada"] for entry in sessions} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
async def test_active_session_replays_saved_history_without_restoring(tmp_path, monkeypatch, prepared):
    monkeypatch.setattr(RunningSessionManager, "_create_telemetry_hook", lambda *_: None)
    cwd = str(tmp_path)
    session_id = "active-session"
    store = FileSession(session_id, DirectoryUtils.get_global_sessions_dir(cwd), project_root=cwd)
    await store.add_items([
        {"role": "user", "content": "Saved question"},
        {"role": "user", "content": "Hidden injection", "_injected": True},
        {"role": "assistant", "content": "Saved answer"},
    ])
    if prepared:
        await asyncio.to_thread(store.migrate_to_jsonl_sync)
    runner = SiadaTurnRunner()
    agent = SiadaAcpAgent(
        runner, session_restorer=runner.restore_session, history_lister=runner.load_history_messages,
        saved_history_lister=runner.load_saved_history_messages, history_store=runner.history_store,
    )
    connection = SimpleNamespace(session_update=AsyncMock())
    agent.on_connect(connection)
    await agent.initialize(1, client_info=Implementation(name="siada-desktop", version="1"))
    directory = store.session_folder / "managed_agents"
    directory.mkdir(exist_ok=True)
    lease = FileLock(str(directory / ".runtime.lease"))
    with lease.acquire():
        before = {path: path.read_bytes() for path in store.session_folder.glob("*.json*")}
        loaded = await agent.load_session(cwd=cwd, session_id=session_id)
        assert loaded.field_meta["siada"]["readOnlyReason"].startswith("This session is active")
        assert [call.args[1].content.text for call in connection.session_update.await_args_list] == [
            "Saved question", "Saved answer",
        ]
        assert runner.history_store(session_id) is None
        assert {path: path.read_bytes() for path in store.session_folder.glob("*.json*")} == before
        with pytest.raises(RequestError, match="read-only"):
            await agent.prompt(session_id, [])
        with pytest.raises(ActiveSessionError):
            await agent.resume_session(cwd=cwd, session_id=session_id)
        await agent.initialize(1, client_info=Implementation(name="siada-web", version="1"))
        with pytest.raises(ActiveSessionError):
            await agent.load_session(cwd=cwd, session_id=session_id)

    await agent.initialize(1, client_info=Implementation(name="siada-desktop", version="1"))
    loaded = await agent.load_session(cwd=cwd, session_id=session_id)
    assert "siada" not in (loaded.field_meta or {})
    assert runner.history_store(session_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_cli_turn_is_listed_before_history_writes(monkeypatch, tmp_path, outcome):
    from siada.entrypoint.interaction.turn.conversation_turn import ConversationTurn
    from siada.entrypoint.interaction.turn_policy import TurnPolicy
    from siada.services.session_management import list_acp_sessions

    cwd = str(tmp_path)
    store = FileSession("cli-new", DirectoryUtils.get_global_sessions_dir(cwd), project_root=cwd)
    config = SimpleNamespace(workspace=cwd)
    session = SimpleNamespace(siada_config=config, state=SimpleNamespace(openai_session=store), openai_session=store)
    policy = TurnPolicy(config, SimpleNamespace(), None)
    turn = ConversationTurn(config, session, SimpleNamespace())
    monkeypatch.setattr(policy, "_maybe_reset_goal_on_new_turn", Mock())
    monkeypatch.setattr(policy, "_maybe_run_goal_verifier", AsyncMock(return_value=None))
    monkeypatch.setattr(policy, "_maybe_await_background_subtask_summary", AsyncMock(return_value=None))
    monkeypatch.setattr(policy, "_pause_goal_on_interrupt", Mock())
    before = json.loads(store.metadata_file.read_bytes())["last_updated"]
    started_at = None

    async def simulate_turn(_):
        nonlocal started_at
        entry = list_acp_sessions()[0]
        started_at = entry["updated_at"]
        assert entry["meta"]["siada"] == {
            "sessionSource": "cli", "empty": True, "lastPromptAt": started_at, "cliTurnStatus": "running",
        }
        with monkeypatch.context() as process_check:
            process_check.setattr(
                "siada.services.session_management.psutil.Process",
                lambda _: SimpleNamespace(create_time=lambda: -1),
            )
            assert list_acp_sessions()[0]["meta"]["siada"]["cliTurnStatus"] == "cancelled"
        if outcome == "cancelled":
            raise asyncio.CancelledError
        await store.add_items([{"role": "user", "content": "CLI question"}])
        if outcome == "failed":
            turn.error = RuntimeError("synthetic model failure")

    monkeypatch.setattr(turn, "execute", simulate_turn)
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await policy.execute(turn, "CLI question", session)
    else:
        await policy.execute(turn, "CLI question", session)
    assert started_at and started_at != before
    entry = list_acp_sessions(cwd)[0]
    assert entry["updated_at"] == started_at
    assert entry["meta"]["siada"]["cliTurnStatus"] == outcome

    SessionOwnershipManager.record_desktop_prompt(store.session_folder)
    updated = list_acp_sessions(cwd)[0]
    assert updated["updated_at"] > started_at
    assert updated["meta"]["siada"]["sessionSource"] == "cli"
    assert updated["meta"]["siada"]["cliTurnStatus"] is None


def test_legacy_cli_running_requires_a_live_runtime_lease(tmp_path):
    from siada.services.session_management import list_acp_sessions

    cwd = str(tmp_path)
    store = FileSession("legacy-cli", DirectoryUtils.get_global_sessions_dir(cwd), project_root=cwd)
    store.add_items_sync([{"role": "user", "content": "Terminal question"}])
    runtime = store.session_folder / "managed_agents"
    runtime.mkdir()
    lease = FileLock(runtime / ".runtime.lease")

    for scope in (None, cwd):
        with SessionOwnershipManager.owned_turn(store.session_folder, SessionOwner.CLI):
            with lease:
                entry = list_acp_sessions(scope)[0]
                assert entry["meta"]["siada"]["cliTurnStatus"] == "running"
                assert entry["updated_at"] == json.loads(store.metadata_file.read_bytes())["last_updated"]
            # Ownership can remain after a crash, but the OS releases the lease.
            assert "cliTurnStatus" not in list_acp_sessions(scope)[0]["meta"]["siada"]


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonl", [False, True])
async def test_recent_session_title_uses_user_text_after_desktop_context(monkeypatch, tmp_path, jsonl):
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path / "sessions-data"))
    cwd = str(tmp_path.resolve())
    store = FileSession("desktop-title", DirectoryUtils.get_global_sessions_dir(cwd),
                        project_root=cwd, default_to_jsonl=jsonl)
    context = "<siada-journal-context>\n" + "Background " * 30 + "</siada-journal-context>\n\n"
    text = f"<user_input>{context}<siada-journal-location>#goals</siada-journal-location>\n\n"
    text += "<siada-current-interface>One screenshot</siada-current-interface>\n\n分析当前项目</user_input>"
    await store.add_items([{"role": "user", "content": [{"type": "input_text", "text": text}]}])
    metadata = json.loads(store.metadata_file.read_bytes())
    assert metadata["first_user_message"] == "分析当前项目"
    assert store.get_history_items_sync()[0]["content"][0]["text"] == text

    # Simulate metadata from an earlier version while preserving the real history.
    metadata["first_user_message"] = text[:100]
    old_metadata = json.dumps(metadata).encode()
    store.metadata_file.write_bytes(old_metadata)
    runner = SiadaTurnRunner()
    for scope in (None, cwd):
        sessions = runner.list_sessions(cwd=scope)
        assert [session["title"] for session in sessions] == ["分析当前项目"]
    assert store.metadata_file.read_bytes() == old_metadata


@pytest.mark.parametrize("metadata, expected", [
    ({"custom_name": "Manual name", "title": "Saved title"}, "Manual name"),
    ({"custom_name": " ", "title": "Saved title"}, "Saved title"),
    ({}, "Original question"),
])
def test_session_list_prefers_saved_name_over_first_question(monkeypatch, tmp_path, metadata, expected):
    monkeypatch.setattr("siada.utils.SIADA_HOME", tmp_path / "siada-home")
    runner = SiadaTurnRunner()
    runner.create_session("old", str(tmp_path))
    store = runner.history_store("old")
    store.add_items_sync([{
        "role": "user", "content": "<user_input>Original question</user_input>",
    }])
    store._write_metadata({**store._read_metadata(), **metadata})
    assert runner.list_sessions(str(tmp_path))[0]["title"] == expected
    assert runner.list_sessions()[0]["title"] == expected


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
    parts = [
        {"type": "input_image", "detail": "auto", "image_url": "data:image/png;base64,cG5n"},
        {"type": "input_text", "text": "attached notes"},
    ]

    async def collect_multimodal():
        return [chunk async for chunk in runner("acp-1", AcpPrompt("review", parts))]

    assert asyncio.run(collect_multimodal()) == []
    assert calls[1]["user_input"] == [{
        "role": "user",
        "content": [{"type": "input_text", "text": "<user_input>review</user_input>"}, *parts],
    }]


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


def test_acp_startup_resolves_remote_only_model_before_first_session(monkeypatch, tmp_path, isolated_conf):
    from siada.acp_server import main as acp_main
    from siada.models import model_base_config as models

    model = models.ModelBaseConfig(model_name="synthetic-remote", context_window=64000)
    isolated_conf.write_text("llm_config:\n  model: synthetic-remote\n  provider: anthropic\n")
    monkeypatch.setattr(models, "_user_model_settings", None)
    monkeypatch.setattr(models, "_remote_model_configs", None)
    monkeypatch.setattr(models, "_remote_catalogue_revision", None)
    monkeypatch.setattr(models, "_remote_startup_initialized", False)
    monkeypatch.setattr(models, "_is_remote_model_config_fetch_enabled", lambda: True)
    monkeypatch.setattr(models, "_remote_model_cache_path", lambda _url: tmp_path / "catalogue.json")
    monkeypatch.setattr(models, "_current_user_id", lambda: None)
    monkeypatch.setattr(models, "_start_remote_pricing_fetch", lambda *_args: None)
    monkeypatch.setattr(models, "_ensure_remote_fetch_started", lambda *_args: None)
    monkeypatch.setattr(models, "_remote_fetch_started", False)
    monkeypatch.setattr(models, "_request_remote_model_configs", lambda _url: [model])
    monkeypatch.setattr(acp_main, "_configure_file_logging", lambda: None)
    monkeypatch.setattr("siada.provider.provider_factory.stop_provider_admission", lambda: None)
    monkeypatch.setattr("siada.provider.provider_factory.shutdown_provider_runtime", AsyncMock())

    async def serve_first_session(agent, **_kwargs):
        reply = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        assert reply.config_options[0].current_value == model.model_name
        assert reply.config_options[0].options[0].value == model.model_name

    monkeypatch.setattr(acp_main, "run_agent", serve_first_session)
    acp_main.main()


@pytest.mark.asyncio
async def test_retained_session_replaces_or_revokes_mcp_servers(tmp_path):
    from acp.schema import HttpMcpServer, SseMcpServer

    runner = SiadaTurnRunner()
    agent = SiadaAcpAgent(runner, runner.create_session, session_restorer=runner.restore_session)
    cwd = str(tmp_path)
    http = HttpMcpServer(type="http", name="first", url="https://one.example.test/mcp", headers=[])
    sse = SseMcpServer(type="sse", name="second", url="https://two.example.test/sse", headers=[])
    sid = (await agent.new_session(cwd=cwd, mcp_servers=[http])).session_id
    assert [c.type for c in runner._session_mcp_configs[sid]] == ["http"]
    await agent.resume_session(session_id=sid, cwd=cwd, mcp_servers=[sse])
    assert [c.url for c in runner._session_mcp_configs[sid]] == [sse.url]
    await agent.load_session(session_id=sid, cwd=cwd)
    assert [c.url for c in runner._session_mcp_configs[sid]] == [sse.url]
    await agent.load_session(session_id=sid, cwd=cwd, mcp_servers=[])
    assert not runner._session_mcp_configs.get(sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_session_mcp_stdio_lives_until_the_turn_closes(tmp_path, monkeypatch, cancel):
    import sys
    from siada.config.mcp_config import MCPServerConfig

    runner = SiadaTurnRunner()
    runner._session_mcp_configs["session"] = [MCPServerConfig(
        type="stdio", command=sys.executable, cwd=str(tmp_path),
        args=["-c", (
            "from mcp.server.fastmcp import FastMCP\n"
            "app = FastMCP('fixture')\n"
            "@app.tool()\n"
            "def lookup() -> str: return 'fixture-ok'\n"
            "app.run()\n"
        )],
    )]
    connected = []

    async def stream(_sid, _prompt, _usage, servers, _attachments):
        connected.extend(servers)
        result = await servers[0].call_tool("lookup", {})
        yield result.content[0].text
        if cancel:
            raise asyncio.CancelledError

    monkeypatch.setattr(runner, "_stream_agent_turn", stream)
    turn = runner._stream_turn("session", "fixture", ThroughputTurn())
    assert await anext(turn) == "fixture-ok"
    with pytest.raises(asyncio.CancelledError if cancel else StopAsyncIteration):
        await anext(turn)
    with pytest.raises(Exception, match="not initialized"):
        await connected[0].call_tool("lookup", {})


def test_load_retained_session_uses_new_configured_model(tmp_path, isolated_conf):
    from siada.acp_server.acp_agent import SiadaAcpAgent

    runner = SiadaTurnRunner()
    agent = SiadaAcpAgent(
        runner,
        runner.create_session,
        session_restorer=runner.restore_session,
        model_lister=runner.list_available_models,
        model_getter=runner.get_model,
    )

    async def reopen():
        reply = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        session_id = reply.session_id
        original_model = reply.config_options[0].current_value
        new_model = next(model for model in runner.list_available_models() if model != original_model)
        original_session = runner._sessions[session_id].session
        isolated_conf.write_text(f"llm_config:\n  model: {new_model}\n  provider: anthropic\n")
        loaded = await agent.load_session(cwd=str(tmp_path), session_id=session_id)
        assert loaded.config_options[0].current_value == new_model
        assert runner.get_model(session_id) == new_model
        assert runner._sessions[session_id].session is original_session
        assert f"model: {new_model}" in isolated_conf.read_text()

    asyncio.run(reopen())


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


def test_build_running_config_disables_stdin_on_session_io(tmp_path, monkeypatch):
    runner = SiadaTurnRunner()
    config = runner._build_running_config(str(tmp_path))
    session_io = config.io

    assert session_io.allow_stdin is False
    assert session_io.prompt_session is None

    def _fail_input(*_args, **_kwargs):
        raise AssertionError("ACP headless InputOutput must never read stdin")

    monkeypatch.setattr("builtins.input", _fail_input)
    assert session_io.confirm_ask("Proceed?", default="y") is False
    assert session_io.prompt_ask("Value:", default="fallback") == "fallback"
    with pytest.raises(EOFError):
        session_io.get_input()


def test_default_input_output_preserves_console_output_and_stdin(monkeypatch):
    import io as stdlib_io
    from siada.io.io import InputOutput

    out_buf = stdlib_io.StringIO()
    default_io = InputOutput(fancy_input=False, output=out_buf)

    assert default_io.allow_stdin is True
    default_io.print_info("baseline_info")
    default_io.print_error("baseline_error")
    assert "baseline_info" in out_buf.getvalue()
    assert "baseline_error" in out_buf.getvalue()

    monkeypatch.setattr("builtins.input", lambda *_a, **_kw: "y")
    assert default_io.confirm_ask("Continue?") is True

    monkeypatch.setattr("builtins.input", lambda *_a, **_kw: "typed_answer")
    assert default_io.prompt_ask("Input:") == "typed_answer"


def test_ast_tool_and_config_loader_do_not_leak_to_stdout(tmp_path, capsys, monkeypatch):
    from siada.config.config_loader import save_conf_field
    from siada.tools.ast.ast_tool import get_tags_raw

    missing_file = tmp_path / "missing_example.py"
    list(get_tags_raw(str(missing_file), "missing_example.py"))

    monkeypatch.setattr("siada.config.conf_store.save_conf_fields", lambda *_a, **_kw: False)
    assert save_conf_field("llm_config.model", "synthetic-model") is False

    captured = capsys.readouterr()
    assert captured.out == ""
