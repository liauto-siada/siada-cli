import unittest
from io import StringIO

from rich.console import Console

from siada.io.color_settings import ColorSettings, RunningConfigColorSettings
from siada.io.io import InputOutput
import json
from unittest.mock import Mock
import pytest


@pytest.fixture
def lifecycle_io():
    from siada.io.acp.message_builder import ACPMessageBuilder

    io = object.__new__(InputOutput)
    io.acp_enabled = True
    io.acp_adapter = Mock(builder=ACPMessageBuilder())
    io.acp_adapter.transport.is_connected = True
    io._printer = Mock()
    return io


@pytest.mark.parametrize("messages", [
    ("Ordinary tool feedback",),
    ("Processed", 42, "items"),
    ("Compacted: 100 → 22 messages (78 removed)",),
])
@pytest.mark.parametrize("bold", [False, True])
def test_print_info_preserves_legacy_tool_lifecycle_events(lifecycle_io, messages, bold):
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
    io.printer.output.assert_called_once_with(*messages, bold=bold)
    io.acp_adapter.tool_output.assert_not_called()


@pytest.mark.parametrize("content", [
    "Compacting context...",
    "Compacted: 100 → 22 messages (78 removed)",
    "No conversation history to compact.",
    "Nothing to compact (conversation too short or already compact).",
    "Compaction failed: synthetic failure",
    "Compaction interrupted.",
])
def test_compaction_notices_use_standalone_lifecycle_events(lifecycle_io, content):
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
    io.printer.output.assert_called_once_with(content, bold=False)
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


@pytest.mark.parametrize("method", ["print_info", "print_compaction_notice"])
def test_info_and_compaction_notices_preserve_traditional_output(lifecycle_io, method):
    io = lifecycle_io
    io.acp_enabled = False

    getattr(io, method)("Synthetic console feedback")

    io.printer.output.assert_called_once_with("Synthetic console feedback", bold=False)
    io.acp_adapter.transport.send_sync.assert_not_called()


@pytest.mark.parametrize("adapter_present", [False, True])
def test_compaction_notices_preserve_lark_local_logging(monkeypatch, adapter_present):
    from siada.io.feishu_io import LarkIO

    io = object.__new__(LarkIO)
    io.acp_enabled = False
    io.acp_adapter = Mock() if adapter_present else None
    io._printer = Mock()
    io._transport = Mock()
    logger = Mock()
    monkeypatch.setattr("siada.io.feishu_io.logger", logger)

    io.print_compaction_notice("Compacting context...")

    logger.info.assert_called_once_with("[LarkIO] Compacting context...")
    io.printer.output.assert_not_called()
    io._transport.send.assert_not_called()
    if adapter_present:
        io.acp_adapter.transport.send_sync.assert_not_called()


def test_hook_notification_uses_one_lifecycle_event_without_failure():
    io = object.__new__(InputOutput)
    io.acp_enabled = True
    io.acp_adapter = Mock()
    io._printer = Mock()
    io._send_lifecycle_event = Mock()
    io.print_hook("Synthetic hook notice", "PreToolUse", status="blocked")
    event = io._send_lifecycle_event.call_args.args[0]
    assert event["type"] == "hook"
    assert event["content"] == "Synthetic hook notice"
    assert event["hook_event"] == "PreToolUse"
    assert event["hook_status"] == "blocked"
    io.acp_adapter.error.assert_not_called()
    io.printer.output.assert_not_called()
    io.print_hook("", "PreToolUse")
    io._send_lifecycle_event.assert_called_once()


def test_hook_notification_in_traditional_mode_is_not_an_error():
    io = object.__new__(InputOutput)
    io.acp_enabled = False
    io._printer = Mock()
    io.print_hook("Synthetic hook notice", "PostToolUse")
    io.printer.output.assert_called_once_with(
        "[Hook · PostToolUse · notification] Synthetic hook notice"
    )
    io.printer.error.assert_not_called()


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
        if name.startswith(("prompt_toolkit", "siada.io.custom_prompt_session")):
            raise AssertionError(f"Legacy UI imported: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_legacy_ui)
    monkeypatch.setattr(InputOutput, "_initialize_acp", lambda self, *a: None)
    monkeypatch.setattr(InputOutput, "_instance", None)
    io = InputOutput(acp_enabled=True, fancy_input=True)
    assert io.prompt_session is None
    assert not io.pretty
    io.ring_bell = Mock()
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)
    monkeypatch.setattr("sys.stdin", StringIO(
        '<<<SIADA_MSG_START>>>\nhello\n<<<SIADA_MSG_END>>>\n'
    ))
    assert io.get_input(display_rule=False) == "hello"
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



class TestDisplayUserInput(unittest.TestCase):

    def test_display_with_pretty_and_color(self):
        """Demonstrates display_user_input with pretty=True and a color."""
        print(f"\n--- Running: {self.test_display_with_pretty_and_color.__doc__} ---")
        color_settings = ColorSettings(user_input_color="#123456")
        running_color_settings = RunningConfigColorSettings(pretty=True, color_settings=color_settings)
        io = InputOutput(pretty=True, running_color_settings=running_color_settings)
        
        # The console needs to support colors for this test.
        # It will print directly to the terminal.
        io._console = Console(force_terminal=True, color_system="truecolor")

        io.display_user_input("This is a colored test input.")
        print("--- End of Demo ---")

    def test_display_with_pretty_no_color(self):
        """Demonstrates display_user_input with pretty=True and no color."""
        print(f"\n--- Running: {self.test_display_with_pretty_no_color.__doc__} ---")
        color_settings = ColorSettings(user_input_color=None)
        running_color_settings = RunningConfigColorSettings(pretty=True, color_settings=color_settings)
        io = InputOutput(pretty=True, running_color_settings=running_color_settings)
        
        io._console = Console(force_terminal=True)

        io.display_user_input("This is a default color test input.")
        print("--- End of Demo ---")

    def test_display_not_pretty(self):
        """Demonstrates display_user_input with pretty=False."""
        print(f"\n--- Running: {self.test_display_not_pretty.__doc__} ---")
        color_settings = ColorSettings(user_input_color="#123456")
        running_color_settings = RunningConfigColorSettings(pretty=False, color_settings=color_settings)
        io = InputOutput(pretty=False, running_color_settings=running_color_settings)

        # When not pretty, console is simple.
        io._console = Console(no_color=True)

        io.display_user_input("This is a non-pretty test input.")
        print("--- End of Demo ---")


if __name__ == '__main__':
    unittest.main()
