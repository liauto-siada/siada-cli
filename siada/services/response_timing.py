"""Request-local stream timing for visible-output latency and decode throughput."""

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
    ResponseOutputItemDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response_output_item import McpCall


ResponseTimingCallback = Callable[
    [str | None, int | None, float | None, float | None, float | None], None
]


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
# Hosted tools surface as completed items instead of function argument deltas.
_HOSTED_TOOL_ITEM_TYPES = frozenset({
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "computer_call",
    "image_generation_call",
    "local_shell_call",
})


def _has_observable_output(event: TResponseStreamEvent) -> bool:
    """Ignore lifecycle events and empty deltas; named tool calls count as output."""
    if isinstance(event, ResponseOutputItemAddedEvent):
        item = getattr(event, "item", None)
        return isinstance(item, _TOOL_CALL_ITEM_TYPES) and bool(getattr(item, "name", None))

    if not isinstance(event, _OUTPUT_DELTA_EVENT_TYPES):
        return False
    delta = getattr(event, "delta", None)
    return isinstance(delta, str) and bool(delta)


def _is_tool_output_item(item: object) -> bool:
    if getattr(item, "type", None) in _HOSTED_TOOL_ITEM_TYPES:
        return True
    return isinstance(item, _TOOL_CALL_ITEM_TYPES) and bool(getattr(item, "name", None))


def _starts_generation(event: TResponseStreamEvent) -> bool:
    """Mirror opencode's first-token events: any channel starting model output.

    Reasoning starts at its output item, before any summary text arrives. TTFT
    intentionally keeps its separate, user-visible definition.
    """
    if isinstance(event, ResponseOutputItemAddedEvent):
        item = getattr(event, "item", None)
        return getattr(item, "type", None) == "reasoning" or _is_tool_output_item(item)
    if isinstance(event, ResponseOutputItemDoneEvent):
        return _is_tool_output_item(getattr(event, "item", None))
    if not isinstance(event, _OUTPUT_DELTA_EVENT_TYPES):
        return False
    delta = getattr(event, "delta", None)
    return isinstance(delta, str) and bool(delta)


class StreamResponseTiming:
    """Observe one request's stream; never store this instance on a reusable model."""

    def __init__(
        self,
        callback: ResponseTimingCallback,
        *,
        clock: Callable[[], float],
    ) -> None:
        self._callback = callback
        self._clock = clock
        # All reported offsets share the current attempt's origin. A transport
        # retry moves this origin before the new request is created, so its
        # connection time is still included in TTFT and decode.
        self._attempt_started = clock()
        # First user-visible output (TTFT) and first output-bearing event
        # (decode origin). They differ when a reasoning item starts first.
        self._first_output: float | None = None
        self._generation_started: float | None = None

    def start_attempt(self, attempt: int = 0) -> None:
        """Move TTFT, generation and decode origins to a new transport attempt.

        Called before ``create_stream`` so TTFT still includes the new attempt's
        connection time. Attempt 0 uses the request start recorded at construction.
        """
        if attempt <= 0:
            return
        self._attempt_started = self._clock()
        self._first_output = None
        self._generation_started = None

    def observe_generation(self, event: TResponseStreamEvent) -> None:
        """Start the decode window before a buffered event reaches the SDK.

        ``retry_model_stream`` holds empty reasoning items until the first
        nonempty event. Observing them at arrival keeps the generation origin
        aligned with provider output instead of the later buffer release.
        """
        if self._generation_started is None and _starts_generation(event):
            self._generation_started = self._clock()

    def observe(self, event: TResponseStreamEvent) -> None:
        """Observe without changing or consuming the event being forwarded."""
        now = self._clock()
        if self._first_output is None and _has_observable_output(event):
            self._first_output = now
        if self._generation_started is None and _starts_generation(event):
            self._generation_started = now
        if isinstance(event, ResponseCompletedEvent):
            self._report_completion(event.response, now)

    def _report_completion(self, response: Response, now: float) -> None:
        completed = (
            getattr(response, "status", None) in (None, "completed")
            and getattr(response, "error", None) is None
            and getattr(response, "incomplete_details", None) is None
        )
        # Total reported output includes tokens generated before visible output.
        request_seconds = now - self._attempt_started if completed else None
        ttft_seconds = (
            self._first_output - self._attempt_started
            if completed and self._first_output is not None else None
        )
        # No output-bearing event means there is no measured decode interval;
        # anchor at completion so the sample has a zero decode window.
        generation_seconds = (
            self._generation_started - self._attempt_started
            if completed and self._generation_started is not None else request_seconds
        )

        # Forward identity and usage even without valid durations so the caller
        # can invalidate staged measurements using its existing admission rules.
        usage = getattr(response, "usage", None)
        self._callback(
            getattr(response, "id", None),
            getattr(usage, "output_tokens", None),
            request_seconds,
            ttft_seconds,
            generation_seconds,
        )
