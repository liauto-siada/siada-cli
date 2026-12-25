"""Real PTY lifecycle tests including helper stalls and asynchronous admission."""

import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest
from agents import RunContextWrapper
from agents.tool_context import ToolContext

from siada.services.command_scope import CommandScope, current_command_scope
from siada.tools.coder import cmd_runner, pty_child
from siada.tools.coder.run_cmd import run_cmd


pytestmark = pytest.mark.skipif(os.name != "posix", reason="Requires POSIX terminals")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("SIADA_ACP_MODE", "1")
    monkeypatch.setattr(cmd_runner, "make_user_shell_env", lambda: {
        "HOME": str(tmp_path), "PATH": "/bin:/usr/bin", "TEST_ENV": "ok",
    })
    monkeypatch.setitem(sys.modules, "siada.io.io", SimpleNamespace(
        InputOutput=SimpleNamespace(get_instance=lambda: None),
    ))
    token = current_command_scope.set(None)
    try:
        yield
    finally:
        current_command_scope.reset(token)


async def invoke(root, command, timeout=5, scope=None):
    arguments = json.dumps({"command": command, "cwd": str(root), "timeout": timeout})
    wrapper = ToolContext.from_agent_context(
        RunContextWrapper(context=SimpleNamespace(root_dir=str(root), is_subagent=False)),
        "synthetic", tool_name="run_cmd", tool_arguments=arguments,
    )
    token = current_command_scope.set(scope or CommandScope())
    try:
        return await run_cmd.on_invoke_tool(wrapper, arguments)
    finally:
        current_command_scope.reset(token)


async def wait_for_child(scope):
    async with asyncio.timeout(3):
        while True:
            with scope.lock:
                if scope.processes:
                    return next(iter(scope.processes))
            await asyncio.sleep(0.01)


def test_terminal_environment_exit_code_and_input(tmp_path, monkeypatch):
    adapter = Mock()
    io = SimpleNamespace(acp_enabled=True, acp_adapter=adapter)
    monkeypatch.setattr(sys.modules["siada.io.io"].InputOutput, "get_instance", lambda: io)
    monkeypatch.setattr(cmd_runner, "_poll_stdin_with_timeout_check", lambda check: "answer")
    code, output = cmd_runner.run_cmd_pexpect_acp(
        'test -t 0 && test -t 1 && test -t 2 && test "$PWD" = "$HOME" || exit 1; '
        "printf 'Proceed?' >/dev/tty; read value </dev/tty; "
        'printf "%s-%s" "$TEST_ENV" "$value"; exit 7',
        cwd=str(tmp_path), timeout=4,
    )
    assert code == 7
    assert output.count("Proceed?") == 1
    assert output.endswith("ok-answer")
    adapter.interactive_input_request.assert_called_once()


