"""Bounded retries for transport and transient API failures."""

from __future__ import annotations

import asyncio
import random
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

import httpx
from agents.exceptions import ModelBehaviorError
from openai import APIConnectionError, APIError, APIStatusError

from siada.foundation.logging import logger
from siada.provider.request_config import sdk_retries

_MAX_RETRIES = 2
_LIFECYCLE_EVENTS = frozenset({"response.created", "response.in_progress"})
_REASONING_EVENTS = frozenset({
    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
    "response.reasoning_text.delta", "response.reasoning_text.done",
    "response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
})
_MAX_PENDING_EVENTS = 64
_Result = TypeVar("_Result")
_TRANSIENT_API_ERRORS = frozenset({
    "server_error", "internal_server_error", "server_is_overloaded",
    "overloaded_error", "service_unavailable", "rate_limit_exceeded",
    "rate_limit_error", "timeout", "request_timeout",
})
_UPSTREAM_AUTH_ERROR = "gateway cannot authenticate upstream services."
_PREMATURE_CLOSE_MESSAGE = "connection prematurely closed during response"
# A terminal ``response.failed`` event may arrive with an empty error object.
# Retrying is safe only while the attempt is still uncommitted; replaying an
# attempt that already exposed text or tool calls would duplicate user output.
_UNSTRUCTURED_STREAM_FAILURE = "responses stream failed"
_EMPTY_LENGTH_MESSAGES = frozenset({
    "Chat Completions response terminated with finish_reason='length' "
    "but produced no assistant text, tool call, or refusal.",
    "Chat Completions stream terminated with finish_reason='length' "
    "but produced no assistant text, tool call, or refusal.",
})


class InvalidModelToolCallError(ModelBehaviorError):
    """A generated tool call cannot safely reach SDK execution."""


def _validate_tool_call_ids(items: list[Any], model_name: str | None) -> None:
    if model_name != "lpai-glm-5.3":
        return
    for item in items:
        if _field(item, "type") == "function_call":
            call_id = _field(item, "call_id")
            if not isinstance(call_id, str) or not call_id.strip():
                raise InvalidModelToolCallError(
                    "lpai-glm-5.3 returned a tool call without a non-empty call ID."
                )


