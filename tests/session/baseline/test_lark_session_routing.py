"""Exercise Lark notifications, persisted routing, and resumed model input offline."""

import asyncio
import json
from dataclasses import replace
from itertools import count
from multiprocessing import Pipe
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from agents import RunConfig
from agents.tool_context import ToolContext

from siada.acp_server.runtime import SiadaTurnRunner
from siada.agent_hub.proactive import ipc_server
from siada.entrypoint.interaction.controller_ui import ControllerUI
from siada.entrypoint.interaction.lark_controller import LarkController
from siada.foundation import global_cache
from siada.foundation.ipc_client import DaemonIPCClient
from siada.im.adapter.feishu import LarkDirectAdapter
from siada.im.transport.direct import DirectTransportConfig
from siada.io.io import InputOutput
from siada.services.siada_runner import SiadaRunner
from siada.session.session_manager import RunningSessionManager
from siada.tools.lark.lark_tools import send_lark_notification
from siada.utils import DirectoryUtils
from tests.session.baseline.terminal_ui import terminal_runtime, terminal_ui
from tests.session.baseline.test_default_context_cutover import run_default


CHAT = "oc_synthetic_dm"
GROUP = "oc_synthetic_group"
CARD_ID = "om_synthetic_ipc_card"
NOTICE = "Synthetic release finished in the terminal workspace"


