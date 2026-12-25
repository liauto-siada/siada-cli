"""PTY admission covers the command lifetime without serializing startup."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from siada.services.command_scope import CommandScope, current_command_scope
from siada.tools.coder import cmd_runner


class FakeChild:
    pid = 12345
    buffer = ""
    exitstatus = 0

    def __init__(self):
        self.closed = False

    def isalive(self):
        return False

    def read_output(self, timeout):
        return "", True

    def kill_group(self):
        pass

    def close(self, force=True):
        self.closed = True

    def interact(self, output_filter):
        output_filter(b"synthetic output\n")


@pytest.fixture(autouse=True)
def isolated_pty_runtime(monkeypatch, tmp_path, caplog):
    timers = []

    class FakeTimer:
        def __init__(self, interval, callback):
            self.interval = interval
            self.callback = callback
            self.started = False
            self.cancelled = False
            timers.append(self)

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True

    logger = logging.getLogger("pty_spawn_test")
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setattr(cmd_runner, "logger", logger)
    monkeypatch.setattr(cmd_runner, "_pty_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(cmd_runner.threading, "Timer", FakeTimer)
    monkeypatch.setattr(
        cmd_runner, "make_user_shell_env",
        lambda: {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(cmd_runner, "_current_child_process", None)
    monkeypatch.setitem(
        sys.modules, "siada.io.io",
        SimpleNamespace(InputOutput=SimpleNamespace(get_instance=lambda: None)),
    )
    cmd_runner._legacy_cancel_event.clear()
    token = current_command_scope.set(None)
    try:
        yield timers
    finally:
        current_command_scope.reset(token)
        cmd_runner._legacy_cancel_event.clear()


def run_scoped(command, *, scope=None, timeout=5):
    scope = scope or CommandScope()
    token = current_command_scope.set(scope)
    try:
        return cmd_runner.run_cmd_pexpect_acp(command, timeout=timeout)
    finally:
        current_command_scope.reset(token)


class ObservedLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.contended = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if self.lock.locked():
            self.contended.set()
        acquired = self.lock.acquire(blocking=blocking, timeout=timeout)
        return acquired

    def release(self):
        self.lock.release()


def test_parallel_commands_overlap_spawn_and_execution(monkeypatch):
    startup = threading.Barrier(2)
    execution = threading.Barrier(2)
    children = []
    monkeypatch.setattr(cmd_runner, "_pty_slots", threading.BoundedSemaphore(2))

    class RunningChild(FakeChild):
        before = "done\n"

        def isalive(self):
            return not self.closed

        def read_output(self, timeout):
            execution.wait(timeout=3)
            return self.before, True

    def spawn(*args, **kwargs):
        startup.wait(timeout=3)
        child = RunningChild()
        children.append(child)
        return child

    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run_scoped, "first synthetic command")
        second = pool.submit(run_scoped, "second synthetic command")
        assert first.result(timeout=5) == (0, "done\n")
        assert second.result(timeout=5) == (0, "done\n")

    assert len(children) == 2
    assert all(child.closed for child in children)
    assert cmd_runner._pty_slots.acquire(blocking=False)
    assert cmd_runner._pty_slots.acquire(blocking=False)


@pytest.mark.parametrize("runner", ["acp", "traditional"])
@pytest.mark.parametrize("shell_exists", [False, True])
@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_every_posix_pty_branch_uses_shared_gate(
    monkeypatch, runner, shell_exists, system, tmp_path, caplog, capsys,
):
    shell = "/synthetic/shell"
    monkeypatch.setenv("SHELL", shell)
    original_exists = os.path.exists
    monkeypatch.setattr(
        cmd_runner.os.path, "exists",
        lambda path: shell_exists if path == shell else original_exists(path),
    )
    monkeypatch.setattr(cmd_runner.platform, "system", lambda: system)
    child = FakeChild()

    def spawn(*args, **kwargs):
        assert not cmd_runner._pty_slots.acquire(blocking=False)
        return child

    spawn_mock = Mock(side_effect=spawn)
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn_mock)
    function = cmd_runner.run_cmd_pexpect_acp if runner == "acp" else cmd_runner.run_cmd_pexpect
    assert function("echo synthetic", cwd=str(tmp_path), timeout=5)[0] == 0
    assert child.closed
    assert cmd_runner._pty_slots.acquire(blocking=False)
    assert spawn_mock.call_args.args[0] == (shell if shell_exists else "echo synthetic")
    assert spawn_mock.call_args.kwargs["cwd"] == str(tmp_path)
    assert f"platform={system}" in caplog.text
    assert "stage=starting" in caplog.text
    assert "stage=started" in caplog.text
    assert "echo synthetic" not in caplog.text
    assert capsys.readouterr().out == ""


def test_traditional_interactive_shell_uses_shared_gate(monkeypatch):
    child = FakeChild()

    def spawn(*args, **kwargs):
        assert not cmd_runner._pty_slots.acquire(blocking=False)
        assert kwargs["args"][:2] == ["-i", "-c"]
        return child

    monkeypatch.setattr(cmd_runner.os.path, "exists", lambda path: True)
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    assert cmd_runner.run_cmd_pexpect("pyenv versions", timeout=5)[0] == 0
    assert cmd_runner._pty_slots.acquire(blocking=False)


@pytest.mark.parametrize("reason", ["cancelled", "timeout"])
def test_queued_command_aborts_without_spawning(monkeypatch, reason, caplog, isolated_pty_runtime):
    gate = ObservedLock()
    gate.lock.acquire()
    monkeypatch.setattr(cmd_runner, "_pty_slots", gate)
    spawn = Mock(side_effect=AssertionError("An aborted command must not start"))
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    scope = CommandScope()

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(run_scoped, "synthetic command", scope=scope, timeout=0.1 if reason == "timeout" else 5)
        try:
            assert gate.contended.wait(3)
            if reason == "cancelled":
                scope.event.set()
            result = task.result(timeout=3)
        finally:
            gate.release()

    assert result[0] == 1
    assert ("timed out" if reason == "timeout" else "interrupted") in result[1]
    assert f"stage=aborted reason={reason}" in caplog.text
    assert isolated_pty_runtime == []
    assert scope.processes == set()
    spawn.assert_not_called()


@pytest.mark.parametrize("reason", ["cancelled", "timeout"])
def test_admission_rechecked_after_lock_acquisition(monkeypatch, reason):
    clock = [0.0]
    cancelled = threading.Event()
    underlying = threading.Lock()

    class ChangingLock:
        def acquire(self, **kwargs):
            underlying.acquire()
            if reason == "cancelled":
                cancelled.set()
            else:
                clock[0] = 2
            return True

        def release(self):
            underlying.release()

    monkeypatch.setattr(cmd_runner, "_pty_slots", ChangingLock())
    monkeypatch.setattr(cmd_runner.time, "monotonic", lambda: clock[0])
    spawn = Mock()
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    scope = CommandScope()
    scope.event = cancelled
    code, output = run_scoped("synthetic", scope=scope, timeout=1)
    assert code == 1
    assert ("timed out" if reason == "timeout" else "interrupted") in output
    assert not underlying.locked()
    spawn.assert_not_called()


def test_failure_logs_traceback_and_releases_gate(monkeypatch, caplog, isolated_pty_runtime):
    error = RuntimeError("synthetic fork safety rejection")
    spawn = Mock(side_effect=[error, FakeChild()])
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    with pytest.raises(RuntimeError, match="synthetic fork safety rejection"):
        run_scoped("synthetic-secret-command")
    assert cmd_runner._pty_slots.acquire(blocking=False)
    cmd_runner.release_pty()
    assert isolated_pty_runtime == []
    assert "stage=failed exception_type=RuntimeError" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "synthetic-secret-command" not in caplog.text
    assert run_scoped("next command")[0] == 0


def test_queue_and_spawn_time_use_original_timeout_budget(monkeypatch, isolated_pty_runtime):
    clock = [100.0]
    monkeypatch.setattr(cmd_runner.time, "monotonic", lambda: clock[0])

    def spawn(*args, **kwargs):
        assert isolated_pty_runtime == []
        clock[0] = 102.0
        return FakeChild()

    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    assert run_scoped("synthetic", timeout=5)[0] == 0
    assert len(isolated_pty_runtime) == 1
    assert isolated_pty_runtime[0].interval == 3
    assert isolated_pty_runtime[0].started
    assert isolated_pty_runtime[0].cancelled


@pytest.mark.parametrize("runner", ["acp", "traditional"])
def test_timeout_during_spawn_cleans_child_immediately(
    monkeypatch, runner, isolated_pty_runtime,
):
    clock = [0.0]
    monkeypatch.setattr(cmd_runner.time, "monotonic", lambda: clock[0])
    child = FakeChild()

    def spawn(*args, **kwargs):
        clock[0] = 2.0
        return child

    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    function = cmd_runner.run_cmd_pexpect_acp if runner == "acp" else cmd_runner.run_cmd_pexpect
    assert function("echo synthetic", timeout=1) == (1, "Command timed out after 1 seconds")
    assert child.closed
    assert isolated_pty_runtime == []


def test_cancellation_during_spawn_cleans_only_owned_child(monkeypatch):
    scope = CommandScope()
    child = FakeChild()
    child.isalive = lambda: not child.closed

    def spawn(*args, **kwargs):
        scope.event.set()
        return child

    child.kill_group = Mock()
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)
    assert run_scoped("synthetic", scope=scope) == (1, "Command interrupted by user (Ctrl+C)")
    child.kill_group.assert_called_once_with()
    assert scope.processes == set()
    assert child.closed


@pytest.mark.parametrize("runner", ["acp", "traditional"])
def test_failure_after_spawn_releases_scope_and_closes_child(
    monkeypatch, runner,
):
    child = FakeChild()
    monkeypatch.setattr(cmd_runner, "spawn_pty_child", Mock(return_value=child))
    monkeypatch.setattr(
        cmd_runner.threading,
        "Timer", Mock(side_effect=RuntimeError("synthetic timer failure")),
    )
    scope = CommandScope()
    token = current_command_scope.set(scope)
    try:
        function = cmd_runner.run_cmd_pexpect_acp if runner == "acp" else cmd_runner.run_cmd_pexpect
        with pytest.raises(RuntimeError, match="synthetic timer failure"):
            function("echo synthetic", timeout=5)
    finally:
        current_command_scope.reset(token)
    assert child.closed
    assert scope.processes == set()
    assert cmd_runner._pty_slots.acquire(blocking=False)


def test_aborted_spawn_preserves_other_legacy_child(monkeypatch):
    other_child = FakeChild()
    monkeypatch.setattr(cmd_runner, "_current_child_process", other_child)
    monkeypatch.setattr(
        cmd_runner, "_spawn_pty",
        Mock(side_effect=cmd_runner.PtySpawnAborted("timeout")),
    )
    assert cmd_runner.run_cmd_pexpect_acp("synthetic", timeout=1)[0] == 1
    assert cmd_runner._current_child_process is other_child
    assert not other_child.closed


def test_windows_shell_and_powershell_never_enter_pty_gate(monkeypatch):
    monkeypatch.setattr(cmd_runner.platform, "system", lambda: "Windows")
    monkeypatch.setenv("SIADA_ACP_MODE", "1")
    forbidden_spawn = Mock(side_effect=AssertionError("Windows must not enter PTY admission"))
    monkeypatch.setattr(cmd_runner, "_spawn_pty", forbidden_spawn)
    subprocess_runner = Mock(return_value=(0, "shell output"))
    monkeypatch.setattr(cmd_runner, "run_cmd_subprocess", subprocess_runner)
    assert cmd_runner.run_cmd_impl("echo synthetic") == (0, "shell output")

    process = Mock(pid=12345, stdout=BytesIO(b"powershell output\n"), returncode=0)
    process.poll.return_value = 0
    monkeypatch.setattr(cmd_runner.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(cmd_runner, "_resolve_powershell_executable", lambda: "powershell")
    with cmd_runner._pty_slots:
        assert cmd_runner.run_powershell_impl("Write-Output synthetic")[0] == 0
    forbidden_spawn.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX PTYs.")
def test_real_pty_commands_can_run_concurrently(monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", "/bin/sh")
    ready = threading.Barrier(2)
    children = []
    original_spawn = cmd_runner.spawn_pty_child
    monkeypatch.setattr(cmd_runner, "_pty_slots", threading.BoundedSemaphore(2))

    def spawn(*args, **kwargs):
        child = original_spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(cmd_runner, "spawn_pty_child", spawn)

    def command(index):
        ready.wait(timeout=3)
        # Each command waits for its peer's marker, proving execution overlap.
        peer = 1 - index
        script = (
            f"touch '{tmp_path}/{index}.ready'; "
            f"attempt=0; while test ! -f '{tmp_path}/{peer}.ready'; do "
            'attempt=$((attempt + 1)); test "$attempt" -lt 150 || exit 2; '
            "sleep 0.02; done; "
            f"printf 'done-{index}\\n'"
        )
        return run_scoped(script)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(command, (0, 1)))
    assert all(code == 0 for code, _ in results)
    assert "done-0" in results[0][1]
    assert "done-1" in results[1][1]
    assert all(child.closed for child in children)


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX fork audit hooks.")
def test_parallel_pty_startup_never_enters_fork_audit_hooks(tmp_path):
    # Installing an audit hook is irreversible, so isolate this regression.
    script = r'''
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import threading
sys.path.insert(0, sys.argv[1])
import filelock
from siada.tools.coder import cmd_runner

events = []
barrier = threading.Barrier(2)
def audit(name, args):
    if name in ("os.fork", "os.forkpty"):
        raise RuntimeError("unsafe multithreaded fork")
    if name == "os.posix_spawn":
        events.append(name)
        barrier.wait(timeout=3)

cmd_runner.make_user_shell_env = lambda: {"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]}
os.environ["SHELL"] = "/bin/sh"
sys.addaudithook(audit)
with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(cmd_runner.run_cmd_pexpect_acp, ["printf first", "printf second"]))
assert events == ["os.posix_spawn"] * 2
assert results == [(0, "first"), (0, "second")], results
'''
    env = os.environ.copy()
    env.update(HOME=str(tmp_path), SIADA_CLI_LOG_DIR=str(tmp_path / "logs"), SIADA_REMOTE_MODEL_CONFIG="0")
    result = subprocess.run(
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[3])],
        env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
