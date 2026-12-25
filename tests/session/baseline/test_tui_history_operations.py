"""Replay client operations from JSONL in the production terminal renderer."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.entrypoint.interaction.controller import Controller
from siada.entrypoint.interaction.controller_ui import ControllerUI
from siada.foundation import global_cache
from siada.io.io import InputOutput
from siada.services.file_session import FileSession
from siada.support.slash_commands import SlashCommands
from tests.session.baseline.terminal_ui import terminal_runtime, terminal_ui


@pytest.mark.asyncio
async def test_tui_operations_persist_and_replay_after_reopening_session(baseline, monkeypatch, tmp_path):
    runtime = terminal_runtime()
    session = baseline.session("terminal-operation-session")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    transcript = "Synthetic conversation marker"
    answer = "Synthetic response marker"
    compaction_runs = []
    submitted = []

    monkeypatch.setattr(InputOutput, "_instance", InputOutput._instance)
    monkeypatch.setattr(global_cache, "_global_cache", global_cache.GlobalCache())
    monkeypatch.setattr(ControllerUI, "send_quota_update_async", lambda self: None)
    monkeypatch.setattr(ControllerUI, "_start_quota_timer", lambda self, **kwargs: None)
    monkeypatch.setattr(ControllerUI, "_resolve_ui_theme", lambda self: "dark")
    monkeypatch.setattr(SlashCommands, "get_commands", lambda *args: ["/compact"])

    def serve_session(active_session, *, restored):
        async def serve(reader, writer):
            loop = asyncio.get_running_loop()

            async def readline():
                line = await reader.readline()
                if not line:
                    raise EOFError
                return line.decode()

            def send_sync(message):
                loop.call_soon_threadsafe(writer.write, message.to_json().encode() + b"\n")

            transport = SimpleNamespace(is_connected=True, send_sync=send_sync, disconnect=AsyncMock())
            io = InputOutput(fancy_input=False, acp_enabled=True, acp_transport=transport)
            config = replace(active_session.siada_config, io=io, acp_mode=True)
            commands = SlashCommands(io=io)
            ui = ControllerUI(config, commands, lambda: active_session)
            controller = Controller.__new__(Controller)
            controller.config = config
            controller.session = active_session
            controller.slash_commands = commands
            controller.ui = ui
            ui.register_notification_handler()
            handle_ui_notification = io._notification_handler

            def handle_notification(method, params):
                if method == "agent/control" and params.get("action") == "list":
                    ui.send_notification("context/agentResponse", {
                        "requestId": params["requestId"], "rootId": params["rootId"], "result": {"agents": []},
                    })
                else:
                    handle_ui_notification(method, params)

            io._notification_handler = handle_notification
            with monkeypatch.context() as patch:
                patch.setattr("siada.io.stdin_interrupt_monitor.get_stdin_monitor", lambda: SimpleNamespace(
                    readline_async=readline,
                ))
                try:
                    ui.show_announcements()
                    if restored:
                        commands._send_session_history_to_ui(active_session, [])
                    ui.send_notification("ui/startupComplete", {})
                    io._send_lifecycle_event({"type": "input_ready", "animation_control": "stop"})
                    while True:
                        try:
                            prompt = await io.get_input_async()
                        except EOFError:
                            break
                        submitted.append(prompt)
                        saved = active_session.openai_session
                        if prompt == "/compact":
                            compaction_runs.append(prompt)
                            saved.start_compaction("synthetic-compaction", saved.get_context_snapshot_sync(),
                                                   trigger="manual", strategy="summary")
                            saved.finish_compaction("synthetic-compaction", status="skipped", reason_code="short_session")
                            io.print_compaction_notice("Synthetic compaction check finished")
                        else:
                            assert prompt == transcript
                            await saved.add_items([
                                {"role": "user", "content": prompt}, {"role": "assistant", "content": answer},
                            ])
                            io.print_compaction_notice(answer)
                        io._send_lifecycle_event({"type": "input_ready", "animation_control": "stop"})
                finally:
                    ui.close()
                    io.acp_adapter.acp_enabled = False
                    writer.close()
                    await writer.wait_closed()

        return serve

    async with terminal_ui(
        tmp_path / "first-terminal", session.siada_config.workspace, serve_session(session, restored=False), runtime,
    ) as tui:
        await tui.submit(transcript)
        await tui.expect(answer.encode())
        await tui.submit("/compact")
        await tui.expect(b"Synthetic compaction check finished")

    history_bytes = store.history_file.read_bytes()
    context_bytes = store.context_file.read_bytes()
    _, records = store.read_history_events()
    assert [row["type"] for row in records] == [
        "ui.prompt_submitted", "message", "message", "ui.command_echo", "ui.command_invoked",
        "context.compaction.started", "context.compaction.finished",
    ]
    assert records[0]["payload"] == {"input_kind": "text"}
    assert records[3]["payload"] == {"text": "/compact"}
    assert records[4]["payload"] == {"command": "compact"}
    session.state.openai_session = FileSession.from_file(store.history_file)

    async with terminal_ui(
        tmp_path / "reopened-terminal", session.siada_config.workspace, serve_session(session, restored=True), runtime,
    ) as tui:
        await tui.expect(answer.encode())
        await tui.expect(b"/compact")
        assert b"ui.command_invoked" not in tui.raw

    assert submitted == [transcript, "/compact"]
    assert compaction_runs == ["/compact"]
    assert store.history_file.read_bytes() == history_bytes
    assert store.context_file.read_bytes() == context_bytes


@pytest.mark.asyncio
async def test_tui_real_stdin_shell_card_and_pull_history_sync(baseline, monkeypatch, tmp_path):
    """End-to-end PTY verification through the real StdinInterruptMonitor byte stream:
    1) Local !shell renders its card without modifying api_history.jsonl or snapshot_id.
    2) Local events advance _known_snapshot so stdin session/pullHistory returns {}.
    3) External writes arrive on screen through stdin session/pullHistory without leaking control frames.
    """
    import json as _json
    import os
    import sys

    from siada.io.stdin_interrupt_monitor import StdinInterruptMonitor

    runtime = terminal_runtime()
    session = baseline.session("terminal-real-stdin-sync")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    external_store = FileSession(
        session_id=store.session_id,
        sessions_dir=store.sessions_dir,
        project_root=store.project_root,
    )

    monkeypatch.setattr(InputOutput, "_instance", InputOutput._instance)
    monkeypatch.setattr(global_cache, "_global_cache", global_cache.GlobalCache())
    monkeypatch.setattr(ControllerUI, "send_quota_update_async", lambda self: None)
    monkeypatch.setattr(ControllerUI, "_start_quota_timer", lambda self, **kwargs: None)
    monkeypatch.setattr(ControllerUI, "_resolve_ui_theme", lambda self: "dark")
    monkeypatch.setattr(SlashCommands, "get_commands", lambda *args: ["/status"])

    pull_history_payloads: list[dict] = []
    submitted_prompts: list[str] = []
    backend_io_holder: list[InputOutput] = []

    async def serve(reader, writer):
        loop = asyncio.get_running_loop()
        r_fd, w_fd = os.pipe()
        pipe_reader = os.fdopen(r_fd, "rb", buffering=0)
        pipe_writer = os.fdopen(w_fd, "wb", buffering=0)

        def send_sync(message):
            raw_json = message.to_json()
            try:
                parsed = _json.loads(raw_json)
                if parsed.get("method") == "session/pullHistoryDone":
                    pull_history_payloads.append(parsed.get("params", {}))
            except Exception:
                pass
            loop.call_soon_threadsafe(writer.write, raw_json.encode() + b"\n")

        transport = SimpleNamespace(is_connected=True, send_sync=send_sync, disconnect=AsyncMock())
        io = InputOutput(fancy_input=False, acp_enabled=True, acp_transport=transport)
        backend_io_holder.append(io)
        config = replace(session.siada_config, io=io, acp_mode=True)
        commands = SlashCommands(io=io)
        ui = ControllerUI(config, commands, lambda: session)
        ui.register_notification_handler()
        ui.register_transcript_observer()

        monitor = StdinInterruptMonitor()
        monitor.bind_async_reader()
        monitor.set_history_operation_handler(ui.record_history_operation)
        monitor.set_pull_history_handler(ui.handle_pull_history)
        monitor.set_agent_handler(lambda params: (
            ui.send_notification("context/agentResponse", {
                "requestId": params["requestId"], "rootId": params["rootId"], "result": {"agents": []},
            }) if isinstance(params, dict) and params.get("action") == "list" else None
        ))

        async def pump_stdin():
            try:
                while True:
                    chunk = await reader.read(4096)
                    if not chunk:
                        break
                    pipe_writer.write(chunk)
            finally:
                try:
                    pipe_writer.close()
                except OSError:
                    pass

        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", SimpleNamespace(buffer=pipe_reader))
            patch.setattr("siada.io.stdin_interrupt_monitor.get_stdin_monitor", lambda: monitor)
            patch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: True)
            monitor.start()
            pump_task = asyncio.create_task(pump_stdin())
            try:
                ui.show_announcements()
                ui.remember_history_state(session)
                ui.send_notification("ui/startupComplete", {})
                io._send_lifecycle_event({"type": "input_ready", "animation_control": "stop"})
                while True:
                    try:
                        prompt = await io.get_input_async()
                    except EOFError:
                        break
                    submitted_prompts.append(prompt)
                    saved = session.openai_session
                    reply = f"Ack: {prompt}"
                    await saved.add_items([
                        {"role": "user", "content": prompt},
                        {"role": "assistant", "content": reply},
                    ])
                    ui.remember_history_state(session)
                    io.print_compaction_notice(reply)
                    io._send_lifecycle_event({"type": "input_ready", "animation_control": "stop"})
            finally:
                monitor.stop()
                pump_task.cancel()
                try:
                    await pump_task
                except asyncio.CancelledError:
                    pass
                try:
                    pipe_reader.close()
                except OSError:
                    pass
                ui.close()
                io.acp_adapter.acp_enabled = False
                writer.close()
                await writer.wait_closed()

    async with terminal_ui(
        tmp_path / "real-stdin-terminal", session.siada_config.workspace, serve, runtime,
    ) as tui:
        # 1. Local !shell renders its card on screen without altering JSONL or snapshot_id.
        history_before_shell = store.history_file.read_bytes()
        snapshot_before_shell = store.history_snapshot_id()
        await tui.submit("!echo SHELL_CARD_VISIBLE_MARKER")
        await tui.expect(b"SHELL_CARD_VISIBLE_MARKER")
        await asyncio.sleep(0.2)
        assert store.history_file.read_bytes() == history_before_shell
        assert store.history_snapshot_id() == snapshot_before_shell

        # 2. Local backend event advances _known_snapshot; next prompt's stdin pullHistory returns {}.
        backend_io_holder[0].print_info("Local notice without full rewrite")
        await tui.expect(b"Local notice without full rewrite")
        pull_history_payloads.clear()
        await tui.submit("First turn after local notice")
        await tui.expect(b"Ack: First turn after local notice")
        assert pull_history_payloads
        assert pull_history_payloads[0] == {}

        # 3. External write from a second FileSession arrives on screen via real stdin session/pullHistory.
        external_store.add_items_sync([
            {"role": "assistant", "content": "External IM channel message"},
        ])
        pull_history_payloads.clear()
        await tui.submit("Second turn triggers external pull")
        await tui.expect(b"External IM channel message")
        await tui.expect(b"Ack: Second turn triggers external pull")
        assert any(
            any(m.get("content") == "External IM channel message" for m in payload.get("messages", []))
            for payload in pull_history_payloads
        )

    assert submitted_prompts == [
        "First turn after local notice",
        "Second turn triggers external pull",
    ]