def run_isolated(tmp_path, script):
    env = {
        **os.environ, "HOME": str(tmp_path), "SHELL": "/bin/sh",
        "SIADA_CLI_LOG_DIR": str(tmp_path / "logs"), "SIADA_REMOTE_MODEL_CONFIG": "0",
        "SIADA_ACP_MODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[3],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_helper_resets_signals_without_changing_parent_or_hup(tmp_path):
    run_isolated(tmp_path, r'''
import os
import signal
from siada.tools.coder import cmd_runner

signals = {signal.SIGTERM, signal.SIGINT, signal.SIGPIPE, signal.SIGQUIT}
for sig in signals:
    signal.signal(sig, signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_BLOCK, signals)
cmd_runner.make_user_shell_env = lambda: {"PATH": "/bin:/usr/bin", "HOME": os.environ["HOME"]}
def run(command):
    return cmd_runner.run_cmd_pexpect_acp(command, cwd=os.environ["HOME"], timeout=3)

for name in ["TERM", "INT", "PIPE"]:
    code, output = run(f"kill -{name} $$; printf survived")
    assert code == 1 and output == "", (name, code, output)
assert run("kill -HUP $$; printf survived") == (0, "survived")
assert run("yes | head -n 1") == (0, "y\r\n")
assert signals <= signal.pthread_sigmask(signal.SIG_BLOCK, set())
assert all(signal.getsignal(sig) == signal.SIG_IGN for sig in signals)
''')


def test_native_spawn_only_duplicates_descriptors(monkeypatch, tmp_path):
    # A blocking POSIX_SPAWN_OPEN can stall other Python threads inside libc.
    spawn = Mock(wraps=os.posix_spawn)
    monkeypatch.setattr(os, "posix_spawn", spawn)
    assert cmd_runner.run_cmd_pexpect_acp("printf ready", cwd=str(tmp_path), timeout=3) == (0, "ready")
    actions = spawn.call_args.kwargs["file_actions"]
    assert [action[0] for action in actions] == [os.POSIX_SPAWN_DUP2] * 4
    assert [action[2] for action in actions] == [0, 1, 2, 3]


def test_interpreter_exit_stops_live_command_despite_stalled_worker(tmp_path):
    output = run_isolated(tmp_path, r'''
import asyncio
import os
import threading
import time
from types import SimpleNamespace
from siada.services.command_scope import CommandScope, current_command_scope
from siada.tools.coder import cmd_runner
from siada.tools.coder.run_cmd import _submit_pty

original = cmd_runner.spawn_pty_child
entered = threading.Event()
def spawn(*args, **kwargs):
    if "blocked" in kwargs["args"][-1]:
        entered.set()
        threading.Event().wait(30)
        raise AssertionError("interpreter waited for a stuck command")
    return original(*args, **kwargs)

cmd_runner.spawn_pty_child = spawn
cmd_runner.make_user_shell_env = lambda: {"PATH": "/bin:/usr/bin", "HOME": os.environ["HOME"]}
async def main():
    ctx = SimpleNamespace(context=SimpleNamespace(is_subagent=False))
    for command in ("blocked", "exec sleep 20"):
        scope = CommandScope()
        current_command_scope.set(scope)
        await _submit_pty(ctx, command, os.environ["HOME"], 25, time.monotonic() + 25, None, scope)
    async with asyncio.timeout(4):
        while not entered.is_set() or not scope.processes:
            await asyncio.sleep(.01)
    child = next(iter(scope.processes))
    while os.getpgid(child.pid) != child.pid:
        await asyncio.sleep(.01)
    print(f"active={child.pid}", flush=True)
asyncio.run(main())
''')
    pid = int(next(line.split("=")[1] for line in output.splitlines() if line.startswith("active=")))
    assert not psutil.pid_exists(pid)


@pytest.mark.asyncio
async def test_thread_start_failure_returns_capacity(monkeypatch, tmp_path):
    from siada.tools.coder.run_cmd import _pty_workers, _submit_pty

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(cmd_runner, "_pty_slots", slots)
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("start failed")))
    with pytest.raises(RuntimeError, match="start failed"):
        await _submit_pty(Mock(), "true", str(tmp_path), 2, time.monotonic() + 2, None, CommandScope())
    assert not _pty_workers
    assert slots.acquire(blocking=False)


def test_output_drains_after_truncation_and_does_not_repeat():
    code, output = cmd_runner.run_cmd_pexpect_acp(
        "printf 'start'; printf '%080000d' 0; printf end", timeout=3,
    )
    assert code == 0
    assert output.startswith("start" + "0" * (cmd_runner.MAX_OUTPUT_LENGTH - 5))
    assert output.count("Output truncated") == 1


def test_group_signal_race_falls_back_once_and_reaps(monkeypatch):
    child = pty_child.spawn_pty_child(
        "/bin/sh", args=["-c", "exec sleep 10"], cwd=None, env={"PATH": "/bin:/usr/bin"},
        deadline=time.monotonic() + 5, cancel_check=lambda: False,
    )
    send = Mock(wraps=os.kill)
    monkeypatch.setattr(os, "killpg", Mock(side_effect=PermissionError()))
    monkeypatch.setattr(os, "kill", send)
    try:
        child.kill_group()
        child.kill_group()
    finally:
        child.close(force=True)
    send.assert_called_once_with(child.pid, signal.SIGKILL)
    assert not psutil.pid_exists(child.pid)


