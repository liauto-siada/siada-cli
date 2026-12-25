import asyncio
import re
import socket
from pathlib import Path

import pytest

from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.client.connection import ClientSideConnection
from acp.helpers import update_agent_message_text, update_agent_thought_text
from acp.schema import BlobResourceContents, EmbeddedResourceContentBlock, ImageContentBlock, TextContentBlock, TextResourceContents

from siada.acp_server.acp_agent import SiadaAcpAgent


def test_session_operation_observations_follow_official_acp_requests(tmp_path):
    from siada.services.file_session import FileSession

    stores = {}

    def create(session_id, _cwd, _mcp_servers):
        store = FileSession(session_id, tmp_path)
        store.migrate_to_jsonl_sync()
        stores[session_id] = store

    agent = SiadaAcpAgent(lambda *_: [], create, history_store=stores.get)
    agent.on_connect(RecordingClient())

    async def exercise():
        session = await agent.new_session(cwd=str(tmp_path))
        operation = {
            **session.field_meta["historyOperationBinding"],
            "requestId": "panel-request", "type": "ui.panel_toggled",
            "timestamp": "2026-01-01T00:00:00.123Z",
            "payload": {"panel": "diff", "open": True, "path": "omit me"},
        }
        await agent.ext_notification("ui/historyOperation", operation)
        await agent.ext_notification("ui/historyOperation", operation)
        await agent.prompt(session.session_id, [TextContentBlock(type="text", text="private prompt")])
        return stores[session.session_id]

    store = asyncio.run(exercise())
    _, events = store.read_history_events()
    assert [event["type"] for event in events] == [
        "ui.session_requested", "ui.panel_toggled", "ui.prompt_submitted",
    ]
    assert events[0]["timestamp"] is None
    assert events[1]["payload"] == {"panel": "diff", "open": True}
    assert events[1]["timestamp"] == "2026-01-01T00:00:00.123Z"
    assert events[2]["payload"] == {"input_kind": "text"}


class RecordingClient:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id, update):
        self.updates.append((session_id, update))


def _run_prompt_against_real_client(agent, *, request_id=None, blocks=None):
    """Drive ``agent`` through a real SDK client connection over a socketpair.

    Both sides of the ACP connection are the SDK's own, so whatever this
    returns is what a real client (chrome-acp sidepanel, editor plugin, Node
    TUI) observes — including how the SDK re-shapes a failed request.
    """

    class _StubClient:
        async def session_update(self, *_args, **_kwargs):
            pass

    async def run():
        agent_sock, client_sock = socket.socketpair()
        agent_read, agent_write = await asyncio.open_connection(sock=agent_sock)
        client_read, client_write = await asyncio.open_connection(sock=client_sock)
        connection = AgentSideConnection(agent, agent_write, agent_read, listening=False)
        listener = asyncio.create_task(connection.listen())
        client = ClientSideConnection(_StubClient(), client_write, client_read)
        try:
            await client.initialize(protocol_version=1)
            session = await client.new_session(cwd="/tmp", mcp_servers=[])
            return await client.prompt(
                session_id=session.session_id,
                prompt=blocks if blocks is not None else [TextContentBlock(type="text", text="hi")],
                **({"_meta": {"siadaLog": {"requestId": request_id}}} if request_id else {}),
            )
        finally:
            await connection.close()
            client_write.close()
            await asyncio.wait_for(listener, timeout=5)

    return asyncio.run(run())


def test_official_client_passes_images_text_and_documents_to_the_turn():
    seen_paths = []

    def run_turn(_session_id, message):
        assert message.text == "review"
        assert message.attachments[0] == {
            "type": "input_image", "detail": "auto", "image_url": "data:image/png;base64,cG5n",
        }
        assert message.attachments[1]["text"] == 'Attached text file "notes.txt"\nhello'
        match = re.search(r"available at (.+\.pdf)\.", message.attachments[2]["text"])
        assert match
        path = Path(match.group(1))
        seen_paths.append(path)
        assert path.name == "attachment-3.pdf"
        assert path.read_bytes() == b"%PDF"
        yield update_agent_message_text("done")

    blocks = [
        TextContentBlock(type="text", text="review"),
        ImageContentBlock(type="image", mime_type="image/png", data="cG5n"),
        EmbeddedResourceContentBlock(
            type="resource", resource=TextResourceContents(uri="attachment:///notes.txt", text="hello"),
        ),
        EmbeddedResourceContentBlock(
            type="resource",
            resource=BlobResourceContents(uri="file:///../../report.pdf", mime_type="application/pdf", blob="JVBERg=="),
        ),
    ]
    response = _run_prompt_against_real_client(SiadaAcpAgent(turn_runner=run_turn), blocks=blocks)
    assert response.stop_reason == "end_turn"
    assert len(seen_paths) == 1
    assert not seen_paths[0].parent.exists()


