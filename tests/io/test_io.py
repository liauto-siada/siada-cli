import json
from io import BytesIO, StringIO, TextIOWrapper
from unittest.mock import Mock

import pytest

from siada.io.io import InputOutput


@pytest.fixture
def lifecycle_io():
    from siada.io.acp.message_builder import ACPMessageBuilder

    io = object.__new__(InputOutput)
    io.acp_enabled = True
    io.acp_adapter = Mock(builder=ACPMessageBuilder())
    io.acp_adapter.transport.is_connected = True
    return io


@pytest.mark.parametrize("messages", [
    ("Ordinary tool feedback",),
    ("Processed", 42, "items"),
    ("Compacted: 100 → 22 messages (78 removed)",),
])
@pytest.mark.parametrize("bold", [False, True])
def test_print_info_preserves_legacy_tool_lifecycle_events(lifecycle_io, messages, bold, capsys):
    io = lifecycle_io

    io.print_info(*messages, bold=bold)

    io.acp_adapter.transport.send_sync.assert_called_once()
    message = json.loads(io.acp_adapter.transport.send_sync.call_args.args[0].to_json())
    assert message["method"] == "session/update"
    params = message["params"]
    timestamp = params.pop("timestamp")
    assert isinstance(timestamp, float)
    assert params == {
        "reason": "lifecycle_event",
        "type": "tool_use",
        "delta": " ".join(str(part) for part in messages),
        "chunk_index": 0,
        "is_final": True,
        "stream_end": True,
    }
    assert capsys.readouterr().out == ""
    io.acp_adapter.tool_output.assert_not_called()


def test_print_error_sends_acp_events_without_console_output(lifecycle_io, capsys):
    io = lifecycle_io

    io.print_error(RuntimeError("synthetic failure"))

    io.acp_adapter.transport.send_sync.assert_called_once()
    params = json.loads(io.acp_adapter.transport.send_sync.call_args.args[0].to_json())["params"]
    assert params["reason"] == "lifecycle_event"
    assert params["type"] == "error"
    assert params["content"] == "RuntimeError: synthetic failure"
    io.acp_adapter.error.assert_called_once_with("RuntimeError: synthetic failure")
    assert io.num_error_outputs == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("content", [
    "Compacting context...",
    "Compacted: 100 → 22 messages (78 removed)",
    "No conversation history to compact.",
    "Nothing to compact (conversation too short or already compact).",
    "Compaction failed: synthetic failure",
    "Compaction interrupted.",
])
def test_compaction_notices_use_standalone_lifecycle_events(lifecycle_io, content, capsys):
    io = lifecycle_io

    io.print_compaction_notice(content)

    io.acp_adapter.transport.send_sync.assert_called_once()
    message = json.loads(io.acp_adapter.transport.send_sync.call_args.args[0].to_json())
    assert message["method"] == "session/update"
    params = message["params"]
    timestamp = params.pop("timestamp")
    assert isinstance(timestamp, float)
    assert params == {
        "reason": "lifecycle_event",
        "type": "info",
        "content": content,
        "bold": False,
    }
    assert capsys.readouterr().out == ""
    io.acp_adapter.tool_output.assert_not_called()
    io.acp_adapter.error.assert_not_called()


def test_compaction_notice_does_not_change_adjacent_info_events(lifecycle_io):
    io = lifecycle_io

    io.print_info("Tool output before compaction")
    io.print_compaction_notice("Compacted: 100 → 22 messages (78 removed)")
    io.print_info("Tool output after compaction")

    params = [json.loads(call.args[0].to_json())["params"]
              for call in io.acp_adapter.transport.send_sync.call_args_list]
    assert [event["type"] for event in params] == ["tool_use", "info", "tool_use"]
    assert params[0]["delta"] == "Tool output before compaction"
    assert params[2]["delta"] == "Tool output after compaction"
    for event in (params[0], params[2]):
        assert event["chunk_index"] == 0
        assert event["is_final"] is True and event["stream_end"] is True
    assert "chunk_index" not in params[1]