def test_helper_closes_inheritable_descriptors():
    reader, writer = os.pipe()
    try:
        os.set_inheritable(writer, True)
        child = pty_child.spawn_pty_child(
            sys.executable, args=["-I", "-S", "-c", f"import os; os.fstat({writer})"],
            cwd=None, env={"PATH": "/bin:/usr/bin"},
            deadline=time.monotonic() + 5, cancel_check=lambda: False,
        )
        try:
            output = ""
            for _ in range(10):
                chunk, eof = child.read_output(0.2)
                output += chunk
                if eof:
                    break
        finally:
            child.close()
        assert child.exitstatus == 1
        assert "Bad file descriptor" in output
    finally:
        os.close(reader)
        os.close(writer)


@pytest.mark.parametrize("failure", ["openpty", "pipe", "posix_spawn", "exec"])
def test_startup_failure_releases_fds_and_capacity(monkeypatch, failure):
    proc = psutil.Process()
    before = proc.num_fds()
    with monkeypatch.context() as patch:
        if failure == "exec":
            patch.setenv("SHELL", "/nonexistent/shell")
        else:
            patch.setattr(os, failure, Mock(side_effect=OSError("synthetic startup failure")))
        assert cmd_runner.run_cmd_pexpect_acp("/missing/executable", timeout=1)[0] != 0
    assert proc.num_fds() == before
    assert cmd_runner.run_cmd_pexpect_acp("printf recovered", timeout=2) == (0, "recovered")


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_stuck_pre_exec_helper_is_isolated_and_reaped(monkeypatch, tmp_path, cancel):
    scope = CommandScope()
    with monkeypatch.context() as patch:
        patch.setattr(pty_child, "_HELPER", "import time; time.sleep(30)")
        task = asyncio.create_task(invoke(tmp_path, "exit 99", 10 if cancel else 1, scope))
        child = await wait_for_child(scope)
    peer = await invoke(tmp_path, "printf peer")
    assert (peer.code, peer.output) == (0, "peer")
    assert not task.done()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    else:
        result = await asyncio.wait_for(task, 3)
        assert result.code == 1 and "timed out" in result.output
    assert not psutil.pid_exists(child.pid)
    assert child.closed and not scope.processes
    assert (await invoke(tmp_path, "printf recovered")).output == "recovered"


@pytest.mark.asyncio
async def test_eight_live_slots_queue_before_openpty_across_loops(monkeypatch, tmp_path):
    opened = Mock(wraps=os.openpty)
    monkeypatch.setattr(os, "openpty", opened)
    scopes = [CommandScope() for _ in range(8)]
    tasks = [asyncio.create_task(invoke(tmp_path, "exec sleep 20", 15, s)) for s in scopes]
    try:
        children = await asyncio.gather(*(wait_for_child(s) for s in scopes))
        assert opened.call_count == 8
        queued = asyncio.create_task(invoke(tmp_path, "touch unexpected"))
        await asyncio.sleep(0.1)
        assert not queued.done()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        result = await asyncio.to_thread(asyncio.run, invoke(tmp_path, "touch unexpected", 1))
        assert result.code == 1 and "timed out" in result.output
        assert opened.call_count == 8
        assert not (tmp_path / "unexpected").exists()
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert (await invoke(tmp_path, "printf resumed")).output == "resumed"
        assert opened.call_count == 9
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(child.closed and not psutil.pid_exists(child.pid) for child in children)
    assert all(not scope.processes for scope in scopes)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_late_spawn_cannot_execute_abandoned_command(tmp_path, monkeypatch, cancel):
    entered = threading.Event()
    release = threading.Event()
    original = os.posix_spawn
    pids = []
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(cmd_runner, "_pty_slots", slots)

    def blocked(*args, **kwargs):
        pid = original(*args, **kwargs)
        pids.append(pid)
        entered.set()
        assert release.wait(5)
        return pid

    monkeypatch.setattr(os, "posix_spawn", blocked)
    scope = CommandScope()
    task = asyncio.create_task(invoke(tmp_path, "touch unexpected", 10 if cancel else 1, scope))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        else:
            result = await asyncio.wait_for(task, 3)
            assert result.code == 1 and "timed out" in result.output
        assert not slots.acquire(blocking=False)
    finally:
        release.set()
    async with asyncio.timeout(2):
        while not slots.acquire(blocking=False):
            await asyncio.sleep(0.01)
        slots.release()
    assert not (tmp_path / "unexpected").exists()
    assert not psutil.pid_exists(pids[0])
    assert not scope.processes
