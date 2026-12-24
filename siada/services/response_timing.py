"""Request-local elapsed time and first-output latency for model streams."""

from __future__ import annotations

from collections.abc import Callable

from agents.items import TResponseStreamEvent
from openai.types.responses import (
    Response,
    ResponseCodeInterpreterCallCodeDeltaEvent,
    ResponseCompletedEvent,
    ResponseCustomToolCall,
    ResponseCustomToolCallInputDeltaEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseMcpCallArgumentsDeltaEvent,
    ResponseOutputItemAddedEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response_output_item import McpCall


_OUTPUT_DELTA_EVENT_TYPES = (
    ResponseTextDeltaEvent,
    ResponseRefusalDeltaEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseMcpCallArgumentsDeltaEvent,
    ResponseCustomToolCallInputDeltaEvent,
    ResponseCodeInterpreterCallCodeDeltaEvent,
)
_TOOL_CALL_ITEM_TYPES = (ResponseFunctionToolCall, ResponseCustomToolCall, McpCall)


def _has_observable_output(event: TResponseStreamEvent) -> bool:
    """Ignore lifecycle events and empty deltas; named tool calls count as output."""
    if isinstance(event, ResponseOutputItemAddedEvent):
        item = getattr(event, "item", None)
        return isinstance(item, _TOOL_CALL_ITEM_TYPES) and bool(getattr(item, "name", None))

    if not isinstance(event, _OUTPUT_DELTA_EVENT_TYPES):
        return False
    delta = getattr(event, "delta", None)
    return isinstance(delta, str) and bool(delta)


class StreamResponseTiming:
    """Observe one request's stream; never store this instance on a reusable model."""

    def __init__(
        self,
        callback: Callable[[str | None, int | None, float | None, float | None], None],
        *,
        clock: Callable[[], float],
    ) -> None:
        self._callback = callback
        self._clock = clock
        self._request_started = clock()
        self._first_output: float | None = None

    def observe(self, event: TResponseStreamEvent) -> None:
        """Observe without changing or consuming the event being forwarded."""
        now = self._clock()
        if self._first_output is None and _has_observable_output(event):
            self._first_output = now
        if isinstance(event, ResponseCompletedEvent):
            self._report_completion(event.response, now)

    def _report_completion(self, response: Response, now: float) -> None:
        completed = (
            getattr(response, "status", None) in (None, "completed")
            and getattr(response, "error", None) is None
            and getattr(response, "incomplete_details", None) is None
        )
        # Total reported output includes tokens generated before visible output.
        request_seconds = now - self._request_started if completed else None
        ttft_seconds = (
            self._first_output - self._request_started
            if completed and self._first_output is not None else None
        )

        # Forward identity and usage even without valid durations so the caller
        # can invalidate staged measurements using its existing admission rules.
        usage = getattr(response, "usage", None)
        self._callback(
            getattr(response, "id", None),
            getattr(usage, "output_tokens", None),
            request_seconds,
            ttft_seconds,
        )