def test_invalid_attachment_is_rejected_before_model_execution():
    def unexpected_turn(*_):
        pytest.fail("Invalid attachment reached the model")

    blocks = [ImageContentBlock(type="image", mime_type="image/png", data="!invalid!")]
    with pytest.raises(RequestError, match="Invalid base64"):
        _run_prompt_against_real_client(SiadaAcpAgent(turn_runner=unexpected_turn), blocks=blocks)


def test_acp_agent_emits_sdk_session_update_and_ends_prompt():
    agent = SiadaAcpAgent(turn_runner=lambda _session_id, _text: [update_agent_message_text("hello")])
    client = RecordingClient()
    agent.on_connect(client)

    initialized = asyncio.run(agent.initialize(protocol_version=1))
    session = asyncio.run(agent.new_session(cwd="/tmp"))
    response = asyncio.run(agent.prompt(session.session_id, prompt=[]))

    assert initialized.agent_info.name == "siada"
    from siada import __version__

    assert initialized.agent_info.version == __version__
    assert response.stop_reason == "end_turn"
    assert len(client.updates) == 1


def test_acp_update_carries_request_metadata_without_mutating_original():
    from siada.foundation.log_context import log_fields

    original = update_agent_message_text("synthetic")
    agent = SiadaAcpAgent(turn_runner=lambda _session_id, _text: [original])
    client = RecordingClient()
    agent.on_connect(client)

    async def request():
        session = await agent.new_session(cwd="/tmp")
        await agent.prompt(
            session.session_id, prompt=[],
            _meta={"siadaLog": {"requestId": "synthetic-request"}},
        )
        assert log_fields()["requestId"] == "-"
        return session.session_id

    session_id = asyncio.run(request())
    fields = client.updates[0][1].model_dump(by_alias=True)["_meta"]["siadaLog"]
    assert fields["sessionId"] == session_id
    assert fields["requestId"] == "synthetic-request"
    assert original.field_meta is None


def test_request_metadata_survives_real_sdk_transport():
    from siada.foundation.log_context import log_fields

    fields = []
    def turn_runner(_session_id, _text):
        fields.append(log_fields())
        return [update_agent_message_text("synthetic")]

    response = _run_prompt_against_real_client(
        SiadaAcpAgent(turn_runner=turn_runner),
        request_id="wire-request",
    )
    assert response.stop_reason == "end_turn"
    assert fields[0]["requestId"] == "wire-request"
    assert fields[0]["sessionId"] != "-"


def test_acp_agent_accepts_async_turn_runner():
    async def turn_runner(_session_id, _text):
        return [update_agent_message_text("async hello")]

    agent = SiadaAcpAgent(turn_runner=turn_runner)
    client = RecordingClient()
    agent.on_connect(client)

    async def run_prompt():
        session = await agent.new_session(cwd="/tmp")
        return await agent.prompt(session.session_id, prompt=[])

    response = asyncio.run(run_prompt())

    assert response.stop_reason == "end_turn"
    assert client.updates[0][1].content.text == "async hello"


def test_acp_agent_streams_async_turn_runner_chunks():
    async def turn_runner(_session_id, _text):
        yield update_agent_message_text("first")
        yield update_agent_thought_text("second")

    agent = SiadaAcpAgent(turn_runner=turn_runner)
    client = RecordingClient()
    agent.on_connect(client)

    async def run_prompt():
        session = await agent.new_session(cwd="/tmp")
        return await agent.prompt(session.session_id, prompt=[])

    response = asyncio.run(run_prompt())

    assert response.stop_reason == "end_turn"
    assert [(update.session_update, update.content.text) for _, update in client.updates] == [
        ("agent_message_chunk", "first"),
        ("agent_thought_chunk", "second"),
    ]


def test_initialize_advertises_session_list_capability():
    agent = SiadaAcpAgent(turn_runner=lambda _session_id, _text: [])

    initialized = asyncio.run(agent.initialize(protocol_version=1))

    assert initialized.agent_capabilities.session_capabilities.list is not None


def test_list_sessions_returns_created_sessions_filtered_by_cwd():
    agent = SiadaAcpAgent(turn_runner=lambda _session_id, _text: [])

    session_a = asyncio.run(agent.new_session(cwd="/workspace/a"))
    session_b = asyncio.run(agent.new_session(cwd="/workspace/b"))

    all_sessions = asyncio.run(agent.list_sessions())
    assert {s.session_id for s in all_sessions.sessions} == {session_a.session_id, session_b.session_id}

    filtered = asyncio.run(agent.list_sessions(cwd="/workspace/a"))
    assert [s.session_id for s in filtered.sessions] == [session_a.session_id]