@pytest.mark.parametrize("method", [
    "print", "print_info", "print_compaction_notice", "print_error", "print_warning",
    "print_tool_result", "print_tool_call", "tool_output", "tool_warning", "assistant_output",
])
def test_direct_output_writes_literal_text_to_stdout(method, capsys):
    io = InputOutput(fancy_input=False)
    text = "  [bold]结果[/bold]\n  **answer**  "

    getattr(io, method)(text)

    output = capsys.readouterr()
    assert output.out == text + "\n"
    assert output.err == ""


def test_configured_and_explicit_output_streams(capsys):
    stream = StringIO()
    other = StringIO()
    io = InputOutput(fancy_input=False, output=stream)

    io.print_info("Processed", 42, "[files]", bold=True)
    io.print_info()
    io.print("Answer", file=other)
    io.print_tool_call_all_stages("[chunk]")
    io.print_tool_call_all_stages(" more", final=True)

    assert stream.getvalue() == "Processed 42 [files]\n\n[chunk] more\n"
    assert other.getvalue() == "Answer\n"
    assert capsys.readouterr().out == ""


def test_unencodable_output_is_replaced_without_repeating_the_line():
    with TextIOWrapper(BytesIO(), encoding="ascii", errors="strict") as stream:
        io = InputOutput(fancy_input=False, output=stream)

        io.print_info("Processed", "✓ [files]")

        assert stream.buffer.getvalue() == b"Processed ? [files]\n"


@pytest.mark.parametrize("method", [
    "print", "print_info", "print_error", "print_warning", "print_compaction_notice",
    "print_tool_result", "print_tool_call", "print_tool_call_all_stages", "tool_output",
    "tool_warning", "assistant_output", "rule",
])
def test_acp_without_adapter_does_not_print_to_console(lifecycle_io, method, capsys):
    lifecycle_io.acp_adapter = None

    getattr(lifecycle_io, method)("Synthetic console feedback")

    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("method", ["print_tool_result", "print_tool_call"])
def test_acp_tool_output_skips_plain_text(lifecycle_io, method, capsys):
    getattr(lifecycle_io, method)("Synthetic console feedback")

    assert capsys.readouterr().out == ""


def test_failed_acp_initialization_keeps_stdout_reserved(monkeypatch, capsys):
    monkeypatch.setattr(
        "siada.io.acp.legacy_adapter.create_io_adapter",
        Mock(side_effect=OSError("synthetic transport failure")),
    )
    io = InputOutput(acp_enabled=True)
    assert io.acp_adapter is None

    io.print_warning("Synthetic warning")

    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("adapter_present", [False, True])
def test_compaction_notices_preserve_lark_local_logging(monkeypatch, adapter_present, capsys):
    from siada.io.feishu_io import LarkIO

    io = object.__new__(LarkIO)
    io.acp_enabled = False
    io.acp_adapter = Mock() if adapter_present else None
    io._transport = Mock()
    logger = Mock()
    monkeypatch.setattr("siada.io.feishu_io.logger", logger)

    io.print_compaction_notice("Compacting context...")

    logger.info.assert_called_once_with("[LarkIO] Compacting context...")
    assert capsys.readouterr().out == ""
    io._transport.send.assert_not_called()
    if adapter_present:
        io.acp_adapter.transport.send_sync.assert_not_called()


def test_hook_notification_uses_one_lifecycle_event_without_failure(capsys):
    io = object.__new__(InputOutput)
    io.acp_enabled = True
    io.acp_adapter = Mock()
    io._send_lifecycle_event = Mock()
    io.print_hook("Synthetic hook notice", "PreToolUse", status="blocked")
    event = io._send_lifecycle_event.call_args.args[0]
    assert event["type"] == "hook"
    assert event["content"] == "Synthetic hook notice"
    assert event["hook_event"] == "PreToolUse"
    assert event["hook_status"] == "blocked"
    io.acp_adapter.error.assert_not_called()
    assert capsys.readouterr().out == ""
    io.print_hook("", "PreToolUse")
    io._send_lifecycle_event.assert_called_once()


def test_hook_notification_in_direct_cli_keeps_its_label(capsys):
    io = InputOutput(fancy_input=False)
    io.print_hook("Synthetic hook notice", "PostToolUse")
    assert capsys.readouterr().out == "[Hook · PostToolUse · notification] Synthetic hook notice\n"
    assert io.num_error_outputs == 0