@pytest.fixture
def lark_harness(baseline, monkeypatch, tmp_path):
    workspace = baseline.workspace("lark-workspace")
    current = baseline.session("session-lark", workspace)
    source = baseline.session("session-terminal", baseline.workspace("terminal-workspace"))
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(LarkController, "_get_im_state_dir", lambda self: tmp_path / "im")
    monkeypatch.setattr("siada.entrypoint.interaction.lark_controller.setup_im_logger", lambda: None)
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda *args: {})
    monkeypatch.setattr(LarkController, "_resolve_preferred_language", lambda self: "en")
    monkeypatch.setattr(LarkController, "_register_mcp_config", lambda self: None)
    monkeypatch.setattr("siada.provider.provider_factory.stop_provider_admission", lambda: None)
    monkeypatch.setattr(RunningSessionManager, "_create_telemetry_hook", lambda *args: None)
    monkeypatch.setattr(
        "siada.agent_hub.context_filter.request_token_estimator.calculate_tokens",
        lambda model_name, items, **kwargs: len(items) * 10,
    )

    transport = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), send=AsyncMock(), send_ack=AsyncMock(),
    )

    async def receive():
        queue = asyncio.Queue()
        while True:
            yield await queue.get()

    transport.receive = receive
    monkeypatch.setattr(LarkController, "_create_transport", lambda self: transport)
    monkeypatch.setattr(
        LarkController, "_build_running_config",
        lambda self: replace(current.siada_config, io=self._lark_io),
    )
    config = {"lark": {"workspace": str(workspace), "access": {
        "dm_policy": "open", "group_policy": "open", "idle_session_timeout": 0,
    }}}
    sdk_create = Mock(return_value=SimpleNamespace(
        success=lambda: True, data=SimpleNamespace(message_id=CARD_ID),
    ))
    sdk_get = Mock(return_value=SimpleNamespace(
        success=lambda: True, data=SimpleNamespace(items=[]),
    ))
    sdk = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(create=sdk_create, get=sdk_get),
    )))
    adapter = LarkDirectAdapter(DirectTransportConfig("", "", resolve_sender_names=False))
    adapter.set_bot_info("ou_synthetic_bot", "Test Bot")

    model_requests = []

    async def get_agent(agent_name):
        async def run_streamed(user_input, context, run_config, openai_session):
            session = context.session
            assert openai_session is session.openai_session
            model = baseline.model(session, [[baseline.text("offline answer")]])
            result = await run_default(
                baseline, session, model, stream=True, input=user_input,
                context=context, config=run_config,
            )
            model_requests.extend((session, request) for request in model.requests)
            return result

        return SimpleNamespace(name=agent_name, run_streamed=run_streamed)

    monkeypatch.setattr(SiadaRunner, "get_agent", get_agent)
    monkeypatch.setattr(
        SiadaRunner, "_build_agent_context",
        AsyncMock(side_effect=lambda agent, workspace, session: baseline.context(session)),
    )
    monkeypatch.setattr(SiadaRunner, "_build_run_config", lambda *args: RunConfig(tracing_disabled=True))
    monkeypatch.setattr("siada.agent_hub.coder.tracing.processor_dispatcher.set_trace_processors", lambda *args: None)
    monkeypatch.setattr("siada.services.siada_runner.create_detailed_logger", lambda **kwargs: None)

    async def start():
        controller = LarkController(config)
        await controller.start()
        monkeypatch.setattr(controller._card_sender, "_get_lark_client", lambda: sdk)
        monkeypatch.setattr(controller._stream_consumer, "consume_stream", AsyncMock())
        return controller

    async def send(controller, *, session=source, prompt=None):
        arguments = json.dumps({"message": NOTICE})

        async def run_tool():
            if prompt is not None:
                model = baseline.model(session, [
                    [baseline.call("lark-notification", send_lark_notification.name, {"message": NOTICE})],
                    [baseline.text("Terminal notification delivered")],
                ])
                result = await run_default(
                    baseline, session, model, stream=True, input=prompt,
                    tools=[send_lark_notification],
                )
                assert any(
                    item.get("type") == "function_call_output"
                    and item.get("output") == "Notification sent successfully to Lark chat."
                    for item in model.requests[1]["input"]
                )
                return result.final_output
            return await send_lark_notification.on_invoke_tool(
                ToolContext(
                    context=baseline.context(session),
                    tool_name=send_lark_notification.name,
                    tool_call_id="synthetic-notification",
                    tool_arguments=arguments,
                ),
                arguments,
            )

        daemon = SimpleNamespace(im_controllers=[controller], _im_loops=[asyncio.get_running_loop()])
        with monkeypatch.context() as patch:
            patch.setattr(ipc_server, "_daemon_instance", None)
            server = ipc_server.DaemonIPCServer(daemon)
            server._running = True
            client_conn, server_conn = Pipe(duplex=True)

            def connect(client):
                client._conn = client_conn
                return True

            patch.setattr(DaemonIPCClient, "connect", connect)
            handler = asyncio.create_task(asyncio.to_thread(server._handle_client, server_conn, "synthetic"))
            try:
                return await asyncio.to_thread(asyncio.run, run_tool())
            finally:
                client_conn.close()
                await asyncio.wait_for(handler, timeout=6)

    inbound_sequence = count()

    async def receive_event(controller, text, *, parent_id=None, group=False):
        message_id = f"om_synthetic_{next(inbound_sequence)}"
        message = await adapter.parse_event({
            "header": {"event_type": "im.message.receive_v1", "event_id": message_id},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_synthetic_user"}},
                "message": {
                    "chat_id": GROUP if group else CHAT,
                    "chat_type": "group" if group else "p2p",
                    "message_id": message_id,
                    "parent_id": parent_id,
                    "content": json.dumps({"text": f"@_user_1 {text}" if group else text}),
                    "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_synthetic_bot"}}] if group else [],
                },
            },
        })
        assert message is not None
        await controller._handle_message(message)
        entry = controller._active_entries.get(message.chat_id)
        if entry is not None:
            await asyncio.wait_for(entry.task, timeout=5)
        return message

    return SimpleNamespace(
        baseline=baseline, current=current, source=source, start=start, send=send,
        receive=receive_event, sdk_create=sdk_create, sdk_get=sdk_get,
        model_requests=model_requests, transport=transport,
    )


