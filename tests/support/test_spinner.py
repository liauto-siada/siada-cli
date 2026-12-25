import os
from io import StringIO
from unittest.mock import Mock

from siada.support.spinner import Spinner


def test_spinner_is_silent_when_output_is_redirected(monkeypatch):
    output = StringIO()
    monkeypatch.setattr("sys.stdout", output)
    clock = Mock(return_value=0.0)
    monkeypatch.setattr("siada.support.spinner.time.monotonic", clock)

    spinner = Spinner("Installing")
    clock.return_value = 5.0
    spinner.step()
    spinner.end()

    assert output.getvalue() == ""


def test_spinner_delays_throttles_and_clears_the_progress_line(monkeypatch):
    output = StringIO()
    monkeypatch.setattr(output, "isatty", lambda: True)
    monkeypatch.setattr("sys.stdout", output)
    clock = Mock(return_value=0.0)
    monkeypatch.setattr("siada.support.spinner.time.monotonic", clock)
    monkeypatch.setattr("siada.support.spinner.shutil.get_terminal_size", lambda: os.terminal_size((80, 24)))

    spinner = Spinner("Installing")
    clock.return_value = 0.49
    spinner.step()
    assert output.getvalue() == ""

    clock.return_value = 0.5
    spinner.step()
    clock.return_value = 0.55
    spinner.step()
    assert output.getvalue() == "\r| Installing"

    clock.return_value = 0.6
    spinner.step()
    spinner.end()
    assert output.getvalue() == "\r| Installing\r/ Installing\r" + " " * 12 + "\r"