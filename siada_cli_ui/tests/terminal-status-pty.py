"""Verify the bundled UI's terminal status against an offline ACP backend."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import struct
import tempfile
import termios
import time


UI_ROOT = Path(__file__).resolve().parents[1]
OSC_REPORT = re.compile(rb"\x1b\]7501;([^\x07]*)\x07")
TITLE = re.compile(rb"\x1b\]0;([^\x07]*)\x07")


def verify(bundle: Path, supported: bool) -> None:
    log_directory = tempfile.mkdtemp(prefix="siada-terminal-status-")
    pid, master = pty.fork()
    if pid == 0:
        os.chdir(UI_ROOT)
        os.environ.update(
            TERM="xterm-256color",
            TERM_PROGRAM="iTerm.app",
            TERM_PROGRAM_VERSION="3.7.7",
            SIADA_UI_LOG_DIR=log_directory,
            SIADA_UI_CONFIG_DIR=log_directory,
        )
        os.environ.pop("SIADA_PROGRAM_STATUS", None)
        node = shutil.which("node")
        os.execv(
            node,
            [
                node, str(bundle), "--siada-path", node,
                "--siada-args", str(UI_ROOT / "tests/fixtures/three-pane-acp-server.mjs"),
                "--log-level", "debug", str(UI_ROOT),
            ],
        )
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 43, 110, 0, 0))
    raw = bytearray()
    replied = False
    exited = False

    def pump(duration: float = 0.05) -> None:
        nonlocal replied, exited
        ready, _, _ = select.select([master], [], [], duration)
        if not ready:
            return
        try:
            chunk = os.read(master, 65536)
        except OSError:
            exited = True
            return
        if not chunk:
            exited = True
            return
        raw.extend(chunk)
        if not replied and b"\x1b]7501;?\x07" in raw:
            replied = True
            response = (
                b"\x1b]7501;?:states=idle,working,blocked,done,error\x07"
                if supported else b""
            )
            os.write(master, response + b"\x1b[?1;2c")

    def wait(predicate, label: str, timeout: float = 12) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if exited or time.monotonic() >= deadline:
                raise AssertionError(f"{label}; logs: {log_directory}")
            pump()

    def command(text: str) -> None:
        os.write(master, f"\x1b[200~{text}\x1b[201~".encode())
        until = time.monotonic() + 0.4
        while time.monotonic() < until:
            pump()
        if text.startswith("/"):
            os.write(master, b"\x1b")
            until = time.monotonic() + 0.15
            while time.monotonic() < until:
                pump()
        os.write(master, b"\r")

    try:
        wait(lambda: replied and b"Type a message" in raw, "UI ready and probe answered")
        wait(lambda: b"state=idle:app=siada" in raw if supported else True, "idle record")
        command("/fixture context-usage")
        wait(lambda: b"36,653 / 1,000,000 tokens" in raw, "initial context usage")
        for model, limit in (("synthetic-fast", "600,000"), ("synthetic", "1,000,000")):
            offset = len(raw)
            command(f"/model {model}")
            expected = f"36,653 / {limit} tokens".encode()
            wait(lambda: expected in raw[offset:], f"context window refresh for {model}")
        offset = len(raw)
        command("Verify terminal status")
        wait(lambda: b"| Working" in raw[offset:], "OSC 0 working")
        wait(lambda: b"| Done" in raw[offset:], "OSC 0 completion")
        if supported:
            wait(lambda: b"state=done:app=siada" in raw[offset:], "root completed")
            assert b"state=working:id=agents/wire-agent" in raw[offset:]
            assert b"state=done:id=agents/wire-agent" in raw[offset:]
            offset = len(raw)
            command("/fixture input")
            wait(lambda: b"state=blocked:kind=permission" in raw[offset:], "permission wait")
            until = time.monotonic() + 0.4
            while time.monotonic() < until:
                pump()
            roots = [r for r in OSC_REPORT.findall(raw[offset:]) if b"id=" not in r]
            assert not any(r.startswith(b"state=done") for r in roots), roots
            offset = len(raw)
            command("yes")
            wait(lambda: b"state=done:app=siada" in raw[offset:], "answer resumes and finishes")
            offset = len(raw)
            command("/fixture lifecycle-error")
            wait(lambda: b"state=error:app=siada" in raw[offset:], "agent failure")
            until = time.monotonic() + 0.4
            while time.monotonic() < until:
                pump()
            assert b"state=done:app=siada" not in raw[offset:]
            offset = len(raw)
            command("Interrupt the offline turn")
            wait(lambda: b"state=working:id=agents/wire-agent" in raw[offset:], "interruptible turn")
            until = time.monotonic() + 0.15
            while time.monotonic() < until:
                pump()
            offset = len(raw)
            os.write(master, b"\x03")
            wait(lambda: b"state=idle:app=siada" in raw[offset:], "interrupted turn stays idle")
            until = time.monotonic() + 1.3
            while time.monotonic() < until:
                pump()
            assert b"state=done:app=siada" not in raw[offset:]
        else:
            assert OSC_REPORT.findall(raw) == [b"?"], OSC_REPORT.findall(raw)

        # Idle/error exit: no draft and two Ctrl+C presses within one second.
        os.write(master, b"\x03")
        until = time.monotonic() + 0.15
        while time.monotonic() < until:
            pump()
        os.write(master, b"\x03")
        wait(lambda: exited, "normal UI exit", timeout=8)
        if supported:
            assert OSC_REPORT.findall(raw)[-1] == b"state=clear"
        assert TITLE.findall(raw)[-1] == b""
        assert raw.count(b"\x1b[?2026h") == raw.count(b"\x1b[?2026l")
        print(json.dumps({
            "result": "PASS", "supports_7501": supported,
            "records": [r.decode() for r in OSC_REPORT.findall(raw)],
            "titles": [t.decode() for t in TITLE.findall(raw)],
            "logs": log_directory,
        }))
    finally:
        Path(log_directory, "terminal.raw").write_bytes(raw)
        # The dedicated group contains only this test UI and its fixture.
        finished, _ = os.waitpid(pid, os.WNOHANG)
        if finished == 0:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
        os.close(master)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", type=Path, default=UI_ROOT / "bundle/siada-ui.js")
    arguments = parser.parse_args()
    verify(arguments.bundle.resolve(), supported=True)
    verify(arguments.bundle.resolve(), supported=False)