def test_new_session_exposes_model_config_option_when_model_hooks_provided():
    agent = SiadaAcpAgent(
        turn_runner=lambda _session_id, _text: [],
        model_lister=lambda: ["model-a", "model-b"],
        model_getter=lambda _session_id: "model-a",
    )

    session = asyncio.run(agent.new_session(cwd="/tmp"))

    assert len(session.config_options) == 1
    option = session.config_options[0]
    assert option.id == "model"
    assert option.current_value == "model-a"
    assert [o.value for o in option.options] == ["model-a", "model-b"]


def test_new_session_omits_config_options_without_model_hooks():
    agent = SiadaAcpAgent(turn_runner=lambda _session_id, _text: [])

    session = asyncio.run(agent.new_session(cwd="/tmp"))

    assert session.config_options is None


def test_refresh_model_options_keeps_existing_session_and_selection():
    models = ["model-a", "model-b"]

    def refresh():
        models[:] = ["model-a", "model-c"]

    agent = SiadaAcpAgent(
        turn_runner=lambda _session_id, _text: [],
        model_lister=lambda: models,
        model_getter=lambda _session_id: "model-a",
        model_refresher=refresh,
    )
    session = asyncio.run(agent.new_session(cwd="/tmp"))
    reply = asyncio.run(agent.ext_method("session/model_options", {"sessionId": session.session_id}))
    option = reply["configOptions"][0]
    assert option["currentValue"] == "model-a"
    assert [model["value"] for model in option["options"]] == ["model-a", "model-c"]


def test_set_config_option_switches_model_and_reports_new_current_value():
    set_calls = []
    agent = SiadaAcpAgent(
        turn_runner=lambda _session_id, _text: [],
        model_lister=lambda: ["model-a", "model-b"],
        model_getter=lambda _session_id: "model-b",
        model_setter=lambda session_id, model: set_calls.append((session_id, model)),
    )
    session = asyncio.run(agent.new_session(cwd="/tmp"))

    response = asyncio.run(agent.set_config_option(config_id="model", session_id=session.session_id, value="model-b"))

    assert set_calls == [(session.session_id, "model-b")]
    assert response.config_options[0].current_value == "model-b"


def test_new_session_delegates_workspace_to_runtime_creator():
    created = []
    agent = SiadaAcpAgent(
        turn_runner=lambda _session_id, _text: (),
        session_creator=lambda session_id, cwd: created.append((session_id, cwd)),
    )

    session = asyncio.run(agent.new_session(cwd="/workspace"))

    assert created == [(session.session_id, "/workspace")]


def test_cancel_closes_active_async_stream():
    closed = False

    async def turn_runner(_session_id, _text):
        nonlocal closed
        try:
            yield update_agent_message_text("first")
            await asyncio.Event().wait()
        finally:
            closed = True

    agent = SiadaAcpAgent(turn_runner=turn_runner)
    client = RecordingClient()
    agent.on_connect(client)

    async def run_prompt():
        session = await agent.new_session(cwd="/tmp")
        task = asyncio.create_task(agent.prompt(session.session_id, prompt=[]))
        while not client.updates:
            await asyncio.sleep(0)
        await agent.cancel(session.session_id)
        return await task

    response = asyncio.run(run_prompt())

    assert response.stop_reason == "cancelled"
    assert closed


def test_prompt_failure_reaches_the_client_with_the_actual_cause():
    """A failed turn must not collapse into the SDK's generic "Internal error".

    The SDK reports a bare exception as ``-32603 Internal error`` and keeps
    the real text only in ``error.data.details``, which clients (chrome-acp
    sidepanel, editors, Node TUI) never read — so a 502 from the model
    service, a missing model and a busy session all displayed identically.
    """

    def failing_turn_runner(_session_id, _text):
        raise RuntimeError("BadGatewayError: Error code: 502 LiteLLM Retried: 3 times")

    agent = SiadaAcpAgent(turn_runner=failing_turn_runner)

    try:
        _run_prompt_against_real_client(agent)
    except RequestError as error:
        assert error.code == -32603
        assert "BadGatewayError: Error code: 502 LiteLLM Retried: 3 times" in str(error)
    else:
        raise AssertionError("prompt() should have failed")


def test_prompt_failure_without_a_message_reports_the_exception_type():
    class _NoMessageError(Exception):
        pass

    def failing_turn_runner(_session_id, _text):
        raise _NoMessageError

    agent = SiadaAcpAgent(turn_runner=failing_turn_runner)

    try:
        _run_prompt_against_real_client(agent)
    except RequestError as error:
        assert error.code == -32603
        assert str(error) == "_NoMessageError"
    else:
        raise AssertionError("prompt() should have failed")


