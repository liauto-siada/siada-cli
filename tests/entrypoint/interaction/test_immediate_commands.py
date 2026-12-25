"""Queries stay independent of active model turns and serial command input."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from siada.entrypoint.interaction.command_input import CommandInput
from siada.entrypoint.interaction.turn.command_turn import CommandTurn
from siada.entrypoint.interaction.turn.models import TurnInput
from siada.io import stdin_interrupt_monitor as stdin
from siada.support.slash_commands import SlashCommands
from tests.entrypoint.interaction.test_controller_loop import (
    _make_config, _make_controller, _run_loop_patches,
)


def commands():
    slash = SlashCommands.__new__(SlashCommands)
    slash.io = Mock()
    return slash


def session(config):
    return SimpleNamespace(session_id="synthetic-session", siada_config=config)


def frame(prompt, *, structured=False):
    body = prompt
    if structured:
        envelope = {
            "params": {"prompt": prompt, "queue_id": "synthetic-queue"},
            "_meta": {"siadaLog": {"requestId": "synthetic-request"}},
        }
        if structured == "flat":
            envelope.update(envelope.pop("params"))
        body = json.dumps(envelope)
    return ["<<<SIADA_MSG_START>>>\n", body + "\n", "<<<SIADA_MSG_END>>>\n"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["status", "help"])
async def test_query_formats_output_without_shared_io_or_input_ready(name):
    config, _ = _make_config()
    slash = commands()
    turn = CommandTurn(config, session(config), slash)
    result = await turn.execute_immediate(TurnInput(use_input=f"/{name}"))
    assert result.output and result.metadata["command"] == name
    slash.io.print_info.assert_not_called()
    assert config.io.info_lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["/clear", "/model synthetic", "/statusbar", "!status"])
async def test_mutations_and_shell_commands_cannot_use_immediate_execution(prompt):
    config, _ = _make_config()
    with pytest.raises(ValueError):
        await CommandTurn(config, session(config), commands()).execute_immediate(
            TurnInput(use_input=prompt),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True, "flat"])
@pytest.mark.parametrize("name", ["status", "help", "diff"])
async def test_reader_dispatches_queries_while_model_turn_remains_active(monkeypatch, structured, name):
    from siada.support.slash_commands import DiffResult

    config, io = _make_config()
    slash = commands()
    diff_files = [{
        "path": "a.txt", "status": "M", "additions": 1, "deletions": 0, "binary": False,
    }]
    if name == "diff":
        slash.get_diff_result = AsyncMock(return_value=DiffResult(
            content="synthetic Git diff", files=diff_files,
        ))
    ctrl, ui, policy, _ = _make_controller(config, slash, session=session(config))
    monitor = stdin.StdinInterruptMonitor()
    monkeypatch.setattr(stdin, "is_monitor_active", lambda: True)
    monkeypatch.setattr(stdin, "get_stdin_monitor", lambda: monitor)
    inputs = asyncio.Queue()
    inputs.put_nowait("long model turn")

    async def read():
        value = await inputs.get()
        if value is None:
            raise EOFError
        return value

    io.get_input_async = read
    entered, release, result_ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = []

    async def execute(turn, text, running_session, **kwargs):
        observed.append(text)
        entered.set()
        await release.wait()
        return SimpleNamespace(output="model finished")

    policy.execute = execute
    notifications = []

    def notify(method, payload):
        notifications.append((method, payload))
        if method == "ui/commandResult":
            result_ready.set()

    ui.send_notification.side_effect = notify
    stdin.drain_pending_injections()
    stdin.set_agent_running(True)
    with _run_loop_patches():
        runtime = asyncio.create_task(ctrl.run_async())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            active = ctrl._active_task
            await asyncio.to_thread(monitor._dispatch_or_enqueue, frame(f"/{name}", structured=structured))
            await asyncio.wait_for(result_ready.wait(), 2)
            result = next(payload for method, payload in notifications if method == "ui/commandResult")
            assert result["content"]
            if name == "status":
                assert "Model: initial-model" in result["content"]
            elif name == "diff":
                assert result["content"] == "synthetic Git diff"
                assert result["files"] == diff_files
                assert result["commits"] == []
                slash.get_diff_result.assert_awaited_once_with(ctrl.session, "")
            assert result["commandId"] and result["command"] == name
            if structured:
                assert result["queueId"] == "synthetic-queue"
                assert result["requestId"] == "synthetic-request"
            assert ctrl._active_task is active and not active.done()
            assert stdin.drain_pending_injections() == []
            assert monitor._queue.empty()
            assert observed == ["long model turn"]
            assert ui.set_processing.call_args_list == [((True,),)]
            release.set()
            inputs.put_nowait(None)
            assert await asyncio.wait_for(runtime, 2) == 0
            assert monitor._command_handler is None and not ctrl._command_tasks
        finally:
            release.set()
            if not runtime.done():
                runtime.cancel()
                await asyncio.gather(runtime, return_exceptions=True)
            stdin.drain_pending_injections()
            stdin.set_agent_running(False)


@pytest.mark.asyncio
async def test_serial_commands_are_fifo_and_not_tool_input_or_model_injections(monkeypatch):
    config, io = _make_config()
    ctrl, _, _, _ = _make_controller(config, commands(), session=session(config))
    monitor = stdin.StdinInterruptMonitor()
    monitor.set_command_handler(ctrl._route_command, ctrl._request_command_cancel)
    ctrl._loop = asyncio.get_running_loop()
    ctrl._accepting_commands = True
    monkeypatch.setattr(stdin, "get_stdin_monitor", lambda: monitor)
    stdin.drain_pending_injections()
    stdin.set_agent_running(True)
    try:
        for prompt in ["/clear", "/model next", "!status"]:
            monitor._dispatch_or_enqueue(frame(prompt))
        await asyncio.sleep(0)
        assert [item.prompt for item in ctrl._pending_commands] == ["/clear", "/model next", "!status"]
        assert monitor._queue.empty() and stdin.drain_pending_injections() == []

        async def wait_input():
            await asyncio.Event().wait()

        io.get_input_async = wait_input
        item = await ctrl._read_input()
        assert isinstance(item, CommandInput) and item.prompt == "/clear"
        monitor._handle_cancel_pending()
        await asyncio.sleep(0)
        assert not ctrl._pending_commands and not ctrl._commands_available.is_set()
    finally:
        stdin.drain_pending_injections()
        stdin.set_agent_running(False)


@pytest.mark.asyncio
async def test_query_waits_while_serial_command_mutates_session():
    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    ctrl._accepting_commands = True
    ctrl._executing_serial_command = True
    request = CommandInput("/status", "c", "r")
    ctrl._accept_command(request)
    await asyncio.sleep(0)
    assert list(ctrl._pending_commands) == [request] and not ctrl._command_tasks
    ui.send_notification.assert_not_called()
    ctrl._executing_serial_command = False
    ctrl._accept_command(ctrl._pending_commands.popleft())
    await asyncio.gather(*tuple(ctrl._command_tasks))
    assert ui.send_notification.call_args.args[0] == "ui/commandResult"


@pytest.mark.asyncio
async def test_query_failure_has_own_error_result_without_cancelling_active_task():
    config, _ = _make_config()
    slash = commands()
    slash.get_status_text = Mock(side_effect=RuntimeError("synthetic query failure"))
    ctrl, ui, _, _ = _make_controller(config, slash, session=session(config))
    ctrl._active_task = asyncio.create_task(asyncio.Event().wait())
    try:
        await ctrl._execute_immediate_command(CommandInput("/status", "c", "r"))
        method, result = ui.send_notification.call_args.args
        assert method == "ui/commandResult" and result["error"]
        assert not ctrl._active_task.done()
        ui.set_processing.assert_not_called()
    finally:
        ctrl._active_task.cancel()
        await asyncio.gather(ctrl._active_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_session_exit_cancels_and_drains_unfinished_command_tasks(monkeypatch):
    config, io = _make_config()
    ctrl, ui, policy, _ = _make_controller(config, commands(), session=session(config))
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def query(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def start(_):
        ctrl._accept_command(CommandInput("/status", "shutdown", "r"))

    async def read():
        await entered.wait()
        raise EOFError

    monkeypatch.setattr(CommandTurn, "execute_immediate", query)
    policy.start_session = start
    io.get_input_async = read
    with _run_loop_patches():
        assert await asyncio.wait_for(ctrl.run_async(), 2) == 0
    assert cleaned.is_set() and not ctrl._command_tasks
    ui.close.assert_called_once()


@pytest.mark.asyncio
async def test_queued_model_change_precedes_next_ordinary_prompt():
    config, io = _make_config()
    ctrl, _, _, _ = _make_controller(config, commands(), session=session(config))
    request = CommandInput("/model next", "c", "r")
    ctrl._pending_commands.append(request)
    ctrl._commands_available.set()
    io.get_input_async = AsyncMock(return_value="next user prompt")
    assert await ctrl._read_input() is request
    io.get_input_async.assert_not_awaited()
    assert not ctrl._commands_available.is_set()


@pytest.mark.asyncio
async def test_diff_needs_no_checkpoint_state_or_shared_io(monkeypatch):
    from siada.services import workspace_diff
    from siada.services.workspace_diff import WorkspaceCommit, WorkspaceDiffFile

    class WorkspaceSession:
        siada_config = SimpleNamespace(workspace="/synthetic/project", checkpoint_enabled=False)

        @property
        def checkpoint_tracker(self):
            raise AssertionError("Checkpoint tracker must not be accessed")

        @property
        def checkpoint_service(self):
            raise AssertionError("Checkpoint service must not be accessed")

    summary = AsyncMock(return_value=[
        WorkspaceDiffFile("a.txt", "M", 1, 0, False),
    ])
    reader = AsyncMock(return_value="synthetic Git diff")
    history = AsyncMock(return_value=[
        WorkspaceCommit("a" * 40, "a" * 7, (), "Ada", 1_700_000_000, "Add parser", "HEAD -> main"),
    ])
    monkeypatch.setattr(workspace_diff, "get_workspace_diff_summary", summary)
    monkeypatch.setattr(workspace_diff, "get_workspace_diff", reader)
    monkeypatch.setattr(workspace_diff, "get_commit_history", history)
    config, _ = _make_config()
    slash = commands()
    result = await CommandTurn(config, WorkspaceSession(), slash).execute_immediate(
        TurnInput(use_input="/diff"),
    )
    assert result.output == "synthetic Git diff"
    assert result.metadata["command"] == "diff"
    assert result.metadata["diff_files"] == [{
        "path": "a.txt", "status": "M", "additions": 1, "deletions": 0, "binary": False,
    }]
    assert result.metadata["diff_commits"] == [{
        "hash": "a" * 40, "shortHash": "a" * 7, "parents": [], "author": "Ada",
        "authorTime": 1_700_000_000, "subject": "Add parser", "refs": "HEAD -> main",
    }]
    summary.assert_awaited_once_with("/synthetic/project")
    reader.assert_awaited_once_with("/synthetic/project")
    history.assert_awaited_once_with("/synthetic/project")
    slash.io.print_info.assert_not_called()
    slash.io.print_error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["/diff --staged", "/diff src/", "/diff unexpected"])
async def test_diff_rejects_arguments_before_reading_git(monkeypatch, prompt):
    from siada.services import workspace_diff

    reader = AsyncMock()
    monkeypatch.setattr(workspace_diff, "get_workspace_diff", reader)
    config, _ = _make_config()
    with pytest.raises(ValueError, match="Usage: /diff"):
        await CommandTurn(config, session(config), commands()).execute_immediate(
            TurnInput(use_input=prompt),
        )
    reader.assert_not_awaited()


def test_diff_has_a_plain_text_entry_point_without_checkpoint_state(monkeypatch):
    slash = commands()
    slash.get_diff_text = AsyncMock(return_value="synthetic Git diff")
    current = SimpleNamespace(siada_config=SimpleNamespace(workspace="/synthetic/project"))
    slash.cmd_diff(current, "")
    slash.io.print_info.assert_called_once_with("synthetic Git diff")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["session", "workspace"])
@pytest.mark.parametrize("failure", [False, True])
async def test_diff_results_are_dropped_after_session_or_workspace_changes(change, failure):
    from siada.support.slash_commands import DiffResult

    config, _ = _make_config()
    slash = commands()
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(*args):
        entered.set()
        await release.wait()
        if failure:
            raise RuntimeError("synthetic read failure")
        return DiffResult(content="stale Git diff", files=[])

    slash.get_diff_result = read
    ctrl, ui, _, _ = _make_controller(config, slash, session=session(config))
    task = asyncio.create_task(ctrl._execute_immediate_command(CommandInput("/diff", "c", "r")))
    await asyncio.wait_for(entered.wait(), 2)
    if change == "session":
        ctrl.session = session(config)
    else:
        config.workspace = "/different/workspace"
    release.set()
    await asyncio.wait_for(task, 2)
    ui.send_notification.assert_not_called()
    ui.set_processing.assert_not_called()


@pytest.mark.asyncio
async def test_diff_file_request_returns_the_patch_for_the_open_pane(monkeypatch):
    from siada.services import workspace_diff

    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    reader = AsyncMock(return_value="diff --git a/a.txt b/a.txt\n+one")
    monkeypatch.setattr(workspace_diff, "get_workspace_file_diff", reader)

    await ctrl._fetch_diff_file("request-1", "a.txt")

    reader.assert_awaited_once_with(config.workspace, "a.txt")
    ui.send_notification.assert_called_once_with("ui/diffFileResult", {
        "requestId": "request-1",
        "path": "a.txt",
        "content": "diff --git a/a.txt b/a.txt\n+one",
        "error": False,
    })


@pytest.mark.asyncio
async def test_diff_file_read_failure_is_reported_inside_the_pane(monkeypatch):
    from siada.services import workspace_diff
    from siada.services.workspace_diff import WorkspaceDiffError

    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    reader = AsyncMock(side_effect=WorkspaceDiffError("Git diff is too large to display."))
    monkeypatch.setattr(workspace_diff, "get_workspace_file_diff", reader)

    await ctrl._fetch_diff_file("request-1", "big.map")

    payload = ui.send_notification.call_args.args[1]
    assert payload["error"] is True
    assert payload["content"] == "Git diff is too large to display."


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["session", "workspace"])
async def test_diff_file_results_are_dropped_after_session_or_workspace_changes(change, monkeypatch):
    from siada.services import workspace_diff

    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(*args):
        entered.set()
        await release.wait()
        return "stale patch"

    monkeypatch.setattr(workspace_diff, "get_workspace_file_diff", read)
    task = asyncio.create_task(ctrl._fetch_diff_file("request-1", "a.txt"))
    await asyncio.wait_for(entered.wait(), 2)
    if change == "session":
        ctrl.session = session(config)
    else:
        config.workspace = "/different/workspace"
    release.set()
    await asyncio.wait_for(task, 2)
    ui.send_notification.assert_not_called()


def test_diff_file_notification_validates_and_schedules():
    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    scheduled = []

    class FakeLoop:
        def call_soon_threadsafe(self, callback, *args):
            scheduled.append((callback, args))

    ctrl._loop = FakeLoop()
    ctrl._handle_diff_file_notification({"requestId": "request-1", "path": "a.txt"})
    ctrl._handle_diff_file_notification(
        {"requestId": "request-1", "path": "a.txt", "commit": "abc1234"},
    )
    ctrl._handle_diff_file_notification({"requestId": "", "path": "a.txt"})
    ctrl._handle_diff_file_notification({"requestId": "request-1", "path": ""})
    ctrl._handle_diff_file_notification({"requestId": "request-1", "path": "a.txt", "commit": ""})
    ctrl._handle_diff_file_notification({"requestId": "request-1", "path": "x" * 5000})

    assert scheduled == [
        (ctrl._start_diff_file_request, ("request-1", "a.txt", None)),
        (ctrl._start_diff_file_request, ("request-1", "a.txt", "abc1234")),
    ]
    ui.send_notification.assert_not_called()


def test_diff_refresh_notification_validates_and_schedules():
    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    scheduled = []

    class FakeLoop:
        def call_soon_threadsafe(self, callback, *args):
            scheduled.append((callback, args))

    ctrl._loop = FakeLoop()
    ctrl._handle_diff_refresh_notification({
        "requestId": "request-1",
        "paths": ["a.txt", "a.txt", "", "x" * 5000],
    })
    ctrl._handle_diff_refresh_notification({"requestId": "", "paths": []})
    ctrl._handle_diff_refresh_notification({"requestId": "request-1", "paths": "a.txt"})

    assert scheduled == [
        (ctrl._start_diff_refresh_request, ("request-1", ("a.txt",))),
    ]
    ui.send_notification.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_diff_refresh_sends_snapshot_and_open_patches(monkeypatch):
    from siada.services import workspace_diff
    from siada.services.workspace_diff import WorkspaceCommit, WorkspaceDiffFile

    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    summary = AsyncMock(return_value=[WorkspaceDiffFile("a.txt", "M", 2, 1, False)])
    history = AsyncMock(return_value=[WorkspaceCommit(
        "a" * 40, "a" * 7, (), "Ada", 1_700_000_000, "Add parser", "HEAD -> main",
    )])
    patch = AsyncMock(return_value="diff --git a/a.txt b/a.txt\n+new")
    monkeypatch.setattr(workspace_diff, "get_workspace_diff_summary", summary)
    monkeypatch.setattr(workspace_diff, "get_commit_history", history)
    monkeypatch.setattr(workspace_diff, "get_workspace_file_diff", patch)

    await ctrl._fetch_diff_refresh("request-1", ("a.txt",))

    summary.assert_awaited_once_with(config.workspace)
    history.assert_awaited_once_with(config.workspace)
    patch.assert_awaited_once_with(config.workspace, "a.txt")
    method, payload = ui.send_notification.call_args.args
    assert method == "ui/diffRefreshResult"
    assert payload["requestId"] == "request-1"
    assert payload["files"] == [{
        "path": "a.txt", "status": "M", "additions": 2, "deletions": 1, "binary": False,
    }]
    assert payload["commits"][0]["subject"] == "Add parser"
    assert payload["patches"] == [{
        "path": "a.txt", "content": "diff --git a/a.txt b/a.txt\n+new", "error": False,
    }]
    assert payload["error"] is False
    assert ctrl._diff_refresh_inflight == set()
    assert ctrl._diff_refresh_paths == {}


@pytest.mark.asyncio
async def test_fetch_diff_refresh_reports_a_readable_failure(monkeypatch):
    from siada.services import workspace_diff
    from siada.services.workspace_diff import WorkspaceDiffError

    config, _ = _make_config()
    ctrl, ui, _, _ = _make_controller(config, commands(), session=session(config))
    summary = AsyncMock(side_effect=WorkspaceDiffError("synthetic refresh failure"))
    monkeypatch.setattr(workspace_diff, "get_workspace_diff_summary", summary)

    await ctrl._fetch_diff_refresh("request-1", ("a.txt",))

    method, payload = ui.send_notification.call_args.args
    assert method == "ui/diffRefreshResult"
    assert payload["error"] is True
    assert payload["message"] == "synthetic refresh failure"
    assert payload["files"] == []
    assert payload["patches"] == []


def test_controller_ui_routes_diff_file_notifications_to_the_registered_handler():
    from siada.entrypoint.interaction.controller_ui import ControllerUI

    config, io = _make_config()
    ui = ControllerUI(config, commands(), lambda: session(config))
    received = []
    ui.register_notification_handler(lambda method, params: received.append((method, params)))
    handler = io._notification_handler
    assert handler is not None

    handler("ui/requestDiffFile", {"requestId": "r1", "path": "a.txt"})
    handler("_ui/requestDiffFile", {"requestId": "r2", "path": "b.txt"})
    handler("ui/requestCommitFiles", {"requestId": "r3", "commit": "abc1234"})
    handler("_ui/requestCommitFiles", {"requestId": "r4", "commit": "def5678"})
    handler("ui/requestDiffRefresh", {"requestId": "r5", "paths": ["a.txt"]})
    handler("_ui/requestDiffRefresh", {"requestId": "r6", "paths": ["b.txt"]})
    handler("ui/requestMentions", {"requestId": "r7", "query": "计划"})
    handler("ui/unknownNotification", {})

    assert received == [
        ("ui/requestDiffFile", {"requestId": "r1", "path": "a.txt"}),
        ("_ui/requestDiffFile", {"requestId": "r2", "path": "b.txt"}),
        ("ui/requestCommitFiles", {"requestId": "r3", "commit": "abc1234"}),
        ("_ui/requestCommitFiles", {"requestId": "r4", "commit": "def5678"}),
        ("ui/requestDiffRefresh", {"requestId": "r5", "paths": ["a.txt"]}),
        ("_ui/requestDiffRefresh", {"requestId": "r6", "paths": ["b.txt"]}),
        ("ui/requestMentions", {"requestId": "r7", "query": "计划"}),
    ]
