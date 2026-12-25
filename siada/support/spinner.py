import shutil
import sys
import time
from itertools import cycle


class Spinner:
    """Show installation progress on a terminal as the subprocess produces output."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._output = sys.stdout
        self._is_terminal = self._output.isatty()
        self._frames = cycle("|/-\\")
        self._next_frame_at = time.monotonic() + 0.5
        self._line_length = 0

    def step(self) -> None:
        if not self._is_terminal:
            return
        now = time.monotonic()
        if now < self._next_frame_at:
            return
        self._next_frame_at = now + 0.1

        width = max(1, shutil.get_terminal_size().columns - 1)
        line = f"{next(self._frames)} {self.text}"[:width]
        frame = "\r" + line.ljust(self._line_length)
        try:
            self._output.write(frame)
        except UnicodeEncodeError:
            self._output.write(frame.encode("ascii", errors="replace").decode("ascii"))
        self._line_length = len(line)
        self._output.flush()

    def end(self) -> None:
        if self._line_length:
            self._output.write("\r" + " " * self._line_length + "\r")
            self._line_length = 0
            self._output.flush()
