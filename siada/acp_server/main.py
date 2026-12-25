"""Console-script entry point for the standard ACP agent."""

import asyncio
import contextlib
import logging
import os
import platform
import stat
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO, Iterator, TextIO

# ---------------------------------------------------------------------------
# Agents-SDK import gate — keep before any other siada import: importing
# ``siada.foundation.sdk_patches`` installs a meta-path finder that serializes
# the SDK's *first* import from whichever thread needs it, so no import site has
# to remember calling ``ensure_agents_imported()``. See ``_AgentsImportGate``.
# ---------------------------------------------------------------------------
import siada.foundation.sdk_patches  # noqa: F401  # installs the import gate

from acp import run_agent

from siada.acp_server.acp_agent import SiadaAcpAgent
from siada.acp_server.prompt_content import STDIO_FRAME_LIMIT
from siada.acp_server.runtime import SiadaTurnRunner, is_slash_command
from siada.foundation.logging import remove_console_handler

ACP_LOG_PATH = Path.home() / ".siada-cli" / "logs" / "acp_server.log"


def _remove_non_file_stream_handlers(target_logger: logging.Logger) -> None:
    """Remove console StreamHandlers while keeping FileHandler instances intact."""
    for handler in list(target_logger.handlers):
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            target_logger.removeHandler(handler)
            handler.close()


def _configure_file_logging() -> None:
    """Silence console log handlers and mirror diagnostics to a dedicated file.

    External ACP hosts (such as subagent runners) inherit stderr or expect
    strictly framed JSON-RPC on stdout. Removing console StreamHandlers keeps
    stderr clean while preserving all errors and wire traffic in
    ``ACP_LOG_PATH`` for post-mortem debugging.
    """
    # Clear console StreamHandlers attached by siada.foundation.logging and any
    # third-party library that configured the root logger.
    remove_console_handler()
    _remove_non_file_stream_handlers(logging.getLogger())

    ACP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(ACP_LOG_PATH, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)

    wire_logger = logging.getLogger("siada.acp_server.wire")
    wire_logger.setLevel(logging.INFO)
    wire_logger.propagate = False
    wire_logger.addHandler(handler)


class _WritePipeProtocol(asyncio.BaseProtocol):
    """Minimal asyncio write-pipe protocol supporting StreamWriter.drain()."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._paused = False
        self._closed = False
        self._connection_error: BaseException | None = None
        self._drain_waiter: asyncio.Future[None] | None = None

    def pause_writing(self) -> None:
        self._paused = True

    def resume_writing(self) -> None:
        self._paused = False
        waiter = self._drain_waiter
        if waiter is not None:
            self._drain_waiter = None
            if not waiter.done():
                waiter.set_result(None)

    def connection_lost(self, exc: BaseException | None) -> None:
        self._closed = True
        self._paused = False
        self._connection_error = exc
        waiter = self._drain_waiter
        if waiter is not None:
            self._drain_waiter = None
            if not waiter.done():
                if exc is not None:
                    waiter.set_exception(exc)
                else:
                    waiter.set_result(None)

    async def _drain_helper(self) -> None:
        if self._closed:
            if self._connection_error is not None:
                raise self._connection_error
            return
        if not self._paused:
            return
        waiter = self._drain_waiter
        if waiter is None:
            waiter = self._loop.create_future()
            self._drain_waiter = waiter
        await waiter


class _BinaryFileWriteTransport(asyncio.BaseTransport):
    """Synchronous write transport over a dedicated binary stream (fallback)."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._closing = False

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self._closing or not data:
            return
        try:
            view = memoryview(data)
            written_total = 0
            while written_total < len(view):
                written = self._stream.write(view[written_total:])
                if written is None:
                    # Standard BufferedWriter/BytesIO returns byte count, but
                    # guard against custom streams that return None.
                    break
                if written <= 0:
                    raise OSError("Short write to isolated ACP stdout (0 bytes written)")
                written_total += written
            self._stream.flush()
        except Exception:
            logging.getLogger(__name__).exception("Error writing to isolated ACP stdout")

    def can_write_eof(self) -> bool:
        return False

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True
        with contextlib.suppress(Exception):
            self._stream.flush()

    def abort(self) -> None:
        self.close()

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return default


def _supports_posix_pipe_transport(stream: BinaryIO) -> bool:
    """Return True if asyncio's Unix pipe transports safely accept ``stream``.

    Non-TTY character devices such as ``/dev/null`` pass ``S_ISCHR`` yet fail
    kqueue registration on macOS with EINVAL, so only FIFOs, sockets, and real
    TTYs use Unix pipe transports; everything else falls back to buffered I/O.
    """
    if platform.system() == "Windows":
        return False
    try:
        fd = stream.fileno()
        mode = os.fstat(fd).st_mode
    except (OSError, ValueError):
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or (stat.S_ISCHR(mode) and os.isatty(fd))


