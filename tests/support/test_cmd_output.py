import builtins
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

# Load these modules in the same order as the controller.
import siada.session  # noqa: F401
import siada.support.checkpoint_tracker  # noqa: F401
from siada.io.io import InputOutput
from siada.support.slash_commands import SlashCommands


@pytest.fixture
def commands():
    command_handler = object.__new__(SlashCommands)
    command_handler.io = Mock(spec=InputOutput, acp_enabled=True)
    command_handler.verbose = False
    return command_handler


def test_compare_formats_diff_without_importing_rich(commands, monkeypatch):
    original_import = builtins.__import__

    def reject_rich(name, *args, **kwargs):
        if name == "rich" or name.startswith("rich."):
            raise AssertionError(f"Unexpected Rich import: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_rich)
    tracker = Mock()
    tracker.get_checkpoint_data_by_file_name.return_value = SimpleNamespace(last_commit_hash="checkpoint")
    tracker.get_diff_set_hunks.return_value = "-before\n+after"

    commands.cmd_compare(SimpleNamespace(checkpoint_tracker=tracker), "checkpoint.txt")

    tracker.get_diff_set_hunks.assert_called_once_with("checkpoint", None)
    commands.io.print_info.assert_called_once_with(
        "Comparing with checkpoint: checkpoint.txt\n\n"
        "Differences between checkpoint and working directory:\n"
        + "=" * 60 + "\n-before\n+after"
    )
    commands.io.print_error.assert_not_called()


@pytest.mark.parametrize("state", ["connected", "disconnected", "missing", "send_error"])
def test_btw_uses_acp_without_terminal_fallback(commands, state):
    transport = Mock(is_connected=state != "disconnected")
    if state == "send_error":
        transport.send_sync.side_effect = OSError("synthetic write failure")
    commands.io.acp_adapter = None if state == "missing" else SimpleNamespace(transport=transport)

    commands._render_btw_answer("Question", "Answer")

    if state in {"connected", "send_error"}:
        transport.send_sync.assert_called_once()
        notification = transport.send_sync.call_args.args[0]
        assert notification.method == "ui/showSideQuestion"
        assert notification.params == {"question": "Question", "answer": "Answer"}
    else:
        transport.send_sync.assert_not_called()
    commands.io.print_info.assert_not_called()


def test_btw_uses_plain_text_in_terminal_mode(commands):
    commands.io.acp_enabled = False
    commands.io.acp_adapter = None

    commands._render_btw_answer("Question", "Answer")

    commands.io.print_info.assert_called_once_with("[/btw] Question\n\nAnswer")