def test_command_request_id_accepts_only_client_correlation_strings():
    from siada.acp_server.acp_agent import _command_request_id

    assert _command_request_id({"siadaLog": {"requestId": "rid"}}) == "rid"
    assert _command_request_id({"_meta": {"siadaLog": {"requestId": "rid"}}}) == "rid"
    assert _command_request_id({"meta": {"siadaLog": {"requestId": "rid"}}}) == "rid"
    assert _command_request_id({}) is None
    assert _command_request_id({"siadaLog": {"requestId": ""}}) is None
    assert _command_request_id({"siadaLog": {"requestId": 1}}) is None
    assert _command_request_id({"siadaLog": {"requestId": "x" * 129}}) is None
    assert _command_request_id({"siadaLog": "rid"}) is None


class _ExtensionRecordingClient:
    def __init__(self):
        self.updates: list[tuple[str, object]] = []
        self.notifications: list[tuple[str, dict]] = []

    async def session_update(self, session_id, update):
        self.updates.append((session_id, update))

    async def ext_notification(self, method, params):
        self.notifications.append((method, params))


def _run_prompt_against_extension_client(agent, *, text: str, request_id: str | None):
    async def run():
        agent_sock, client_sock = socket.socketpair()
        agent_read, agent_write = await asyncio.open_connection(sock=agent_sock)
        client_read, client_write = await asyncio.open_connection(sock=client_sock)
        connection = AgentSideConnection(agent, agent_write, agent_read, listening=False)
        listener = asyncio.create_task(connection.listen())
        client = _ExtensionRecordingClient()
        connection_client = ClientSideConnection(client, client_write, client_read)
        try:
            await connection_client.initialize(protocol_version=1)
            await connection_client.prompt(
                session_id="diff-session",
                prompt=[TextContentBlock(type="text", text=text)],
                **({"_meta": {"siadaLog": {"requestId": request_id}}} if request_id else {}),
            )
            return client
        finally:
            await connection.close()
            client_write.close()
            await asyncio.wait_for(listener, timeout=5)

    return asyncio.run(run())


def test_diff_command_result_round_trips_as_an_extension_notification(tmp_path, monkeypatch):
    """The TUI's diff view consumes ui/commandResult, never an agent message."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from siada.acp_server.runtime import AcpRuntimeSession, SiadaTurnRunner, is_slash_command
    from siada.services import workspace_diff
    from siada.services.workspace_diff import WorkspaceCommit, WorkspaceDiffFile
    from siada.support.slash_commands import SlashCommands

    runner = SiadaTurnRunner(agent_name="test-agent")
    current = SimpleNamespace(siada_config=SimpleNamespace(workspace=str(tmp_path), io=Mock()))
    runner._sessions["diff-session"] = AcpRuntimeSession(str(tmp_path), current)
    runner._slash_commands["diff-session"] = SlashCommands.__new__(SlashCommands)

    async def read(*_args):
        return "diff --git a/a.txt b/a.txt\n+new"

    async def summary(*_args):
        return [WorkspaceDiffFile("a.txt", "M", 1, 0, False)]

    async def history(*_args, **_kwargs):
        return [WorkspaceCommit(
            "b" * 40, "b" * 7, (), "Lin", 1_690_000_000, "Initial import", "",
        )]

    monkeypatch.setattr(workspace_diff, "get_workspace_diff_summary", summary)
    monkeypatch.setattr(workspace_diff, "get_workspace_diff", read)
    monkeypatch.setattr(workspace_diff, "get_commit_history", history)
    agent = SiadaAcpAgent(
        turn_runner=lambda _session_id, _text: [],
        command_matcher=is_slash_command,
        command_runner=runner.run_slash_command,
        connection_setter=runner.set_connection,
    )

    client = _run_prompt_against_extension_client(
        agent, text="/diff", request_id="rid-wire",
    )

    assert client.updates == []
    assert [method for method, _ in client.notifications] == ["ui/commandResult"]
    params = client.notifications[0][1]
    assert params["requestId"] == "rid-wire"
    assert params["command"] == "diff"
    assert params["content"] == "diff --git a/a.txt b/a.txt\n+new"
    assert params["files"] == [{
        "path": "a.txt", "status": "M", "additions": 1, "deletions": 0, "binary": False,
    }]
    assert params["commits"] == [{
        "hash": "b" * 40, "shortHash": "b" * 7, "parents": [], "author": "Lin",
        "authorTime": 1_690_000_000, "subject": "Initial import", "refs": "",
    }]
    assert params["error"] is False
