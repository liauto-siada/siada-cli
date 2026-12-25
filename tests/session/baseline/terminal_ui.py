"""Drive the built terminal UI over a PTY and an isolated stdio bridge."""

import asyncio
import os
import shlex
import shutil
import signal
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest


def terminal_runtime():
    if sys.platform == "win32":
        pytest.skip("Requires a POSIX PTY and Unix socket")
    node = shutil.which("node")
    bundle = Path(__file__).resolve().parents[3] / "siada_cli_ui" / "bundle" / "siada-ui.js"
    if not node or not bundle.is_file():
        pytest.skip("Requires Node.js and the built Siada terminal UI")
    return node, bundle


@asynccontextmanager
async def terminal_ui(tmp_path, workspace, handler, runtime):
    import termios

    node, bundle = runtime
    connections = []
    raw = bytearray()
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()

    def connect(reader, writer):
        connections.append(asyncio.create_task(handler(reader, writer)))

    env = dict(
        os.environ, HOME=str(tmp_path / "tui-home"), TERM="xterm-256color", TERM_PROGRAM="",
        SIADA_UI_CONFIG_DIR=str(tmp_path / "tui-config"),
        SIADA_UI_LOG_DIR=str(tmp_path / "tui-logs"),
    )
    env.pop("CI", None)
    (tmp_path / "tui-home").mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="siada-acp-pty-", dir="/tmp") as socket_dir:
        address = str(Path(socket_dir) / "acp.sock")
        server = await asyncio.start_unix_server(connect, path=address)
        bridge = (
            "const socket = require('node:net').connect(process.argv[1]); "
            "process.stdin.pipe(socket); socket.pipe(process.stdout); "
            "socket.on('end', () => process.stdin.pause());"
        )
        backend_args = shlex.join(["-e", bridge, "--", address])
        master, slave = os.openpty()
        termios.tcsetwinsize(slave, (40, 100))
        process = None

        def read_terminal():
            try:
                raw.extend(os.read(master, 65536))
            except OSError:
                loop.remove_reader(master)
            ready.set()

        async def expect(text, *, after=0):
            try:
                async with asyncio.timeout(15):
                    while raw.find(text, after) == -1:
                        ready.clear()
                        await ready.wait()
            except TimeoutError as error:
                raise AssertionError(
                    f"Missing terminal output {text!r}: {raw[-1200:].decode(errors='replace')!r}"
                ) from error

        async def submit(text):
            start = len(raw)
            command = text.startswith("/")
            # A trailing space puts the cursor beyond the command-name picker.
            draft = f"{text} " if command else text
            os.write(master, b"\x1b[200~" + draft.encode() + b"\x1b[201~")
            await expect((text.split(maxsplit=1)[0] if command else text).encode(), after=start)
            # Wait for paste handling and, for commands, debounced completion.
            await asyncio.sleep(0.35 if command else 0.1)
            os.write(master, b"\r")

        try:
            process = await asyncio.create_subprocess_exec(
                node, str(bundle), "--siada-path", node, f"--siada-args={backend_args}",
                "--no-alt-screen", str(workspace),
                stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
            )
            loop.add_reader(master, read_terminal)
            await expect(b"Type a message")
            yield SimpleNamespace(expect=expect, submit=submit, raw=raw)
        finally:
            server.close()
            loop.remove_reader(master)
            if process is not None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            os.close(slave)
            os.close(master)
            if connections:
                await asyncio.wait_for(asyncio.gather(*connections), timeout=5)
            await asyncio.wait_for(server.wait_closed(), timeout=5)
