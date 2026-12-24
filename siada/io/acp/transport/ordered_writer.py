"""Bounded, single-writer output for the terminal ACP transport."""

from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
import os
import select
import stat
import threading
import time
from typing import BinaryIO

from siada.foundation.logging import logger
from siada.io.acp.transport.base import SendError


@dataclass
class _Frame:
    data: bytes
    key: tuple | None
    priority: bool
    done: Future[None]


class OrderedWriter:
    """Own one worker; never wait for pipe capacity on a submitting thread.

    The stream is borrowed, not closed. Capacity includes the in-flight frame.
    Only explicitly replaceable snapshots may be superseded. Reliable overflow
    is reported to the caller rather than silently dropping protocol events.
    """

    def __init__(
        self, stream: BinaryIO, max_frames: int = 512, max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        if max_frames < 2 or max_bytes < 2:
            raise ValueError("Output capacity must leave room for control replies")
        self._stream = stream
        self._max_frames = max_frames
        self._max_bytes = max_bytes
        self._condition = threading.Condition()
        self._queue: deque[_Frame] = deque()
        self._bytes = 0
        self._active: _Frame | None = None
        self._closing = False
        self._failure: SendError | None = None
        self._abort = threading.Event()
        self._thread: threading.Thread | None = None

    def submit(
        self, data: bytes, *, key: tuple | None = None, priority: bool = False,
    ) -> Future[None]:
        """Admit immutable bytes without blocking; reserve capacity for replies."""
        superseded = None
        with self._condition:
            if self._failure is not None:
                raise self._failure
            if self._closing:
                raise SendError("ACP output is closed")
            old = next((frame for frame in self._queue if key is not None and frame.key == key), None)
            size = self._bytes - (len(old.data) if old else 0) + len(data)
            count = len(self._queue) + bool(self._active) + (0 if old else 1)
            # Ordinary traffic cannot consume the final quarter of the queue.
            byte_limit = self._max_bytes if priority else self._max_bytes * 3 // 4
            frame_limit = self._max_frames if priority else self._max_frames * 3 // 4
            if size > byte_limit or count > frame_limit:
                logger.warning("ACP output capacity exceeded: frames=%d bytes=%d priority=%s", count, size, priority)
                raise SendError("ACP output queue capacity exceeded")
            if old is not None:
                self._queue.remove(old)
                self._bytes -= len(old.data)
                superseded = old.done
            frame = _Frame(data, key, priority, Future())
            self._queue.append(frame)
            self._bytes += len(data)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="ACP-OutputWriter", daemon=True,
                )
                self._thread.start()
            self._condition.notify_all()
        if superseded is not None and not superseded.done():
            superseded.set_result(None)
        return frame.done

    def _write(self, data: bytes) -> None:
        """Poll borrowed pipes so shutdown can interrupt a stalled consumer."""
        try:
            descriptor = self._stream.fileno()
            mode = os.fstat(descriptor).st_mode
            pollable = os.name != "nt" and (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode))
        except (AttributeError, OSError, ValueError):
            pollable = False
        if pollable:
            remaining = memoryview(data)
            while remaining:
                if self._abort.is_set():
                    raise SendError("ACP output drain timed out")
                if not select.select([], [descriptor], [], 0.1)[1]:
                    continue
                # Small writes stay within the POSIX pipe atomic-write budget.
                written = os.write(descriptor, remaining[:512])
                if written <= 0:
                    raise SendError("ACP output closed during write")
                remaining = remaining[written:]
        else:
            remaining = memoryview(data)
            while remaining:
                if self._abort.is_set():
                    raise SendError("ACP output drain timed out")
                written = self._stream.write(remaining)
                if written is None or written <= 0:
                    raise SendError("ACP output made no write progress")
                remaining = remaining[written:]
            self._stream.flush()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._queue or self._closing or self._abort.is_set(), timeout=1.0,
                )
                if not self._queue:
                    self._thread = None
                    return
                # Replies may pass replaceable display updates, but never earlier
                # reliable messages. No frame can interrupt an in-flight write.
                frame = self._queue[0]
                if frame.key is not None:
                    for candidate in self._queue:
                        if candidate.priority:
                            frame = candidate
                            break
                        if candidate.key is None:
                            break
                self._queue.remove(frame)
                self._active = frame
            try:
                self._write(frame.data)
            except Exception as error:
                failure = SendError(f"ACP output write failed: {error}")
                with self._condition:
                    self._failure = failure
                    pending = [frame, *self._queue]
                    self._queue.clear()
                    self._active = None
                    self._bytes = 0
                    self._condition.notify_all()
                for item in pending:
                    if not item.done.done():
                        item.done.set_exception(failure)
                logger.error("ACP output writer failed", exc_info=True)
                return
            with self._condition:
                self._bytes -= len(frame.data)
                self._active = None
                self._condition.notify_all()
            if not frame.done.done():
                frame.done.set_result(None)

    def close(self, timeout: float = 2.0) -> None:
        """Stop admissions, drain admitted frames, then bound stalled shutdown."""
        deadline = time.monotonic() + timeout
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            drained = self._condition.wait_for(
                lambda: not self._queue and self._active is None,
                timeout=max(0, deadline - time.monotonic()),
            )
            if not drained:
                self._abort.set()
                self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(max(0, deadline - time.monotonic()) + 0.2)
        if not drained:
            raise SendError("ACP output drain timed out")
        if self._failure is not None:
            raise self._failure