def _is_kv_transfer_error(error: Exception, model_name: str | None = None) -> bool:
    """Recognize the inference backend's failed prefill/decode handoff."""
    if model_name != "lpai-glm-5.3" or not isinstance(error, APIError):
        return False
    details = api_error_details(error)
    if details.get("code") and details["code"] not in _TRANSIENT_API_ERRORS:
        return False
    if details.get("type") and details["type"] not in _TRANSIENT_API_ERRORS:
        return False
    body = getattr(error, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    message = body.get("message") if isinstance(body, dict) else body
    if not isinstance(message, str):
        message = error.message
    message = message.strip().casefold()
    return (
        message.startswith("decode transfer failed")
        and "kvtransfererror" in message
        and "failed to get kvcache from prefill instance" in message
    )


class MissingFinalResponseError(ModelBehaviorError):
    """A model stream reached EOF without a terminal response event."""

    def __init__(
        self,
        *,
        model: str | None,
        response_id: str | None,
        last_event: str | None,
        output_exposed: bool,
    ) -> None:
        super().__init__("Model response stream ended without a final response.")
        self.model = model
        self.response_id = response_id
        self.last_event = last_event
        self.output_exposed = output_exposed


def api_error_details(error: Exception) -> dict[str, Any]:
    """Extract bounded diagnostic fields without logging requests or full bodies."""
    body = getattr(error, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    details: dict[str, Any] = {"exception": type(error).__name__}
    for key in ("message", "code", "type", "param"):
        value = body.get(key) if isinstance(body, dict) else None
        if value is None and not (
            key == "message" and isinstance(error, APIError) and body is not None
        ):
            value = getattr(error, key, None)
        if isinstance(value, (str, int, float, bool)):
            details[key] = value[:512] if isinstance(value, str) else value
    details.setdefault(
        "message",
        "API error without a structured message"
        if isinstance(error, APIError) and body is not None else str(error)[:512],
    )
    response = getattr(error, "response", None)
    request = getattr(error, "request", None) if isinstance(error, APIError) else None
    details["status_code"] = getattr(error, "status_code", None)
    details["request_id"] = (
        getattr(error, "request_id", None)
        or (response.headers.get("x-request-id") if response is not None else None)
    )
    details["trace_id"] = (
        request.headers.get("siada-trace-id") or request.headers.get("uuid")
        if request is not None else None
    )
    if isinstance(error, MissingFinalResponseError):
        details.update(
            response_id=error.response_id,
            last_event=error.last_event,
            output_exposed=error.output_exposed,
        )
    return details


def is_retryable_model_error(error: Exception, model_name: str | None = None) -> bool:
    """Retry transient API failures as well as typed transport failures."""
    if isinstance(error, MissingFinalResponseError):
        return not error.output_exposed
    if isinstance(error, InvalidModelToolCallError):
        return True
    if (
        model_name == "lpai-glm-5.3"
        and isinstance(error, ModelBehaviorError)
        and str(error) in _EMPTY_LENGTH_MESSAGES
    ):
        return True
    from siada.provider.gemini.errors import GeminiRequestError

    if isinstance(error, GeminiRequestError):
        return error.retryable
    anthropic = sys.modules.get("anthropic")
    if anthropic is not None:
        if isinstance(error, anthropic.APIConnectionError):
            return True
        if isinstance(error, anthropic.APIStatusError):
            return error.status_code in {408, 409, 429} or error.status_code >= 500
    if is_retryable_transport_error(error):
        return True
    if isinstance(error, APIError):
        # This specific gateway failure concerns upstream credentials and can
        # arrive as an authentication error, including an HTTP 401 response.
        body = getattr(error, "body", None)
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            body = body["error"]
        message = body.get("message") if isinstance(body, dict) else body
        if not isinstance(message, str):
            message = error.message
        if message.strip().casefold().startswith(_UPSTREAM_AUTH_ERROR):
            return True
    if isinstance(error, APIStatusError):
        return error.status_code in {403, 408, 409, 429} or error.status_code >= 500
    if not isinstance(error, APIError):
        return False
    if _is_kv_transfer_error(error, model_name):
        return True
    details = api_error_details(error)
    code = details.get("code")
    error_type = details.get("type")
    # Explicit codes take precedence, so quota/parameter errors cannot be
    # retried merely because a gateway also labels them as server errors.
    if code:
        return code in _TRANSIENT_API_ERRORS
    if error_type:
        return error_type in _TRANSIENT_API_ERRORS
    return str(error).strip().casefold() in {
        "unknown stream error", _UNSTRUCTURED_STREAM_FAILURE,
    }


def is_retryable_transport_error(error: Exception) -> bool:
    """Recognize transport failures, including API-reported stream disconnects."""
    if isinstance(error, (
        TimeoutError, APIConnectionError, httpx.TimeoutException,
        httpx.NetworkError, httpx.RemoteProtocolError,
    )):
        return True
    # OpenAI 3 uses httpx2, whose exceptions do not inherit from httpx.
    # A raised httpx2 exception implies the optional module is already loaded.
    httpx2 = sys.modules.get("httpx2")
    if httpx2 is not None and isinstance(error, (
        httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError,
    )):
        return True
    if isinstance(error, APIError) and not isinstance(error, APIStatusError):
        # Gateways can report a disconnected HTTP 200 SSE stream as an APIError.
        # Keep explicit quota/parameter codes and HTTP status handling intact.
        details = api_error_details(error)
        code = details.get("code")
        error_type = details.get("type")
        if code == "stream_error":
            return True
        if code and code not in _TRANSIENT_API_ERRORS:
            return False
        if not code and error_type:
            if error_type == "stream_error":
                return True
            if error_type not in _TRANSIENT_API_ERRORS:
                return False
        body = getattr(error, "body", None)
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            body = body["error"]
        message = body.get("message") if isinstance(body, dict) else body
        if not isinstance(message, str):
            message = error.message
        return message.strip().casefold() == _PREMATURE_CLOSE_MESSAGE
    return False


async def _backoff(
    retry_index: int, error: Exception, model_name: str | None = None,
) -> None:
    # A failed inference worker needs time to recover; stagger concurrent
    # agents rather than immediately hitting the same prefill instance.
    base = 5 if _is_kv_transfer_error(error, model_name) else 1
    delay = base * 2**retry_index + random.uniform(0, base)
    logger.warning(
        "Model request retry %s/%s after %s; delay=%.2fs; details=%r",
        retry_index + 1, _MAX_RETRIES, type(error).__name__, delay,
        api_error_details(error),
    )
    await asyncio.sleep(delay)


async def retry_model_call(
    call: Callable[..., Awaitable[_Result]],
    *,
    model_name: str | None = None,
    **kwargs: Any,
) -> _Result:
    """Retry only the provider call; admission and input processing stay outside."""
    max_retries = _MAX_RETRIES if sdk_retries() is None else 0
    for attempt in range(max_retries + 1):
        try:
            response = await call(**kwargs)
            _validate_tool_call_ids(_field(response, "output") or [], model_name)
            return response
        except Exception as error:
            if attempt == max_retries or not is_retryable_model_error(error, model_name):
                raise
            await _backoff(attempt, error, model_name)
    raise AssertionError("Unreachable retry state")


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _is_empty_stream_start(event: Any) -> bool:
    """Buffer only known empty scaffolding; tool and unknown events commit."""
    event_type = _field(event, "type")
    if event_type in _LIFECYCLE_EVENTS:
        return True
    if event_type == "response.output_item.added":
        item = _field(event, "item")
        if _field(item, "type") == "message":
            return (
                _field(item, "role") == "assistant"
                and _field(item, "status") == "in_progress"
                and _field(item, "content") == []
            )
        if _field(item, "type") == "reasoning":
            return (
                _field(item, "summary") == []
                and _field(item, "content") in (None, [])
                and not _field(item, "encrypted_content")
            )
    if event_type == "response.content_part.added":
        part = _field(event, "part")
        return (
            _field(part, "type") == "output_text"
            and _field(part, "text") == ""
            and _field(part, "annotations") == []
        )
    if event_type == "response.reasoning_summary_part.added":
        part = _field(event, "part")
        return _field(part, "type") == "summary_text" and _field(part, "text") == ""
    return False


def is_replay_safe_stream_event(event: Any) -> bool:
    """Allow retries after thinking, but never after answer or tool output.

    Reasoning remains visible while streaming and may repeat across attempts.
    Each new provider iterator owns fresh response assembly state.
    """
    event_type = _field(event, "type")
    if event_type in _REASONING_EVENTS:
        return True
    if event_type in {"response.output_item.added", "response.output_item.done"}:
        if _field(_field(event, "item"), "type") == "reasoning":
            return True
    if event_type in {"response.content_part.added", "response.content_part.done"}:
        if _field(_field(event, "part"), "type") == "reasoning_text":
            return True
    return _is_empty_stream_start(event)


async def retry_model_stream(
    create_stream: Callable[[], AsyncIterator[_Result]],
    *,
    model_name: str | None = None,
    on_attempt_start: Callable[[int], None] | None = None,
    on_buffered_event: Callable[[_Result], None] | None = None,
) -> AsyncIterator[_Result]:
    """Retry creation/iteration until answer, tool, or unknown events are exposed.

    Buffer empty start events until the first nonempty event or the buffer limit.
    Thinking streams immediately without committing the attempt; a later retry
    emits its own lifecycle events and may display new thinking.
    Hold completed reasoning items until commitment so Runner's empty-output
    fallback cannot persist items belonging to a failed attempt.

    ``on_attempt_start`` runs before each provider attempt so request-local
    timing can move TTFT, generation and decode origins to the new attempt start.
    ``on_buffered_event`` observes an empty start event before it is held, so a
    reasoning item can start the decode window when it arrives rather than when
    the first nonempty event releases the buffer.
    """
    max_retries = _MAX_RETRIES if sdk_retries() is None else 0
    for attempt in range(max_retries + 1):
        if on_attempt_start is not None:
            on_attempt_start(attempt)
        stream = None
        pending: list[_Result] = []
        pending_reasoning_items: list[_Result] = []
        committed = False
        prefix_exposed = False
        terminal_seen = False
        response_id = None
        last_event = None
        retry_error: Exception | None = None
        try:
            stream = create_stream()
            async for event in stream:
                event_type = (
                    event.get("type") if isinstance(event, dict)
                    else getattr(event, "type", None)
                )
                last_event = event_type
                response = (
                    event.get("response") if isinstance(event, dict)
                    else getattr(event, "response", None)
                )
                response_id = (
                    response.get("id") if isinstance(response, dict)
                    else getattr(response, "id", None)
                ) or response_id
                # Validate before exposing a tool event: SDK execution happens
                # downstream, beyond this retry boundary. Never invent IDs or
                # replay an attempt that has already exposed another tool.
                if event_type in {"response.output_item.added", "response.output_item.done"}:
                    _validate_tool_call_ids([_field(event, "item")], model_name)
                elif event_type == "response.completed":
                    _validate_tool_call_ids(_field(response, "output") or [], model_name)
                # Explicit failures retain their own SDK error handling.
                if event_type in {"response.completed", "response.incomplete", "response.failed"}:
                    terminal_seen = True
                if (
                    not committed
                    and event_type == "response.output_item.done"
                    and _field(_field(event, "item"), "type") == "reasoning"
                ):
                    pending_reasoning_items.append(event)
                    continue
                if (
                    not prefix_exposed
                    and len(pending) < _MAX_PENDING_EVENTS
                    and _is_empty_stream_start(event)
                ):
                    if on_buffered_event is not None:
                        on_buffered_event(event)
                    pending.append(event)
                    continue
                committed = committed or not is_replay_safe_stream_event(event)
                prefix_exposed = True
                for lifecycle_event in pending:
                    yield lifecycle_event
                pending.clear()
                if committed:
                    for reasoning_item in pending_reasoning_items:
                        yield reasoning_item
                    pending_reasoning_items.clear()
                yield event
            if not terminal_seen:
                logger.error(
                    "Model stream ended without a final response: model=%s "
                    "response_id=%s last_event=%s output_exposed=%s",
                    model_name, response_id, last_event, committed,
                )
                raise MissingFinalResponseError(
                    model=model_name, response_id=response_id,
                    last_event=last_event, output_exposed=committed,
                )
            return
        except Exception as error:
            if committed or attempt == max_retries or not is_retryable_model_error(error, model_name):
                raise
            retry_error = error
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()
            else:
                # A factory that raises before its first yield leaves a
                # synchronous generator; awaiting its close() would replace
                # the original provider error with a TypeError.
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
        # Close the failed stream before waiting or opening another request.
        assert retry_error is not None
        await _backoff(attempt, retry_error, model_name)