def test_acp_input_reads_request_id_from_envelope(monkeypatch):
    from siada.foundation.context import context_dict_var, get_context_var
    from siada.foundation.log_context import REQUEST_ID

    token = context_dict_var.set({})
    try:
        monkeypatch.setattr(InputOutput, "_initialize_acp", lambda self, *a: None)
        monkeypatch.setattr(InputOutput, "_instance", None)
        io = InputOutput(acp_enabled=True)
        io.ring_bell = lambda: None
        monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)
        envelope = {"prompt": "/status", "_meta": {"siadaLog": {"requestId": "synthetic-request"}}}
        monkeypatch.setattr("sys.stdin", StringIO(
            "<<<SIADA_MSG_START>>>\n" + json.dumps(envelope) + "\n<<<SIADA_MSG_END>>>\n"
        ))
        assert io.get_input(display_rule=False) == "/status"
        assert get_context_var(REQUEST_ID) == "synthetic-request"
    finally:
        context_dict_var.reset(token)


def test_legacy_framed_requests_do_not_reuse_previous_request_id(monkeypatch):
    from siada.foundation.context import context_dict_var, get_context_var
    from siada.foundation.log_context import REQUEST_ID

    token = context_dict_var.set({REQUEST_ID: "previous-request"})
    try:
        monkeypatch.setattr(InputOutput, "_initialize_acp", lambda self, *a: None)
        monkeypatch.setattr(InputOutput, "_instance", None)
        io = InputOutput(acp_enabled=True)
        io.ring_bell = lambda: None
        monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)
        monkeypatch.setattr("sys.stdin", StringIO(
            "<<<SIADA_MSG_START>>>\nfirst\n<<<SIADA_MSG_END>>>\n"
            "<<<SIADA_MSG_START>>>\nsecond\n<<<SIADA_MSG_END>>>\n"
        ))
        assert io.get_input(display_rule=False) == "first"
        first = get_context_var(REQUEST_ID)
        assert io.get_input(display_rule=False) == "second"
        second = get_context_var(REQUEST_ID)
        assert first and second and first != second
        assert first != "previous-request"
    finally:
        context_dict_var.reset(token)


def test_acp_input_does_not_construct_legacy_ui_or_print_prompt(monkeypatch, capsys):
    import builtins
    from unittest.mock import Mock

    original_import = builtins.__import__

    def reject_legacy_ui(name, *args, **kwargs):
        if name == "rich" or name.startswith(
            ("rich.", "prompt_toolkit", "siada.io.custom_prompt_session")
        ):
            raise AssertionError(f"Legacy UI imported: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_legacy_ui)
    monkeypatch.setattr(InputOutput, "_initialize_acp", lambda self, *a: None)
    monkeypatch.setattr(InputOutput, "_instance", None)
    io = InputOutput(acp_enabled=True, fancy_input=True)
    assert io.prompt_session is None
    io.ring_bell = Mock()
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)
    monkeypatch.setattr("sys.stdin", StringIO(
        '<<<SIADA_MSG_START>>>\nhello\n<<<SIADA_MSG_END>>>\n'
    ))
    assert io.get_input() == "hello"
    assert capsys.readouterr().out == ""


def test_acp_input_returns_background_wakeup_without_prompt(monkeypatch, capsys):
    import threading
    from unittest.mock import Mock
    from siada.io.io import BACKGROUND_WAKEUP_SENTINEL

    monkeypatch.setattr(InputOutput, "_initialize_acp", lambda self, *a: None)
    monkeypatch.setattr(InputOutput, "_instance", None)
    io = InputOutput(acp_enabled=True)
    io.ring_bell = Mock()
    wakeup = threading.Event()
    wakeup.set()
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)
    monkeypatch.setattr("sys.stdin", StringIO(""))
    assert io.get_input(display_rule=False, wakeup_event=wakeup) == BACKGROUND_WAKEUP_SENTINEL
    assert capsys.readouterr().out == ""


def test_direct_confirmation_accepts_piped_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", StringIO("n\n"))
    io = InputOutput(fancy_input=False)

    assert not io.confirm_ask("Proceed?", subject="Install example")

    assert capsys.readouterr().out == "\nInstall example\nProceed? (Y)es/(N)o [Yes]: "