async def _open_protocol_streams(
    proto_stdin: BinaryIO,
    proto_stdout: BinaryIO,
    *,
    limit: int = STDIO_FRAME_LIMIT,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, asyncio.BaseTransport | None]:
    """Build asyncio reader/writer streams over dedicated protocol file objects."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=limit)
    read_transport: asyncio.BaseTransport | None = None

    if _supports_posix_pipe_transport(proto_stdin):
        reader_protocol = asyncio.StreamReaderProtocol(reader)
        read_transport, _ = await loop.connect_read_pipe(lambda: reader_protocol, proto_stdin)
    else:
        def _feed_stdin() -> None:
            try:
                while True:
                    data = proto_stdin.readline()
                    if not data:
                        break
                    loop.call_soon_threadsafe(reader.feed_data, data)
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(reader.feed_eof)

        threading.Thread(target=_feed_stdin, daemon=True, name="acp-stdin-reader").start()

    try:
        write_protocol = _WritePipeProtocol()
        if _supports_posix_pipe_transport(proto_stdout):
            write_transport, _ = await loop.connect_write_pipe(lambda: write_protocol, proto_stdout)
        else:
            write_transport = _BinaryFileWriteTransport(proto_stdout)
        writer = asyncio.StreamWriter(write_transport, write_protocol, None, loop)  # type: ignore[arg-type]
    except BaseException:
        if read_transport is not None:
            with contextlib.suppress(Exception):
                read_transport.close()
        raise
    return reader, writer, read_transport


@contextlib.contextmanager
def _isolated_stdio_protocol_fds(
    stdout_log_path: Path | None = None,
) -> Iterator[tuple[BinaryIO, BinaryIO]]:
    """Reserve the process's original stdin/stdout for JSON-RPC framing only.

    Duplicates file descriptors 0 and 1 into private buffered binary handles
    for the ACP transport, then redirects both OS fds 0/1 and Python's
    ``sys.stdin`` / ``sys.stdout`` (stdin -> devnull, stdout ->
    ``stdout_log_path``). Any stray ``print()`` or C-level stdout write is
    captured in the log file instead of corrupting NDJSON framing or leaking
    onto host stderr, and stray stdin reads observe immediate EOF instead of
    stealing protocol bytes.
    """
    log_path = ACP_LOG_PATH if stdout_log_path is None else stdout_log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(Exception):
        sys.stdout.flush()

    orig_stdin = sys.stdin
    orig_stdout = sys.stdout
    saved_in_fd: int | None = None
    saved_out_fd: int | None = None
    proto_in_fd: int | None = None
    proto_out_fd: int | None = None
    proto_stdin: BinaryIO | None = None
    proto_stdout: BinaryIO | None = None
    stdin_sink: TextIO | None = None
    stdout_sink: TextIO | None = None
    stdin_redirected = False
    stdout_redirected = False
    try:
        saved_in_fd = os.dup(0)
        saved_out_fd = os.dup(1)
        proto_in_fd = os.dup(0)
        proto_out_fd = os.dup(1)
        # Buffered binary streams avoid 1-byte FileIO.readline() syscalls and
        # partial raw writes on fallback paths; POSIX pipe transports only use
        # fileno() without touching the Python buffer.
        proto_stdin = os.fdopen(proto_in_fd, "rb")
        proto_in_fd = None
        proto_stdout = os.fdopen(proto_out_fd, "wb")
        proto_out_fd = None
        stdin_sink = open(os.devnull, "r", encoding="utf-8")
        stdout_sink = open(log_path, "a", buffering=1, encoding="utf-8")
        os.dup2(stdin_sink.fileno(), 0)
        stdin_redirected = True
        os.dup2(stdout_sink.fileno(), 1)
        stdout_redirected = True
        sys.stdin = stdin_sink
        sys.stdout = stdout_sink
        yield proto_stdin, proto_stdout
    finally:
        with contextlib.suppress(Exception):
            sys.stdout.flush()
        # Restore original fds from saved duplicates (transports may have
        # already closed proto_stdin/proto_stdout during shutdown).
        if stdin_redirected and saved_in_fd is not None:
            with contextlib.suppress(Exception):
                os.dup2(saved_in_fd, 0)
        if stdout_redirected and saved_out_fd is not None:
            with contextlib.suppress(Exception):
                os.dup2(saved_out_fd, 1)
        sys.stdin = orig_stdin
        sys.stdout = orig_stdout
        for fd in (saved_in_fd, saved_out_fd, proto_in_fd, proto_out_fd):
            if fd is not None:
                with contextlib.suppress(Exception):
                    os.close(fd)
        for handle in (proto_stdin, proto_stdout, stdin_sink, stdout_sink):
            if handle is not None:
                with contextlib.suppress(Exception):
                    handle.close()


def _log_stream_event(event) -> None:
    """Log every JSON-RPC message; error payloads carry the real exception
    message in `error.data`, which the SDK otherwise discards (see
    acp.connection.Connection._run_request's `raise err from None`).
    """
    message = event.message
    params = message.get("params")
    if message.get("method") == "session/prompt" and isinstance(params, dict):
        prompt = params.get("prompt")
        if isinstance(prompt, list):
            prompt = [
                block if isinstance(block, dict) and block.get("type") == "text"
                else {"type": block.get("type"), "attachment": "[omitted]"}
                if isinstance(block, dict) else "[omitted]"
                for block in prompt
            ]
            message = {**message, "params": {**params, "prompt": prompt}}
    logging.getLogger("siada.acp_server.wire").info("%s %s", event.direction.value, message)


def create_agent(turn_runner: SiadaTurnRunner) -> SiadaAcpAgent:
    """Bind an ACP agent to the runtime owned by its transport."""
    return SiadaAcpAgent(
        turn_runner,
        turn_runner.create_session,
        model_lister=turn_runner.list_available_models,
        model_getter=turn_runner.get_model,
        model_setter=turn_runner.set_model,
        command_matcher=is_slash_command,
        command_lister=turn_runner.list_available_commands,
        command_runner=turn_runner.run_slash_command,
        session_lister=turn_runner.list_sessions,
        session_restorer=turn_runner.restore_session,
        history_lister=turn_runner.load_history_messages,
        saved_history_lister=turn_runner.load_saved_history_messages,
        history_store=turn_runner.history_store,
        status_getter=turn_runner.get_conversation_status,
        connection_setter=turn_runner.set_connection,
        tab_registrar=turn_runner.register_tab,
        trajectory_handler=turn_runner.queue_trajectory_event,
        task_setter=turn_runner.set_browser_task,
        canceller=turn_runner.cancel_browser_task,
        steerer=turn_runner.steer,
        agent_controller=turn_runner.control_agent,
    )


def initialize_process_config() -> None:
    """Load process-wide request settings once for the ACP process."""
    from siada.config.config_loader import initialize_process_request_config, load_conf

    initialize_process_request_config(load_conf())


def main() -> None:
    """Run the Siada ACP agent over the official SDK stdio transport."""
    _configure_file_logging()
    logger = logging.getLogger(__name__)

    async def _run(proto_stdin: BinaryIO, proto_stdout: BinaryIO) -> None:
        turn_runner = SiadaTurnRunner()
        agent = create_agent(turn_runner)
        read_transport: asyncio.BaseTransport | None = None
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer, read_transport = await _open_protocol_streams(proto_stdin, proto_stdout)
            # use_unstable_protocol enables the session/resume route (marked
            # unstable in the SDK router, rejected with method-not-found
            # otherwise). The JS SDK's unstable_resumeSession sends exactly the
            # "session/resume" method, so this must be on for resume support.
            await run_agent(
                agent,
                input_stream=writer,
                output_stream=reader,
                observers=[_log_stream_event],
                use_unstable_protocol=True,
            )
        finally:
            if read_transport is not None:
                with contextlib.suppress(Exception):
                    read_transport.close()
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()
            # Yield once so Unix pipe transports finalize connection_lost before
            # asyncio.run() closes the event loop (prevents ResourceWarning).
            if read_transport is not None or writer is not None:
                await asyncio.sleep(0)

            from siada.provider.provider_factory import stop_provider_admission

            stop_provider_admission()
            # Cancel in-flight browser skill/trajectory tasks and shut down
            # the lazy learning worker before the process exits.
            try:
                await turn_runner.close()
            finally:
                from siada.provider.provider_factory import shutdown_provider_runtime

                # SDK handlers have stopped; independent child/stream tasks
                # must also finish before their model connection pools close.
                await shutdown_provider_runtime()

    try:
        with _isolated_stdio_protocol_fds() as (proto_stdin, proto_stdout):
            initialize_process_config()
            asyncio.run(_run(proto_stdin, proto_stdout))
    except Exception:
        logger.exception("ACP agent terminated with an unhandled exception")
        raise
