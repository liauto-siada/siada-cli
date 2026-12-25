"""
Stdio Transport

Provides communication via standard input/output streams.
Used for process-to-process communication (e.g., with siada-cli-ui).
"""

import sys
import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from concurrent.futures import Future
from threading import get_ident
from typing import Optional
from siada.io.acp.message_builder import ACPMessage
from .base import ACPTransport, ConnectionError, SendError, ReceiveError
from siada.foundation.logging import logger
from siada.foundation.log_context import log_fields
from .ordered_writer import OrderedWriter


_StreamFrame = tuple[bytes, Future[None]]
_stream_output: ContextVar[
    tuple["StdioTransport", int, asyncio.Task | None, list[_StreamFrame]] | None
] = ContextVar(
    "stdio_stream_output", default=None,
)


class StdioTransport(ACPTransport):
    """
    Standard Input/Output Transport
    
    Communicates via stdin/stdout using newline-delimited JSON messages.
    
    Protocol:
    - Each message is a single JSON line
    - Messages are separated by newline (\\n)
    - stdout is used for sending messages
    - stdin is used for receiving messages
    
    Usage:
        transport = StdioTransport()
        await transport.connect()
        
        # Send a message
        msg = ACPMessage(method="session/update", params={...})
        await transport.send(msg)
        
        # Receive messages via callback
        async def handle_message(msg: ACPMessage):
            print(f"Received: {msg.method}")
        
        transport.on_message(handle_message)
        await transport.start_receive_loop()
    
    Notes:
    - stdout is line-buffered for immediate delivery
    - stdin is read asynchronously
    - Errors are logged to stderr
    """
    
    def __init__(
        self,
        stdin=None,
        stdout=None,
        buffer_size: int = 8192,
        ensure_ascii: bool = False
    ):
        """
        Initialize Stdio Transport
        
        Args:
            stdin: Input stream (default: sys.stdin)
            stdout: Output stream (default: sys.stdout)
            buffer_size: Buffer size for reading (default: 8192)
            ensure_ascii: Whether to escape non-ASCII characters in JSON
        """
        super().__init__()
        self._stdin = stdin or sys.stdin
        self._stdout = stdout or sys.stdout
        self._buffer_size = buffer_size
        self._ensure_ascii = ensure_ascii
        
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._read_buffer = ""
        self._output = OrderedWriter(self._stdout.buffer)

    async def connect(self) -> None:
        """
        Connect stdio streams with a loop-independent output worker.
        
        Marks the transport as connected without setting up async pipe readers/writers.
        
        Output is serialized by one worker, and stdin is read in io.py.
        Therefore async pipe registration (connect_read_pipe/connect_write_pipe) is
        unnecessary and can cause issues:
        - On Windows: ProactorEventLoop's IOCP fails with pipe handles
          (OSError: [WinError 6] The handle is invalid)
        - On all platforms: adds complexity with no benefit since async streams
          are never actually used by business code
        
        Raises:
            ConnectionError: If already connected
        """
        if self.is_connected:
            raise ConnectionError("Already connected")
        
        self.is_connected = True
        logger.debug("[StdioTransport] Connected with ordered output")
    
    async def disconnect(self) -> None:
        """
        Disconnect stdio streams
        
        Closes writers and cleans up resources.
        """
        if not self.is_connected:
            return
        
        # Stop receive loop if running
        await self.stop_receive_loop()
        try:
            await asyncio.to_thread(self._output.close)
        finally:
            self.is_connected = False
        
        # Close writer
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception as e:
                print(f"Error closing writer: {e}", file=sys.stderr)
        
        self._reader = None
        self._writer = None
        self.is_connected = False
    
    def send_sync(self, message: ACPMessage) -> None:
        """Wait for delivery from a synchronous caller outside the event loop."""
        self._enqueue(message, coalesce=False, capture_stream_output=False).result()

    def enqueue(self, message: ACPMessage, *, coalesce: bool = True) -> Future[None]:
        """Queue a notification without waiting for stdout capacity."""
        return self._enqueue(message, coalesce=coalesce, capture_stream_output=True)

    @contextmanager
    def capture_stream_output(self) -> Iterator[list[_StreamFrame]]:
        """Collect the reliable frames produced while rendering one stream event."""
        frames: list[_StreamFrame] = []
        token = _stream_output.set((self, get_ident(), asyncio.current_task(), frames))
        try:
            yield frames
        except BaseException:
            for _, delivery in frames:
                delivery.cancel()
            raise
        finally:
            _stream_output.reset(token)

    async def flush_stream_output(self, frames: list[_StreamFrame]) -> None:
        """Admit the rendered frames in order before reading the next event."""
        index = 0
        try:
            for data, delivery in frames:
                await self._output.submit_wait(data, done=delivery)
                index += 1
        finally:
            for _, delivery in frames[index:]:
                delivery.cancel()

    def _enqueue(
        self, message: ACPMessage, *, coalesce: bool, capture_stream_output: bool,
    ) -> Future[None]:
        try:
            # Convert message to JSON
            payload = dict(message.to_dict())
            if isinstance(payload.get("params"), dict):
                payload["params"] = dict(payload["params"])
                meta = dict(payload["params"].get("_meta") or {})
                meta["siadaLog"] = log_fields()
                payload["params"]["_meta"] = meta
            json_str = json.dumps(payload, ensure_ascii=self._ensure_ascii)
            
            # Add unique delimiter and newline for reliable message separation
            # Using \x1E (Record Separator) as delimiter to avoid conflicts with content
            data = ('\x1E' + json_str + '\n').encode('utf-8')

            params = payload.get("params") or {}
            key = None
            if coalesce and message.method == "context/agentSnapshot":
                key = (message.method, params.get("rootId"), params.get("agent_id"))
            elif coalesce and message.method in {"context/agentEntry", "context/subAgentMessage"}:
                entry = params.get("entry") or {}
                if entry.get("id") and entry.get("isComplete") is False:
                    key = (message.method, params.get("rootId"), params.get("agentId", params.get("id")), entry["id"])
            priority = message.method == "context/agentResponse"
            if capture_stream_output and key is None and not priority:
                capture = _stream_output.get()
                if capture is not None:
                    transport, owner_thread, owner_task, frames = capture
                    if transport is self and owner_thread == get_ident() and owner_task is asyncio.current_task():
                        delivery: Future[None] = Future()
                        frames.append((data, delivery))
                        return delivery
            return self._output.submit(data, key=key, priority=priority)

        except Exception as e:
            raise SendError(f"Failed to send message: {e}") from e
    
    async def send(self, message: ACPMessage) -> None:
        """Await ordered delivery without blocking the event loop."""
        delivery = asyncio.wrap_future(
            self._enqueue(message, coalesce=False, capture_stream_output=False),
        )
        # Cancellation relinquishes the wait, not an already admitted frame.
        delivery.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.shield(delivery)

    async def receive(self) -> Optional[ACPMessage]:
        """
        Receive an ACP message from stdin (blocking)
        
        Reads lines from stdin and parses them as JSON messages.
        
        Returns:
            ACPMessage if available, None if EOF reached
        
        Raises:
            RuntimeError: If not connected
            ReceiveError: If receive or parse fails
        """
        if not self.is_connected or not self._reader:
            raise RuntimeError("Transport not connected")
        
        try:
            # Read a line from stdin
            line_bytes = await self._reader.readline()
            
            if not line_bytes:
                # EOF reached
                return None
            
            # Decode and strip newline
            line = line_bytes.decode('utf-8').strip()
            
            if not line:
                # Empty line, skip
                return await self.receive()
            
            # Parse JSON
            try:
                data = json.loads(line)
                return ACPMessage.from_dict(data)
            except json.JSONDecodeError as e:
                # Log parse error but don't crash
                print(f"Failed to parse JSON: {line[:100]}...", file=sys.stderr)
                print(f"Error: {e}", file=sys.stderr)
                # Continue to next line
                return await self.receive()
        
        except asyncio.CancelledError:
            raise
        except Exception as e:
            raise ReceiveError(f"Failed to receive message: {e}") from e
    
    def __repr__(self) -> str:
        """String representation"""
        return f"<StdioTransport connected={self.is_connected}>"


