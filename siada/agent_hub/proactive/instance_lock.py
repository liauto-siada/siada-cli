"""Keep one daemon owner per local data directory across concurrent starts."""

import errno
import os
import sys
from pathlib import Path
from typing import BinaryIO


def is_daemon_command(command: list[str]) -> bool:
    """Recognize the executable module, not incidental text in script args."""
    return any(
        command[index:index + 2] == ["-m", "siada.agent_hub.proactive"]
        for index in range(len(command) - 1)
    )


def owns_other_data_directory(process) -> bool:
    """Exclude daemons holding another home's lock from POSIX process discovery."""
    if sys.platform == "win32":
        return False
    from siada.foundation.constants import SIADA_HOME

    current = (SIADA_HOME / "daemon.lock").resolve()
    # Older daemons have no lock. Keep their command-based discovery.
    return any(
        Path(item.path).name == "daemon.lock" and Path(item.path).resolve() != current
        for item in process.open_files()
    )


class DaemonInstanceLock:
    """Hold an OS lock for the lifetime of a daemon, retaining its file inode."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: BinaryIO | None = None

    def acquire(self) -> bool:
        if self._file is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b", buffering=0)
        try:
            if sys.platform == "win32":
                import msvcrt
                if self.path.stat().st_size == 0:
                    stream.write(b"\0")
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                os.chmod(self.path, 0o600)
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            raise
        self._file = stream
        return True

    def release(self) -> None:
        if self._file is None:
            return
        stream, self._file = self._file, None
        try:
            if sys.platform == "win32":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()