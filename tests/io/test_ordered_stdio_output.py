"""Output backpressure must not block the agent event loop or lose frames."""

import asyncio
from io import BytesIO
import json
import os
import select
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from siada.io.acp.legacy_adapter import LegacyACPAdapter
from siada.io.acp.message_builder import ACPMessage
from siada.io.acp.transport.base import SendError
from siada.io.acp.transport.ordered_writer import OrderedWriter
from siada.io.acp.transport.stdio import StdioTransport


class GatedOutput(BytesIO):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def write(self, data):
        self.entered.set()
        if not self.release.wait(2):
            raise OSError("Synthetic consumer remained stalled")
        return super().write(data)


@pytest.mark.asyncio
async def test_legacy_output_admission_and_control_stay_responsive():
    output = GatedOutput()
    transport = StdioTransport(stdout=SimpleNamespace(buffer=output))
    await transport.connect()
    adapter = LegacyACPAdapter.__new__(LegacyACPAdapter)
    adapter.transport = transport
    adapter.acp_enabled = True
    adapter.fallback_to_console = False
    adapter.is_streaming = False
    try:
        adapter._send_if_acp(lambda: ACPMessage(method="context/agentSnapshot", params={
            "rootId": "root", "agent_id": "a", "sequence": 1,
        }))
        assert await asyncio.to_thread(output.entered.wait, 1)
        # The writer is still blocked; this scheduling boundary must progress.
        await asyncio.wait_for(asyncio.sleep(0), 0.1)
        adapter._send_if_acp_robust(lambda: ACPMessage(method="context/agentResponse", params={
            "rootId": "root", "requestId": "r", "result": {"agent_id": "a"},
        }))
        output.release.set()
        await transport.disconnect()
        frames = [json.loads(line[1:]) for line in output.getvalue().splitlines()]
        assert [frame["method"] for frame in frames] == ["context/agentSnapshot", "context/agentResponse"]
        assert not output.closed
    finally:
        output.release.set()
        transport._output.close()


def test_coalescing_keeps_latest_snapshot_and_prioritizes_control_reply():
    output = GatedOutput()
    writer = OrderedWriter(output)
    try:
        first = writer.submit(b"first\n")
        assert output.entered.wait(1)
        old = writer.submit(b"old\n", key=("root", "a"))
        latest = writer.submit(b"latest\n", key=("root", "a"))
        other = writer.submit(b"other-root\n", key=("other-root", "a"))
        reply = writer.submit(b"reply\n", priority=True)
        final = writer.submit(b"complete\n")
        assert old.done()
        output.release.set()
        writer.close()
        assert output.getvalue() == b"first\nreply\nlatest\nother-root\ncomplete\n"
        for delivered in (first, latest, other, reply, final):
            assert delivered.result() is None
    finally:
        output.release.set()
        writer.close()


def test_reliable_barriers_are_not_reordered_by_priority():
    output = GatedOutput()
    writer = OrderedWriter(output)
    try:
        writer.submit(b"first\n")
        assert output.entered.wait(1)
        writer.submit(b"snapshot\n", key=("a",))
        writer.submit(b"finished\n")
        writer.submit(b"reply\n", priority=True)
        output.release.set()
        writer.close()
        assert output.getvalue() == b"first\nsnapshot\nfinished\nreply\n"
    finally:
        output.release.set()
        writer.close()


def test_capacity_counts_active_frame_and_reserves_room_for_reply():
    output = GatedOutput()
    writer = OrderedWriter(output, max_frames=4, max_bytes=100)
    try:
        writer.submit(b"1")
        assert output.entered.wait(1)
        writer.submit(b"2")
        writer.submit(b"3")
        with pytest.raises(SendError, match="capacity"):
            writer.submit(b"4")
        writer.submit(b"reply", priority=True)
        with pytest.raises(SendError, match="capacity"):
            writer.submit(b"overflow", priority=True)
        output.release.set()
        writer.close()
        assert output.getvalue() == b"123reply"
        with pytest.raises(SendError, match="closed"):
            writer.submit(b"after-close")
    finally:
        output.release.set()
        writer.close()


def test_byte_capacity_is_bounded_and_failed_replacement_keeps_admitted_data():
    output = GatedOutput()
    writer = OrderedWriter(output, max_bytes=100)
    try:
        writer.submit(b"x" * 30)
        assert output.entered.wait(1)
        writer.submit(b"old", key=("a",))
        with pytest.raises(SendError, match="capacity"):
            writer.submit(b"y" * 60, key=("a",))
        output.release.set()
        writer.close()
        assert output.getvalue() == b"x" * 30 + b"old"
    finally:
        output.release.set()
        writer.close()


