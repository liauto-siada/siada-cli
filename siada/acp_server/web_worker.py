"""Run independent web ACP channels in a single daemon-owned process."""

import asyncio
from contextlib import suppress
import json
import logging
import os
import secrets
import socket
import threading
from typing import BinaryIO

from siada.acp_server.main import (
    _configure_file_logging,
    _isolated_stdio_protocol_fds,
    _log_stream_event,
    _open_protocol_streams,
    create_agent,
    initialize_process_config,
)
from acp import run_agent

from siada.acp_server.prompt_content import STDIO_FRAME_LIMIT
from siada.acp_server.runtime import SiadaTurnRunner
from siada.provider.provider_factory import run_in_provider_runtime, stop_provider_admission

logger = logging.getLogger(__name__)


async def _run_channel(channel: socket.socket) -> None:
    reader, writer = await asyncio.open_connection(sock=channel, limit=STDIO_FRAME_LIMIT)
    try:
        runner = SiadaTurnRunner()
        try:
            writer.write(b"ready\n")
            await writer.drain()
            await run_agent(
                create_agent(runner), input_stream=writer, output_stream=reader,
                observers=[_log_stream_event], use_unstable_protocol=True,
            )
        finally:
            stop_provider_admission()
            await runner.close()
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def _run(proto_stdin: BinaryIO, proto_stdout: BinaryIO) -> None:
    control, output, transport = await _open_protocol_streams(proto_stdin, proto_stdout)
    loop = asyncio.get_running_loop()
    token = secrets.token_hex(32).encode("ascii")
    channels: dict[socket.socket, threading.Thread] = {}
    shutdown_accept = threading.Event()

    def run_channel(channel: socket.socket) -> None:
        try:
            with channel:
                # Subagents and provider pools are scoped to an event loop.
                # Closing one channel must leave the other ACP runtimes alone.
                asyncio.run(run_in_provider_runtime(_run_channel(channel)))
        except Exception:
            logger.exception("Web ACP channel terminated")
        finally:
            loop.call_soon_threadsafe(channels.pop, channel, None)

    def _accept_and_auth_blocking(listener: socket.socket) -> socket.socket | None:
        while not shutdown_accept.is_set():
            try:
                sock, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if shutdown_accept.is_set():
                    return None
                raise
            handed_off = False
            try:
                sock.settimeout(2.0)
                credential = bytearray()
                while len(credential) < len(token):
                    chunk = sock.recv(len(token) - len(credential))
                    if not chunk:
                        break
                    credential.extend(chunk)
                if not secrets.compare_digest(credential, token):
                    continue
                sock.setblocking(False)
                handed_off = True
                return sock
            except (OSError, TimeoutError):
                continue
            finally:
                if not handed_off:
                    sock.close()
        return None

    async def accept_channels(listener: socket.socket) -> None:
        while True:
            if os.name == "nt":
                # Windows IOCP forbids re-associating a socket with a second
                # ProactorEventLoop in another thread. Keep the accepted socket
                # unbound until _run_channel adopts it in its own thread loop.
                channel = await asyncio.to_thread(_accept_and_auth_blocking, listener)
                if channel is None:
                    return
                thread = threading.Thread(target=run_channel, args=(channel,), daemon=True)
                thread.start()
                channels[channel] = thread
                continue
            channel, _ = await loop.sock_accept(listener)
            handed_off = False
            try:
                credential = bytearray()
                async with asyncio.timeout(2):
                    while len(credential) < len(token):
                        chunk = await loop.sock_recv(channel, len(token) - len(credential))
                        if not chunk:
                            break
                        credential.extend(chunk)
                if not secrets.compare_digest(credential, token):
                    continue
                thread = threading.Thread(target=run_channel, args=(channel,), daemon=True)
                thread.start()
                channels[channel] = thread
                handed_off = True
            except (OSError, TimeoutError):
                continue
            finally:
                if not handed_off:
                    channel.close()

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            if os.name == "nt":
                listener.settimeout(0.5)
            else:
                listener.setblocking(False)
            output.write((json.dumps({"port": listener.getsockname()[1], "token": token.decode()}) + "\n").encode())
            await output.drain()
            acceptor = asyncio.create_task(accept_channels(listener))
            parent = asyncio.create_task(control.read(1))
            try:
                done, _ = await asyncio.wait({acceptor, parent}, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                shutdown_accept.set()
                acceptor.cancel()
                parent.cancel()
                await asyncio.gather(acceptor, parent, return_exceptions=True)
                current = tuple(channels.items())
                for channel, _ in current:
                    with suppress(OSError):
                        channel.shutdown(socket.SHUT_RDWR)
                await asyncio.gather(*(asyncio.to_thread(thread.join) for _, thread in current))
    finally:
        transport.close()
        output.close()
        await asyncio.sleep(0)


def main() -> None:
    _configure_file_logging()
    with _isolated_stdio_protocol_fds() as (proto_stdin, proto_stdout):
        initialize_process_config()
        asyncio.run(_run(proto_stdin, proto_stdout))


if __name__ == "__main__":
    main()