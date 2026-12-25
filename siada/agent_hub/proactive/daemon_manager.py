"""Daemon process manager."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from siada.foundation.logging import logger
from siada.agent_hub.proactive.instance_lock import is_daemon_command, owns_other_data_directory


class DaemonManager:
    """Manages daemon process lifecycle."""

    def __init__(self, pid_file: Path, daemon_script: Path):
        """
        Initialize daemon manager.

        Args:
            pid_file: Path to PID file (unused, kept for compatibility)
            daemon_script: Path to daemon entry script
        """
        self.daemon_script = daemon_script

    def _find_daemon_matches(self) -> list[tuple[int, int]]:
        import psutil

        matches: list[tuple[int, int]] = []
        for proc in psutil.process_iter(['pid', 'ppid', 'cmdline']):
            try:
                cmdline = proc.info.get('cmdline')
                if cmdline and is_daemon_command(cmdline) and not owns_other_data_directory(proc):
                    matches.append((proc.info['pid'], proc.info.get('ppid') or 0))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return matches

    def _find_daemon_process(self) -> Optional[int]:
        """
        Find the daemon process via its command line.

        Returns:
            The daemon PID, or None if none exists.
        """
        try:
            matches = self._find_daemon_matches()
            if not matches:
                return None
            # On Windows venvs, Scripts/python.exe is a launcher shim that spawns
            # the real interpreter as a child with the same cmdline. Prefer the
            # leaf process (not a parent of another matched daemon process).
            parent_pids = {ppid for _, ppid in matches}
            for pid, _ in matches:
                if pid not in parent_pids:
                    return pid
            return matches[0][0]
        except Exception:
            return None

    def is_running(self) -> bool:
        """
        Check if daemon is running.

        Returns:
            True if daemon is running, False otherwise
        """
        return self._find_daemon_process() is not None

    def get_pid(self) -> Optional[int]:
        """
        Get daemon PID if running.

        Returns:
            Process ID if running, None otherwise
        """
        return self._find_daemon_process()

    def start_daemon(self, *, _skip_running_check: bool = False) -> bool:
        """
        Start daemon process in background.

        Returns:
            True if started successfully, False if already running or failed

        Raises:
            RuntimeError: If daemon script doesn't exist
        """
        # Check if already running
        if not _skip_running_check and self.is_running():
            return False

        # Verify daemon script exists
        if not self.daemon_script.exists():
            raise RuntimeError(f"Daemon script not found: {self.daemon_script}")

        try:
            # Start daemon as background process using python -m to support package imports
            # Uses __main__.py in the proactive package
            # - stdout/stderr redirected to avoid blocking
            # - detached from parent process
            _popen_kwargs: dict = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "stdin": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                # start_new_session is a POSIX-only flag and is silently ignored on
                # Windows. Use creation flags instead to suppress the console
                # window that would otherwise pop up.
                #
                # NOTE: do NOT add DETACHED_PROCESS here. Per Microsoft's
                # CreateProcess docs, CREATE_NO_WINDOW is ignored when combined
                # with DETACHED_PROCESS, and when the parent has no console
                # (e.g. launched from an Electron/GUI host) DETACHED_PROCESS
                # actually causes Windows to allocate a fresh conhost window
                # for the child python.exe — exactly the empty black popup we
                # want to avoid. CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP +
                # DEVNULL stdio + close_fds is sufficient for the daemon to
                # outlive the parent and stay headless.
                _popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NO_WINDOW
                    | subprocess.CREATE_NEW_PROCESS_GROUP
                )
                _popen_kwargs["close_fds"] = True
            else:
                _popen_kwargs["start_new_session"] = True
            process = subprocess.Popen(
                [sys.executable, "-m", "siada.agent_hub.proactive"],
                **_popen_kwargs,
            )

            # Wait a bit to ensure process starts
            time.sleep(0.5)

            # Verify process is still running
            if process.poll() is None:
                self._last_started_pid = process.pid
                # Process started successfully
                return True
            else:
                self._last_started_pid = None
                return False

        except Exception as e:
            raise RuntimeError(f"Failed to start daemon: {e}") from e

    def stop_daemon(self, timeout: int = 10) -> bool:
        """
        Stop daemon process gracefully.

        Args:
            timeout: Seconds to wait for graceful shutdown before forcing

        Returns:
            True if stopped successfully, False if not running
        """
        pid = self.get_pid()
        if pid is None:
            return False

        import psutil

        # Track any parent venv launcher shim that shares the daemon cmdline so
        # callers (e.g. --restart-daemon) do not race its exit after the leaf stops.
        watched_pids = {pid}
        try:
            matches = self._find_daemon_matches()
            matched_pids = {p for p, _ in matches}
            for proc_pid, ppid in matches:
                if proc_pid == pid and ppid in matched_pids:
                    watched_pids.add(ppid)
        except Exception:
            pass

        try:
            # Send SIGTERM for graceful shutdown
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                return False

            # Wait for process (and any parent venv shim) to terminate.
            # Note: on Windows, os.kill(pid, 0) raises OSError(WinError 87)
            # instead of ProcessLookupError when the process is gone; psutil
            # handles termination checks portably across POSIX and Windows.
            for _ in range(timeout * 10):  # Check every 0.1s
                if all(not psutil.pid_exists(p) for p in watched_pids):
                    return True
                time.sleep(0.1)

            # Process didn't terminate - force kill
            force_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
            try:
                os.kill(pid, force_sig)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            time.sleep(0.5)
            return True

        except Exception:
            return False

    def _resolve_started_leaf_pid(self, started_pid: int) -> Optional[int]:
        """Resolve the leaf daemon PID from a freshly spawned process without scanning all OS processes."""
        import psutil

        try:
            proc = psutil.Process(started_pid)
            if not proc.is_running():
                return None
            # On Windows venvs, Scripts/python.exe is a launcher shim that spawns
            # the real interpreter as a child with the same daemon cmdline.
            for child in proc.children():
                try:
                    cmdline = child.cmdline()
                    if cmdline and is_daemon_command(cmdline):
                        return child.pid
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            cmdline = proc.cmdline()
            if cmdline and is_daemon_command(cmdline):
                return proc.pid
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            return None
        return None

    def ensure_daemon(self) -> tuple[bool, Optional[int]]:
        """
        Ensure daemon is running, start if necessary.

        Returns:
            Tuple of (was_started, pid)
            - was_started: True if daemon was triggered to start, False if already running
            - pid: Current daemon PID if already running, None if just started (PID pending)
        """
        pid = self.get_pid()
        if pid is not None:
            return False, pid

        # Start daemon (skip redundant full-system scan since we just checked)
        self._last_started_pid = None
        success = self.start_daemon(_skip_running_check=True)
        if not success:
            return False, None

        started_pid = getattr(self, "_last_started_pid", None)
        if started_pid is not None:
            for _ in range(20):  # Wait up to 2 seconds for venv shim child if any
                leaf = self._resolve_started_leaf_pid(started_pid)
                if leaf is not None and (sys.platform != "win32" or leaf != started_pid):
                    return True, leaf
                time.sleep(0.1)
            leaf = self._resolve_started_leaf_pid(started_pid)
            if leaf is not None:
                return True, leaf

        # Wait for process to appear in process list
        for _ in range(50):  # Wait up to 5 seconds
            pid = self.get_pid()
            if pid is not None:
                return True, pid
            time.sleep(0.1)

        logger.warning("Proactive daemon started but not found in process list within 5 seconds")
        return True, None
