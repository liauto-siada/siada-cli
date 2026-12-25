"""Exercise the real turn framing with a temporarily stalled TUI reader."""

import asyncio
import json
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agents import RawResponsesStreamEvent
from openai.types.responses import (
    ResponseContentPartDoneEvent,
    ResponseCreatedEvent,
    ResponseTextDeltaEvent,
)

from siada.entrypoint.interaction.turn.conversation_turn import ConversationTurn
from siada.io.acp.legacy_adapter import LegacyACPAdapter
from siada.io.acp.message_builder import ACPMessageBuilder
from siada.io.acp.transport.stdio import StdioTransport


class StalledOutput(BytesIO):
    def __init__(self):
        super().__init__()
        self.release = Event()

    def write(self, data):
        if not self.release.wait(2):
            raise OSError("test did not release the reader")
        return super().write(data)


@pytest.mark.asyncio
async def test_slow_acp_reader_receives_the_whole_answer():
    output = StalledOutput()
    transport = StdioTransport(stdout=SimpleNamespace(buffer=output))
    await transport.connect()
    adapter = LegacyACPAdapter.__new__(LegacyACPAdapter)
    adapter.transport = transport
    adapter.builder = ACPMessageBuilder()
    adapter.acp_enabled = True
    adapter.fallback_to_console = False

    turn = ConversationTurn.__new__(ConversationTurn)
    turn.config = SimpleNamespace(
        io=SimpleNamespace(
            acp_enabled=True, acp_adapter=adapter, assistant_output=Mock(),
        ),
        llm_config=SimpleNamespace(model_name="synthetic-model"),
    )
    turn._message_counter = 0
    turn._current_message_id = None
    turn._stream_start_id = None
    turn._feed_repetition_guard = Mock()
    chunks = [f"片段{i:03d}|" for i in range(500)]
    reached_capacity = asyncio.Event()

    async def events():
        yield RawResponsesStreamEvent(
            data=ResponseCreatedEvent.model_construct(type="response.created"),
        )
        for index, chunk in enumerate(chunks):
            if index == 383:
                reached_capacity.set()
            yield RawResponsesStreamEvent(
                data=ResponseTextDeltaEvent.model_construct(
                    type="response.output_text.delta", delta=chunk,
                ),
            )
        yield RawResponsesStreamEvent(
            data=ResponseContentPartDoneEvent.model_construct(
                type="response.content_part.done",
            ),
        )

    producer = asyncio.create_task(
        turn.output_stream_content(SimpleNamespace(stream_events=events)),
    )
    try:
        await asyncio.wait_for(reached_capacity.wait(), timeout=1)
        output.release.set()
        await asyncio.wait_for(producer, timeout=2)
    finally:
        output.release.set()
        await transport.disconnect()

    frames = [json.loads(line[1:]) for line in output.getvalue().splitlines()]
    events_on_wire = [frame["params"] for frame in frames]
    deltas = [m["delta"] for m in events_on_wire if m["type"] == "content_delta"]
    assert len(deltas) == len(chunks) + 1
    assert "".join(deltas).endswith("".join(chunks) + "\n")
    assert events_on_wire[0]["type"] == "message_start"
    assert events_on_wire[-1]["type"] == "message_end"