async def prepare(session, text, *, jsonl=True):
    store = session.openai_session
    await store.add_items([{"role": "user", "content": text}])
    await store.migrate_legacy_context(allow_history_only=True)
    if jsonl:
        store.migrate_to_jsonl_sync()
    return store


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonl", [False, True], ids=["prepared-json", "jsonl"])
async def test_notification_reply_switches_and_acp_restore_hides_routing_records(lark_harness, monkeypatch, jsonl):
    harness = lark_harness
    current = await prepare(harness.current, "Original Feishu task", jsonl=jsonl)
    source = await prepare(harness.source, "Original terminal task", jsonl=jsonl)
    group = harness.baseline.session("session-group", harness.baseline.workspace("lark-workspace"))
    await prepare(group, "Original group task", jsonl=jsonl)

    controller = await harness.start()
    try:
        controller.set_session_for_chat(CHAT, current.session_id, is_single_chat=True)
        controller.set_session_for_chat(GROUP, group.session_id, is_single_chat=False)
        assert await harness.send(controller) == "Notification sent successfully to Lark chat."
        card_request = harness.sdk_create.call_args.args[0]
        assert card_request.body.receive_id == CHAT
        assert card_request.body.msg_type == "interactive"
        card = json.loads(card_request.body.content)
        assert card["body"]["elements"][0]["content"] == NOTICE
        assert source.session_id in card["body"]["elements"][-1]["content"]
        assert current.session_id in card["body"]["elements"][-1]["content"]
        injected = (await current.get_history_items(include_injected=True))[-1]
        assert {k: v for k, v in injected.items() if k not in {"_injected_at", "_injected_seq"}} == {
            "role": "user", "content": f"[Context from session {source.session_id}]\n{NOTICE}",
            "message_id": CARD_ID, "_injected": True, "_source_session_id": source.session_id,
        }
        assert "__ipc_load__" not in controller._routing.chats
        assert current.get_inject_info() == (source.session_id, injected["content"])

        await harness.receive(controller, "Reply in this chat", parent_id="om_an_ordinary_message")
        ordinary_session, ordinary_request = harness.model_requests[-1]
        assert ordinary_session.session_id == current.session_id
        assert NOTICE not in json.dumps(ordinary_request["input"])
        assert current.get_inject_info() is None
        harness.sdk_get.assert_called_once()
    finally:
        await controller.stop()

    controller = await harness.start()
    try:
        assert controller._get_routed_session_id(GROUP, is_group=True) == group.session_id
        assert controller._get_routed_session_id(GROUP) is None
        reply = await harness.receive(controller, "Continue that terminal task", parent_id=CARD_ID)
        assert reply.quoted_content == injected["content"]
        assert reply.quoted_sender == "[cross-session notification]"
        assert controller._get_routed_session_id(CHAT) == source.session_id
        restored, routed_request = harness.model_requests[-1]
        assert restored is not harness.source
        assert restored.openai_session.session_folder == source.session_folder
        assert restored.siada_config.workspace == harness.source.siada_config.workspace
        assert routed_request["input"][0]["content"] == "Original terminal task"
        assert NOTICE not in json.dumps(routed_request["input"][:-1])
        blocks = routed_request["input"][-1]["content"]
        assert "Continue that terminal task" in blocks[0]["text"]
        assert NOTICE in blocks[1]["text"]
        assert json.dumps(routed_request["input"]).count(NOTICE) == 1
        assert not any(item.get("_injected") for item in routed_request["input"])
        harness.sdk_get.assert_called_once()

        current.inject_items([{"role": "user", "content": "New pending notice"}], source.session_id)
        assert current.get_inject_info() is not None
        await harness.receive(controller, f"/resume {current.session_id}")
        assert current.get_inject_info() is None
        assert controller._get_routed_session_id(CHAT) == current.session_id
        assert controller._get_routed_session_id(GROUP, is_group=True) == group.session_id
        await harness.receive(controller, "Continue the Feishu task")
        assert harness.model_requests[-1][0].openai_session.session_folder == current.session_folder
        assert NOTICE not in json.dumps(harness.model_requests[-1][1]["input"])
        await harness.receive(controller, f"/resume {group.session_id}", group=True)
        await harness.receive(controller, "Continue the group task", parent_id=CARD_ID, group=True)
        assert controller._get_routed_session_id(CHAT) == current.session_id
        assert controller._get_routed_session_id(GROUP, is_group=True) == group.session_id
        assert harness.model_requests[-1][0].session_id == group.session_id
        assert NOTICE not in json.dumps(harness.model_requests[-1][1]["input"])
    finally:
        await controller.stop()

    runtime = SiadaTurnRunner()
    monkeypatch.setattr(runtime, "_build_running_config", lambda workspace: harness.current.siada_config)
    try:
        runtime.restore_session(current.session_id, harness.current.siada_config.workspace)
        display = json.dumps(runtime.load_history_messages(current.session_id))
        assert "Original Feishu task" in display and "Continue the Feishu task" in display
        assert NOTICE not in display
        assert (await current.get_history_items(include_injected=True)).count(injected) == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_terminal_ui_prompt_sends_card_and_its_reply_restores_terminal_session(lark_harness, monkeypatch, tmp_path):
    runtime = terminal_runtime()
    harness = lark_harness
    current = await prepare(harness.current, "Feishu task")
    source = await prepare(harness.source, "Existing terminal task")
    controller = await harness.start()
    submitted = []
    prompt = "Send the release notice to Feishu"

    monkeypatch.setattr(InputOutput, "_instance", InputOutput._instance)
    monkeypatch.setattr(global_cache, "_global_cache", global_cache.GlobalCache())
    monkeypatch.setattr(ControllerUI, "send_quota_update_async", lambda self: None)
    monkeypatch.setattr(ControllerUI, "_start_quota_timer", lambda self, **kwargs: None)
    monkeypatch.setattr(ControllerUI, "_resolve_ui_theme", lambda self: "dark")

    async def terminal_connection(reader, writer):
        async def readline():
            line = await reader.readline()
            if not line:
                raise EOFError
            return line.decode()

        def send_sync(message):
            writer.write(message.to_json().encode() + b"\n")

        transport = SimpleNamespace(is_connected=True, send_sync=send_sync, disconnect=AsyncMock())
        io = InputOutput(fancy_input=False, acp_enabled=True, acp_transport=transport)
        config = replace(harness.source.siada_config, io=io, acp_mode=True)
        ui = ControllerUI(config, None, lambda: harness.source)
        loop = asyncio.get_running_loop()

        def handle_notification(method, params):
            if method == "agent/control" and params.get("action") == "list":
                loop.call_soon_threadsafe(ui.send_notification, "context/agentResponse", {
                    "requestId": params["requestId"], "rootId": params["rootId"], "result": {"agents": []},
                })

        io._notification_handler = handle_notification
        monkeypatch.setattr("siada.io.stdin_interrupt_monitor.get_stdin_monitor", lambda: SimpleNamespace(
            readline_async=readline,
        ))
        try:
            ui.show_announcements()
            ui.send_notification("ui/startupComplete", {})
            io._send_lifecycle_event({"type": "input_ready", "animation_control": "stop"})
            text = await io.get_input_async()
            submitted.append(text)
            answer = await harness.send(controller, prompt=text)
            io._send_lifecycle_event({"type": "message_start", "message_id": "answer", "message_type": "answer"})
            io._send_lifecycle_event({
                "type": "content_delta", "delta": answer, "is_final": True,
                "stream_end": True, "stream_start_id": "answer",
            })
            io._send_lifecycle_event({"type": "message_end", "message_id": "answer", "message_type": "answer"})
            ui.set_processing(False)
            await writer.drain()
            await reader.read()
        finally:
            ui.close()
            io.acp_adapter.acp_enabled = False
            writer.close()
            await writer.wait_closed()

    controller.set_session_for_chat(CHAT, current.session_id, is_single_chat=True)
    try:
        async with terminal_ui(tmp_path, harness.source.siada_config.workspace, terminal_connection, runtime) as tui:
            await tui.submit(prompt)
            await tui.expect(b"Terminal notification delivered")

        assert submitted == [prompt]
        harness.sdk_create.assert_called_once()
        assert current.get_inject_info()[0] == source.session_id
        await harness.receive(controller, "Continue from the terminal", parent_id=CARD_ID)
        restored, request = harness.model_requests[-1]
        assert controller._get_routed_session_id(CHAT) == restored.session_id == source.session_id
        assert restored.siada_config.workspace == harness.source.siada_config.workspace
        assert prompt in json.dumps(request["input"][:-1])
        assert "Continue from the terminal" in request["input"][-1]["content"][0]["text"]
        assert NOTICE in request["input"][-1]["content"][1]["text"]
    finally:
        await controller.stop()


