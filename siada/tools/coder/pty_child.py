"""POSIX terminal ownership for commands launched from a threaded process."""

import codecs
import errno
import os
import select
import shlex
import signal
import sys
import threading
import time
from contextlib import ExitStack
from typing import Callable

from siada.foundation.logging import logger


# Keep this program independent of the application, cwd and site packages.
# Python starts only AFTER posix_spawn has replaced the parent's address space.
_HELPER = """\
import os, select, signal, sys, time
try:
    deadline = float(sys.argv[1])
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not select.select([3], [], [], remaining)[0] or os.read(3, 1) != b'1':
        sys.exit(125)
    os.close(3)
    os.login_tty(0)
    # Explicitly inheritable application descriptors must not reach the shell.
    try:
        descriptors = os.listdir('/dev/fd')
    except OSError:
        os.closerange(3, os.sysconf('SC_OPEN_MAX'))
    else:
        for name in descriptors:
            if name.isdigit() and int(name) > 2:
                try:
                    os.close(int(name))
                except OSError:
                    pass
    if sys.argv[2]:
        os.chdir(sys.argv[2])
    # Python ignores these on startup. Restore the normal pipeline behavior
    # immediately before exec, leaving the shell's own HUP policy intact.
    for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    if time.monotonic() >= deadline:
        sys.exit(125)
    os.execvp(sys.argv[3], sys.argv[3:])
except OSError as error:
    print('PTY startup failed:', error, file=sys.stderr, flush=True)
    sys.exit(127 if isinstance(error, FileNotFoundError) else 126)
"""


def spawn_pty_child(
    command: str, *, args: list[str] | None, cwd: str | None, env: dict[str, str] | None,
    deadline: float, cancel_check: Callable[[], bool],
) -> "PtyChild":
    import termios

    argv = [command, *args] if args is not None else shlex.split(command)
    if not argv:
        raise ValueError("Empty PTY command")
    child = None
    master, slave = os.openpty()
    try:
        with ExitStack() as startup:
            startup.callback(os.close, slave)
            termios.tcsetwinsize(slave, (24, 80))
            os.set_blocking(master, False)
            # A late spawn must never run a command after its caller timed out.
            # Only the helper waits for this byte. The parent never waits for exec.
            reader, writer = os.pipe()
            startup.callback(os.close, reader)
            startup.callback(os.close, writer)
            # Redirect all standard streams before even interpreter diagnostics
            # can reach the parent's ACP transport. openpty returns CLOEXEC fds.
            actions = [(os.POSIX_SPAWN_DUP2, slave, fd) for fd in (0, 1, 2)]
            actions.append((os.POSIX_SPAWN_DUP2, reader, 3))
            # Keep native file actions limited to descriptor duplication. CPython
            # 3.12 holds the GIL here, so do potentially blocking opens and cwd
            # changes in the helper, where the parent can still enforce deadlines.
            pid = os.posix_spawn(
                sys.executable,
                [sys.executable, "-I", "-S", "-c", _HELPER, str(deadline), cwd or "", *argv],
                os.environ if env is None else env, file_actions=actions,
                setsigmask=(),
                setsigdef=(signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGCHLD),
            )
            child = PtyChild(pid, master)
            if not cancel_check() and time.monotonic() < deadline:
                os.write(writer, b"1")
    except BaseException:
        if child is not None:
            child.close(force=True)
        else:
            os.close(master)
        raise
    return child


class PtyChild:
    """The worker owns the master fd. Other threads can signal but never close it."""

    def __init__(self, pid: int, master: int) -> None:
        self.pid = pid
        self.master = master
        self.closed = False
        self.exitstatus: int | None = None
        self._lock = threading.Lock()
        self._kill_sent = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._poll = select.poll()
        self._poll.register(master, select.POLLIN)

    def _running(self) -> bool:
        if self.exitstatus is not None:
            return False
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.exitstatus = 1
            return False
        if pid:
            code = os.waitstatus_to_exitcode(status)
            self.exitstatus = code if code >= 0 else 1
        return not pid

    def isalive(self) -> bool:
        with self._lock:
            return self._running()

    def kill_group(self) -> None:
        # Serialize signaling with waitpid so a recycled PID cannot be targeted.
        with self._lock:
            if self._kill_sent or not self._running():
                return
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                # No group before login_tty. Darwin may also report EPERM
                # while the last group member is exiting.
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    logger.warning("[run_cmd][pty] stage=signal_denied pid=%s", self.pid)
                    return
            self._kill_sent = True

    def _read(self) -> bytes | None:
        try:
            return os.read(self.master, 65536)
        except BlockingIOError:
            return None
        except OSError as error:
            if error.errno == errno.EIO:  # Linux PTY EOF
                return b""
            raise

    def read_output(self, timeout: float) -> tuple[str, bool]:
        """Return only new bytes, decoded across chunk boundaries, and EOF."""
        if not self._poll.poll(int(timeout * 1000)):
            if self.isalive() or self._poll.poll(0):
                return "", False
            # A background job may still hold the slave after the shell exits.
            return self._decoder.decode(b"", final=True), True
        data = self._read()
        if data is None:
            return "", False
        return self._decoder.decode(data, final=not data), not data

    def _write(self, data: bytes) -> None:
        poll = select.poll()
        poll.register(self.master, select.POLLOUT)
        while data and self.isalive():
            if poll.poll(100):
                try:
                    data = data[os.write(self.master, data):]
                except BlockingIOError:
                    continue

    def sendline(self, text: str) -> None:
        self._write((text + "\n").encode())

    def interact(self, output_filter: Callable[[bytes], bytes]) -> None:
        import termios
        import tty

        stdin = sys.stdin.fileno()
        poll = select.poll()
        poll.register(stdin, select.POLLIN)
        poll.register(self.master, select.POLLIN)
        saved = tty.setraw(stdin)
        try:
            while True:
                events = poll.poll(100)
                if not events and not self.isalive():
                    return
                for fd, _ in events:
                    if fd == self.master:
                        data = self._read()
                        if data is None:
                            continue
                        if not data:
                            return
                        sys.stdout.buffer.write(output_filter(data))
                        sys.stdout.buffer.flush()
                    else:
                        data = os.read(stdin, 4096)
                        if not data:
                            return
                        chunk, escape, _ = data.partition(b"\x1d")
                        self._write(chunk)
                        if escape:
                            return
        finally:
            termios.tcsetattr(stdin, termios.TCSAFLUSH, saved)

    def close(self, force: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        # Release unread terminal data before waiting. On Darwin a slave close
        # can itself wait for the master to drain the echo buffer.
        try:
            if force:
                self.kill_group()
        finally:
            os.close(self.master)
        if not force:
            if self._wait(0.2):
                return
            self.kill_group()
        if not self._wait(0.5):
            logger.warning("[run_cmd][pty] stage=reap_pending pid=%s", self.pid)
            threading.Thread(target=self._reap, daemon=True).start()

    def _wait(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while self.isalive():
            if time.monotonic() >= end:
                return False
            time.sleep(0.005)
        return True

    def _reap(self) -> None:
        while self.isalive():
            time.sleep(0.5)
