"""Command failures belong to tool results, not the global session IO."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from siada.tools.coder import cmd_runner


@pytest.mark.parametrize("runner", ["shell", "powershell"])
def test_timeout_returns_failure_without_global_ui_events(monkeypatch, runner):
    global_io = Mock()
    get_instance = Mock(return_value=global_io)
    monkeypatch.setitem(
        sys.modules,
        "siada.io.io",
        SimpleNamespace(InputOutput=SimpleNamespace(get_instance=get_instance)),
    )
    process = Mock(
        pid=12345,
        stdout=BytesIO(b""),
        returncode=-9,
    )
    process.poll.return_value = -9
    popen = Mock(return_value=process)
    kill_tree = Mock()
    monkeypatch.setattr(cmd_runner.subprocess, "Popen", popen)
    monkeypatch.setattr(cmd_runner, "_kill_command_tree", kill_tree)
    # Expire before reading EOF so the timeout branch is deterministic.
    clock = iter([0, 2])
    monkeypatch.setattr(time, "time", lambda: next(clock, 2))
    monkeypatch.setattr(cmd_runner, "make_user_shell_env", lambda: {})

    if runner == "powershell":
        monkeypatch.setattr(cmd_runner.platform, "system", lambda: "Windows")
        monkeypatch.setattr(
            cmd_runner, "_resolve_powershell_executable", lambda: "powershell",
        )
        result = cmd_runner.run_powershell_impl("Start-Sleep 10", timeout=1)
    else:
        result = cmd_runner.run_cmd_subprocess("sleep 10", timeout=1)

    assert result == (1, "Command timed out after 1 seconds")
    kill_tree.assert_called_once_with(process)
    process.wait.assert_called_once_with(timeout=5)
    assert process.stdout.closed
    assert popen.call_args.kwargs["shell"] is (runner == "shell")
    global_io.print_error.assert_not_called()
    global_io.acp_adapter.interactive_input_cancel.assert_not_called()
    get_instance.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX shell command.")
def test_concurrent_command_timeouts_leave_global_session_untouched(monkeypatch):
    global_io = Mock()
    monkeypatch.setitem(
        sys.modules,
        "siada.io.io",
        SimpleNamespace(
            InputOutput=SimpleNamespace(get_instance=lambda: global_io),
        ),
    )
    processes = []
    original_popen = cmd_runner.subprocess.Popen

    def capture_process(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(cmd_runner.subprocess, "Popen", capture_process)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(cmd_runner.run_cmd_subprocess, "sleep 10", timeout=0.01)
            for _ in range(2)
        ]
        results = [future.result(timeout=10) for future in futures]

    assert results == [(1, "Command timed out after 0.01 seconds")] * 2
    assert len(processes) == 2
    assert all(process.poll() is not None for process in processes)
    assert all(process.stdout.closed for process in processes)
    global_io.print_error.assert_not_called()
    global_io.acp_adapter.interactive_input_cancel.assert_not_called()