@pytest.mark.asyncio
async def test_pending_notification_routes_first_unthreaded_message_after_restart(lark_harness):
    harness = lark_harness
    current = await prepare(harness.current, "Feishu task")
    source = await prepare(harness.source, "Terminal task")
    controller = await harness.start()
    try:
        controller.set_session_for_chat(CHAT, current.session_id, is_single_chat=True)
        await harness.send(controller)
        assert current.get_inject_info() is not None
    finally:
        await controller.stop()

    controller = await harness.start()
    try:
        assert current.get_inject_info() is not None
        await harness.receive(controller, "Follow up on the notification")
        assert controller._get_routed_session_id(CHAT) == source.session_id
        assert current.get_inject_info() is None
        assert json.dumps(harness.model_requests[-1][1]["input"]).count(NOTICE) == 1
        await harness.receive(controller, "Keep working")
        assert len(harness.model_requests) == 2
        assert NOTICE not in json.dumps(harness.model_requests[-1][1]["input"][-1])
    finally:
        await controller.stop()


@pytest.mark.asyncio
async def test_failed_card_delivery_does_not_inject_or_switch(lark_harness):
    harness = lark_harness
    current = await prepare(harness.current, "Feishu task")
    await prepare(harness.source, "Terminal task")
    harness.sdk_create.return_value = SimpleNamespace(
        success=lambda: False, code=400, msg="synthetic failure", get_log_id=lambda: "synthetic",
    )
    controller = await harness.start()
    try:
        controller.set_session_for_chat(CHAT, current.session_id, is_single_chat=True)
        result = await harness.send(controller)
        assert current.get_inject_info() is None
        assert len(await current.get_history_items(include_injected=True)) == 1
        assert result.startswith("Error:")
        await harness.receive(controller, "Continue here")
        assert controller._get_routed_session_id(CHAT) == current.session_id
    finally:
        await controller.stop()