class StdioTransportSync:
    """
    Synchronous wrapper for StdioTransport
    
    Provides a synchronous interface for environments where async is not available.
    Uses asyncio.run() internally for each operation.
    
    Usage:
        transport = StdioTransportSync()
        transport.connect()
        
        msg = ACPMessage(method="test", params={})
        transport.send(msg)
        
        transport.disconnect()
    
    Note: Less efficient than async version. Use async when possible.
    """
    
    def __init__(self, **kwargs):
        """Initialize with same arguments as StdioTransport"""
        self._transport = StdioTransport(**kwargs)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
    
    def connect(self) -> None:
        """Connect synchronously"""
        asyncio.run(self._transport.connect())
    
    def disconnect(self) -> None:
        """Disconnect synchronously"""
        asyncio.run(self._transport.disconnect())
    
    def send(self, message: ACPMessage) -> None:
        """Send message synchronously"""
        # 🔍 Add log tracing for synchronous send
        msg_id = message.id if hasattr(message, 'id') else 'unknown'
        logger.debug(f"🔍 [STDIO SYNC SEND] Sending message {msg_id} via sync wrapper")
        asyncio.run(self._transport.send(message))
    
    def receive(self) -> Optional[ACPMessage]:
        """Receive message synchronously"""
        return asyncio.run(self._transport.receive())
    
    @property
    def is_connected(self) -> bool:
        """Check if connected"""
        return self._transport.is_connected


# Utility functions for quick testing
async def send_message_stdio(message: ACPMessage) -> None:
    """
    Quick helper to send a single message to stdout
    
    Args:
        message: ACPMessage to send
    """
    # 🔍 Add log tracing for tool function send
    msg_id = message.id if hasattr(message, 'id') else 'unknown'
    logger.debug(f"🔍 [STDIO UTIL SEND] Sending message {msg_id} via utility function")
    
    transport = StdioTransport()
    await transport.connect()
    await transport.send(message)
    await transport.disconnect()


async def receive_message_stdio() -> Optional[ACPMessage]:
    """
    Quick helper to receive a single message from stdin
    
    Returns:
        ACPMessage or None
    """
    transport = StdioTransport()
    await transport.connect()
    message = await transport.receive()
    await transport.disconnect()
    return message