def test_partial_writes_finish_each_frame_before_the_next():
    output = BytesIO()
    stream = SimpleNamespace(
        write=lambda data: output.write(data[:2]), flush=lambda: None,
    )
    writer = OrderedWriter(stream)
    writer.submit(b"first\n")
    writer.submit(b"second\n")
    writer.close()
    assert output.getvalue() == b"first\nsecond\n"


def test_write_failure_settles_waiters_and_rejects_new_messages():
    writer = OrderedWriter(SimpleNamespace(write=Mock(side_effect=OSError("synthetic failure"))))
    failed = writer.submit(b"frame")
    with pytest.raises(SendError, match="synthetic failure"):
        failed.result(timeout=1)
    with pytest.raises(SendError, match="synthetic failure"):
        writer.submit(b"next")
    with pytest.raises(SendError, match="synthetic failure"):
        writer.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX pipe readiness")
def test_stalled_pipe_shutdown_is_bounded_and_releases_writer():
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(write_fd, "wb", buffering=0)
    writer = OrderedWriter(stream)
    future = writer.submit(b"x" * (1024 * 1024))
    thread = writer._thread
    try:
        with pytest.raises(SendError, match="timed out"):
            writer.close(timeout=0.05)
        assert not thread.is_alive()
        with pytest.raises(SendError, match="timed out"):
            future.result(timeout=1)
        assert not stream.closed
    finally:
        stream.close()
        os.close(read_fd)


@pytest.mark.asyncio
async def test_waiting_for_capacity_can_be_cancelled_or_timed_out():
    output = GatedOutput()
    writer = OrderedWriter(output, max_frames=2)
    writer.submit(b"first\n")
    try:
        assert await asyncio.to_thread(output.entered.wait, 1)
        waiting = asyncio.create_task(writer.submit_wait(b"cancelled\n"))
        await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        with pytest.raises(SendError, match="stalled"):
            await writer.submit_wait(b"timed out\n", timeout=0.01)
        assert writer.submit(b"control reply\n", priority=True)
        output.release.set()
        await asyncio.to_thread(writer.close)
        assert output.getvalue() == b"first\ncontrol reply\n"
    finally:
        output.release.set()
        await asyncio.to_thread(writer.close)


@pytest.mark.asyncio
async def test_cancelling_send_does_not_cancel_admitted_frame():
    output = GatedOutput()
    transport = StdioTransport(stdout=SimpleNamespace(buffer=output))
    await transport.connect()
    message = ACPMessage(method="session/update", params={"reason": "input_ready"})
    task = asyncio.create_task(transport.send(message))
    try:
        assert await asyncio.to_thread(output.entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        output.release.set()
        await transport.disconnect()
        assert json.loads(output.getvalue()[1:])["params"]["reason"] == "input_ready"
    finally:
        output.release.set()
        transport._output.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX socket-backed stdout")
@pytest.mark.asyncio
async def test_real_slow_consumer_preserves_frames_and_loop_responsiveness():
    outgoing, incoming = socket.socketpair()
    outgoing.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    stream = outgoing.makefile("wb", buffering=0)
    transport = StdioTransport(stdout=SimpleNamespace(buffer=stream))
    await transport.connect()
    release = threading.Event()
    received = bytearray()

    def consume():
        release.wait(2)
        while received.count(b"\n") < 2:
            data = incoming.recv(65536)
            if not data:
                break
            received.extend(data)

    consumer = threading.Thread(target=consume, daemon=True)
    consumer.start()
    try:
        frame = transport.enqueue(ACPMessage(method="context/agentSnapshot", params={
            "rootId": "root", "agent_id": "a", "entries": [{"text": "x" * 200000}],
        }))
        # Wait for bytes on the real socket before queueing the reply. Replies
        # may pass queued snapshots, but cannot pass a frame already being written.
        readable, _, _ = await asyncio.wait_for(
            asyncio.to_thread(select.select, [incoming], [], [], 1), 2,
        )
        assert readable
        transport.enqueue(ACPMessage(method="context/agentResponse", params={
            "rootId": "root", "requestId": "r", "result": {"agent_id": "a"},
        }))
        await asyncio.wait_for(asyncio.sleep(0), 0.1)
        assert not frame.done()  # The real socket is full, with no active reader.
        release.set()
        await transport.disconnect()
        await asyncio.to_thread(consumer.join, 1)
        assert not consumer.is_alive()
        frames = [json.loads(line[1:]) for line in bytes(received).splitlines()]
        assert [item["method"] for item in frames] == ["context/agentSnapshot", "context/agentResponse"]
        assert len(frames[0]["params"]["entries"][0]["text"]) == 200000
    finally:
        release.set()
        stream.close()
        outgoing.close()
        consumer.join(1)
        incoming.close()