@pytest.mark.asyncio
async def test_card_delivery_keeps_the_session_selected_before_the_network_call(lark_harness):
    harness = lark_harness
    current = await prepare(harness.current, "Feishu task")
    source = await prepare(harness.source, "Terminal task")
    send_started = asyncio.Event()
    release_send = Event()
    loop = asyncio.get_running_loop()

    def create_card(request):
        loop.call_soon_threadsafe(send_started.set)
        assert release_send.wait(timeout=5)
        return harness.sdk_create.return_value

    harness.sdk_create.side_effect = create_card
    controller = await harness.start()
    try:
        controller.set_session_for_chat(CHAT, current.session_id, is_single_chat=True)
        send_task = asyncio.create_task(harness.send(controller))
        try:
            await asyncio.wait_for(send_started.wait(), timeout=3)
            await harness.receive(controller, f"/resume {source.session_id}")
            assert controller._get_routed_session_id(CHAT) == source.session_id
        finally:
            release_send.set()
            assert await asyncio.wait_for(send_task, timeout=5) == "Notification sent successfully to Lark chat."

        assert current.get_inject_info() is not None
        assert (await current.get_history_items())[-1]["message_id"] == CARD_ID
        assert source.get_inject_info() is None
        assert all(not item.get("_injected") for item in await source.get_history_items())
    finally:
        await controller.stop()
