"""Turn-owned subprocess cancellation shared with worker threads."""

from contextvars import ContextVar
import threading


class CommandScope:
    """One turn owns a process set; parallel commands share cancellation only."""

    def __init__(self):
        self.event = threading.Event()
        self.processes = set()
        self.lock = threading.Lock()

    def add(self, process):
        with self.lock:
            self.processes.add(process)
        if self.event.is_set():
            self.cancel()

    def remove(self, process):
        with self.lock:
            self.processes.discard(process)

    def cancel(self):
        from siada.tools.coder.cmd_runner import kill_process_tree

        self.event.set()
        with self.lock:
            processes = tuple(self.processes)
        for process in processes:
            alive = process.isalive() if hasattr(process, "isalive") else process.poll() is None
            if alive:
                kill_process_tree(process.pid)


current_command_scope: ContextVar[CommandScope | None] = ContextVar("command_scope", default=None)