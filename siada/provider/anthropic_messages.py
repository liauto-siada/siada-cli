"""Anthropic Messages integration for the Agents SDK model interface."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager
from itertools import count
from typing import Any
from uuid import uuid4

from agents import Model, ModelResponse
from agents.exceptions import ModelBehaviorError, UserError
from agents.models.chatcmpl_converter import Converter
from agents.usage import Usage
from anthropic import APIStatusError, AsyncAnthropic
from anthropic._streaming import ServerSentEvent
from anthropic.types import Message
from openai.types import responses as events
from openai.types.responses.response import IncompleteDetails
from openai.types.responses.response_usage import ResponseUsage

from siada.foundation.constants import LLM_API_POST_TIMEOUT
from siada.foundation.log_category import LogCategory
from siada.foundation.logging import logger
from siada.models.model_base_config import is_claude_4_6_or_newer
from siada.provider.reasoning_replay import should_replay_reasoning_content
from siada.provider.request_config import (
    resolve_default_extra_headers,
    sdk_retries,
)
from siada.provider.retry import MissingFinalResponseError


_CLAUDE_FAMILY_VERSION_PATTERN = re.compile(
    r"claude-(?:(\d+)(?:[.-](\d))?-)?([a-z]+)(?:-(\d+)(?:[.-](\d))?)?",
    re.IGNORECASE,
)

# Responses has no pause/context-window equivalent for incomplete_details.reason.
# Keeping the native stop reason in the non-streaming error still preserves it there.
_INCOMPLETE_STOP_REASONS = {
    "max_tokens": "max_output_tokens",
    "refusal": "content_filter",
    "pause_turn": None,
    "model_context_window_exceeded": None,
}


def _claude_family_version(model: str) -> tuple[str, tuple[int, int]] | None:
    """Read family-first and version-first Claude IDs, including provider prefixes."""
    match = _CLAUDE_FAMILY_VERSION_PATTERN.search(model)
    if not match:
        return None
    leading_major, leading_minor, family, trailing_major, trailing_minor = match.groups()
    major = trailing_major or leading_major
    if major is None:
        return None
    minor = trailing_minor or leading_minor or "0"
    return family.lower(), (int(major), int(minor))


def _disabled_thinking_mode(model: str) -> str:
    parsed = _claude_family_version(model)
    if parsed is None:
        return "disabled"
    family, version = parsed
    if family in {"fable", "mythos"} and version >= (5, 0):
        return "adaptive"
    if family == "opus" and version >= (5, 5):
        return "adaptive"
    if family == "sonnet" and version >= (5, 5):
        return "between_tools"
    return "disabled"


def _forced_tool_use_unsupported(model: str) -> bool:
    parsed = _claude_family_version(model)
    if parsed is None:
        return False
    family, version = parsed
    return (
        family in {"fable", "mythos"} and version >= (5, 1)
        or family in {"opus", "sonnet"} and version >= (5, 5)
    )


def _incomplete_error(message) -> ModelBehaviorError:
    reason = message.stop_reason
    text = f"Anthropic response terminated with stop_reason={reason!r}."
    details = getattr(message, "stop_details", None)
    category = getattr(details, "category", None)
    explanation = getattr(details, "explanation", None)
    if category:
        text += f" Category: {category}."
    if explanation:
        text += f" {explanation}"
    return ModelBehaviorError(text)


def _log_incomplete_response(message: Message, model: str, max_tokens: int, *, stream: bool) -> None:
    if message.stop_reason in _INCOMPLETE_STOP_REASONS:
        logger.warning(
            "[ANTHROPIC-STOP] model=%s response_id=%s stream=%s stop_reason=%s output_tokens=%s max_tokens=%s",
            model, message.id, stream, message.stop_reason, message.usage.output_tokens, max_tokens,
            extra={"log_category": LogCategory.FILE_ONLY},
        )


def _log_diagnostics(stage: str, diagnostic_id: str, **fields: Any) -> None:
    logger.info(
        "[ANTHROPIC-USAGE][%s] %s", stage,
        json.dumps({"diagnostic_id": diagnostic_id, **fields}, separators=(",", ":")),
        extra={"log_category": LogCategory.FILE_ONLY},
    )


def _request_diagnostics(content: bytes) -> dict[str, int | str | None]:
    body = json.loads(content)
    if not isinstance(body, dict):
        raise TypeError("Anthropic request body must be an object")
    fields: dict[str, int | str | None] = {"body_bytes": len(content)}
    for key in ("system", "messages", "tools"):
        fields[f"{key}_bytes"] = (
            len(json.dumps(body[key], ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if key in body else 0
        )
    for key in ("messages", "tools"):
        fields[f"{key}_count"] = len(body[key]) if isinstance(body.get(key), list) else 0
    thinking = body.get("thinking")
    output = body.get("output_config")
    for field, source, key, allowed in (
        ("thinking_type", thinking, "type", ("adaptive", "enabled", "disabled", "between_tools")),
        ("thinking_display", thinking, "display", ("summarized", "omitted")),
        ("effort", output, "effort", ("low", "medium", "high", "xhigh", "max")),
    ):
        value = source.get(key) if isinstance(source, dict) else None
        fields[field] = value if isinstance(value, str) and value in allowed else None
    return fields


async def _log_stream_request(stream: Any, diagnostic_id: str) -> None:
    try:
        fields = await asyncio.to_thread(_request_diagnostics, stream.response.request.content)
    except Exception as error:
        _log_diagnostics("request", diagnostic_id, error_type=type(error).__name__)
    else:
        _log_diagnostics("request", diagnostic_id, **fields)


def _usage_counts(usage: Any) -> dict[str, int | None]:
    fields = usage if isinstance(usage, dict) else {}
    output_details = fields.get("output_tokens_details")
    counts = {
        key: fields.get(key) for key in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens",
        )
    }
    counts["thinking_tokens"] = output_details.get("thinking_tokens") if isinstance(output_details, dict) else None
    return {key: value if type(value) is int and value >= 0 else None for key, value in counts.items()}


def _record_wire_thinking(counts: dict[str, int], event_type: str, payload: dict[str, Any]) -> None:
    if event_type == "content_block_start":
        block = payload.get("content_block")
        if not isinstance(block, dict):
            return
        block_type = block.get("type")
        if block_type == "thinking":
            counts["thinking_blocks"] += 1
        else:
            if block_type == "redacted_thinking":
                counts["redacted_thinking_blocks"] += 1
            return
    elif event_type == "content_block_delta":
        block = payload.get("delta")
        if not isinstance(block, dict) or block.get("type") != "thinking_delta":
            return
    else:
        return
    text = block.get("thinking")
    if isinstance(text, str):
        counts["summary_chars"] += len(text)


def _accept_data_only_sse(stream: Any, diagnostic_id: str | None = None) -> dict[str, int] | None:
    """Recover Anthropic event names for gateways that emit only SSE data fields."""
    raw_stream = getattr(stream, "_raw_stream", None)
    iter_events = getattr(raw_stream, "_iter_events", None)
    if not callable(iter_events):
        return None
    thinking_counts = (
        {"thinking_blocks": 0, "redacted_thinking_blocks": 0, "summary_chars": 0} if diagnostic_id else None
    )

    async def normalized_events():
        async for event in iter_events():
            data_only = event.event is None
            if data_only or (diagnostic_id and event.event in {
                "message_start", "message_delta", "content_block_start", "content_block_delta",
            }):
                try:
                    payload = event.json()
                except ValueError:
                    payload = None
                event_type = payload.get("type") if data_only and isinstance(payload, dict) else event.event
                if diagnostic_id and isinstance(payload, dict):
                    if event_type in ("message_start", "message_delta"):
                        source = payload.get("message") if event_type == "message_start" else payload
                        usage = source.get("usage") if isinstance(source, dict) else None
                        _log_diagnostics(
                            "wire", diagnostic_id, event=event_type, data_only=data_only, usage=_usage_counts(usage),
                        )
                    elif thinking_counts is not None and event_type in ("content_block_start", "content_block_delta"):
                        _record_wire_thinking(thinking_counts, event_type, payload)
                if data_only and isinstance(event_type, str) and event_type:
                    # anthropic 0.125 filters frames on SSE event, not data.type.
                    # Preserve the payload and supply only the missing event name.
                    event = ServerSentEvent(
                        event=event_type,
                        data=event.data,
                        id=event.id,
                        retry=event.retry,
                    )
            yield event

    raw_stream._iter_events = normalized_events
    return thinking_counts


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks = []
    for part in content or []:
        if part["type"] in {"text", "input_text", "output_text"}:
            if part["text"]:
                blocks.append({"type": "text", "text": part["text"]})
        elif part["type"] in {"thinking", "redacted_thinking"}:
            blocks.append(part)
        elif part["type"] in {"input_image", "image_url"}:
            url = part["image_url"]
            if isinstance(url, dict):
                url = url["url"]
            if url.startswith("data:"):
                header, data = url.split(",", 1)
                if not header.endswith(";base64"):
                    raise UserError("Anthropic expects base64-encoded inline images.")
                source = {"type": "base64", "media_type": header[5:-7], "data": data}
            else:
                source = {"type": "url", "url": url}
            blocks.append({"type": "image", "source": source})
        else:
            raise UserError(f"Unsupported Anthropic content type {part['type']!r}")
    return blocks


def _message_parts(model, items):
    # Convert one item at a time. Chat Completions groups text separately from
    # tool_calls, which would reorder a signed, interleaved assistant turn.
    for item in ([{"role": "user", "content": items}] if isinstance(items, str) else items):
        if item.get("type") == "reasoning":
            if blocks := _thinking_blocks(item, model):
                yield "assistant", blocks
            continue
        for message in Converter.items_to_messages(
            [item], model=model, preserve_tool_output_all_content=True,
            should_replay_reasoning_content=should_replay_reasoning_content,
        ):
            role = message["role"]
            blocks = _blocks(message.get("content"))
            if role == "tool":
                blocks = [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": blocks}]
                role = "user"
            elif role == "assistant":
                for call in message.get("tool_calls", []):
                    function = call["function"]
                    blocks.append({"type": "tool_use", "id": call["id"], "name": function["name"],
                                   "input": json.loads(function["arguments"])})
            yield role, blocks


def _history(model, instructions, items):
    system = _blocks(instructions)
    messages = []
    for role, blocks in _message_parts(model, items):
        if role in {"system", "developer"}:
            system.extend(blocks)
        elif blocks:
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"].extend(blocks)
            else:
                messages.append({"role": role, "content": list(blocks)})
    return system, messages


def _thinking_blocks(item: dict, model: str) -> list[dict]:
    """Recover native blocks or the text/signature pairs in legacy history."""
    data = item.get("provider_data") or {}
    if not isinstance(data, dict):
        return []
    # Older SDK records can carry native blocks without an origin model.
    if data.get("model") != model and any(key != "thinking_blocks" for key in data):
        return []
    if "thinking_blocks" in data:
        blocks = data["thinking_blocks"]
        if not isinstance(blocks, list) or not all(
            isinstance(block, dict) and (
                (block.get("type") == "thinking" and isinstance(block.get("thinking"), str) and block.get("signature"))
                or (block.get("type") == "redacted_thinking" and block.get("data"))
            ) for block in blocks
        ):
            return []
        return blocks
    encoded = item.get("encrypted_content")
    if not isinstance(encoded, str):
        return []
    signatures = encoded.split("\n")
    texts = [part["text"] for part in item.get("content") or []
             if isinstance(part, dict) and part.get("type") == "reasoning_text" and isinstance(part.get("text"), str)]
    if len(texts) != len(signatures) or not all(signatures):
        return []
    return [{"type": "thinking", "thinking": text, "signature": signature}
            for text, signature in zip(texts, signatures)]


def _request(
    model, instructions, items, settings, tools, schema, handoffs, *, cache_prompt_prefix: bool = False,
):
    system, messages = _history(model, instructions, items)
    extra_args = settings.extra_args or {}
    params = dict(extra_args)
    params.update(model=model.removeprefix("anthropic/"), messages=messages,
                  max_tokens=settings.max_tokens if settings.max_tokens is not None else 8_192)
    if system:
        params["system"] = system
    for key in ("temperature", "top_p", "extra_headers", "extra_body", "extra_query", "timeout"):
        value = getattr(settings, key, None)
        if value is not None:
            params[key] = value
    output_config = dict(params.get("output_config") or {})
    effort = settings.reasoning.effort if settings.reasoning else None
    if effort and "thinking" not in params and is_claude_4_6_or_newer(model):
        params["thinking"] = (
            {"type": "disabled"} if effort == "none"
            else {"type": "adaptive", "display": "summarized"}
        )
    if effort and effort != "none" and params.get("thinking", {}).get("type") == "adaptive":
        output_config.setdefault("effort", effort)
    thinking = params.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "disabled":
        mode = _disabled_thinking_mode(model)
        if mode == "adaptive":
            # These models always think. Degrade an off request to the least
            # expensive adaptive mode instead of emitting a guaranteed 400.
            params["thinking"] = {"type": "adaptive"}
            output_config["effort"] = "low"
        elif mode == "between_tools":
            # Sonnet 5.5 only accepts up-front thinking off at high or below.
            params["thinking"] = {"type": "between_tools"}
            if output_config.get("effort") in {"xhigh", "max"}:
                output_config["effort"] = "high"
    if schema and not schema.is_plain_text():
        output_config["format"] = {"type": "json_schema", "schema": schema.json_schema()}
    if output_config:
        params["output_config"] = output_config
    functions = [Converter.tool_to_openai(tool)["function"] for tool in tools]
    functions.extend(Converter.convert_handoff_tool(h)["function"] for h in handoffs)
    if functions:
        params["tools"] = [{"name": f["name"], "description": f.get("description", ""),
                            "input_schema": f["parameters"]} for f in functions]
        choice = settings.tool_choice or "auto"
        if choice in ("auto", "required", "none"):
            choice = {"type": "any" if choice == "required" else choice}
        elif isinstance(choice, str):
            choice = {"type": "tool", "name": choice}
        else:
            raise UserError("Unsupported Anthropic tool choice")
        if _forced_tool_use_unsupported(model) and choice["type"] in {"any", "tool"}:
            # Forced tool use is model-dependent. Use auto without injecting
            # prompt text or enabling additional schema validation on gateways.
            choice = {"type": "auto"}
        if settings.parallel_tool_calls is False and choice["type"] != "none":
            choice["disable_parallel_tool_use"] = True
        params["tool_choice"] = choice

    if cache_prompt_prefix:
        extra_body = params.get("extra_body") or {}
        cache_fields = {"cache_control", "system", "tools", "messages"}
        if cache_fields.isdisjoint(extra_args) and cache_fields.isdisjoint(extra_body):
            prefix = system or (params["tools"] if functions else [])
            if prefix:
                prefix[-1]["cache_control"] = {"type": "ephemeral"}
            last_cacheable_block = next((
                block
                for message in reversed(messages)
                for block in reversed(message["content"])
                if block["type"] in {"text", "image", "tool_use", "tool_result"}
            ), None)
            if last_cacheable_block is not None:
                last_cacheable_block["cache_control"] = {"type": "ephemeral"}
    return params


def _output(block, item_id, model):
    if block.type == "text":
        return events.ResponseOutputMessage(
            type="message", id=item_id, role="assistant", status="completed",
            content=[events.ResponseOutputText(type="output_text", text=block.text, annotations=[])],
        )
    if block.type == "tool_use":
        return events.ResponseFunctionToolCall(
            type="function_call", id=item_id, status="completed", call_id=block.id,
            name=block.name, arguments=json.dumps(block.input, ensure_ascii=False),
        )
    if block.type in {"thinking", "redacted_thinking"}:
        return events.ResponseReasoningItem(
            type="reasoning", id=item_id, status="completed",
            summary=[{"type": "summary_text", "text": getattr(block, "thinking", "")}],
            provider_data={"model": model, "thinking_blocks": [block.model_dump(exclude_none=True)]},
        )
    raise ModelBehaviorError(f"Unsupported Anthropic response block {block.type!r}")


def _result(message, model, settings, *, allow_incomplete=False):
    if message.stop_reason != "tool_use" and any(b.type == "tool_use" for b in message.content):
        raise ModelBehaviorError("Anthropic returned an incomplete tool call.")
    if not allow_incomplete and message.stop_reason in _INCOMPLETE_STOP_REASONS:
        raise _incomplete_error(message)
    raw = message.usage
    cached = raw.cache_read_input_tokens or 0
    written = raw.cache_creation_input_tokens or 0
    output_details = getattr(raw, "output_tokens_details", None)
    reasoning_tokens = getattr(output_details, "thinking_tokens", 0) or 0
    usage = ResponseUsage(
        input_tokens=raw.input_tokens, output_tokens=raw.output_tokens,
        total_tokens=raw.input_tokens + cached + written + raw.output_tokens,
        input_tokens_details={"cached_tokens": cached, "cache_write_tokens": written},
        output_tokens_details={"reasoning_tokens": reasoning_tokens},
    )
    return ModelResponse(
        output=[_output(block, f"{message.id}_{i}", model) for i, block in enumerate(message.content)],
        usage=Usage(requests=1, **usage.model_dump()), response_id=message.id,
        raw_usage=raw.model_dump(exclude_none=True) if settings.preserve_raw_usage else None,
    ), usage


class AnthropicMessagesModel(Model):
    """Keep the model identity stable for history replay and own each request's client."""

    request_protocol = "anthropic"

    def __init__(
        self,
        model: str,
        base_url: str | None,
        api_key: str | None,
        *,
        cache_prompt_prefix: bool = False,
        use_default_provider_headers: bool = True,
    ):
        self.model = model
        self._raw_base_url = base_url
        self._base_url = base_url.rstrip("/").removesuffix("/v1/messages").removesuffix("/v1") if base_url else None
        self._api_key = api_key
        self._cache_prompt_prefix = cache_prompt_prefix
        self._use_default_provider_headers = use_default_provider_headers

    def _params(self, system_instructions, input, model_settings, tools, output_schema, handoffs,
                previous_response_id=None, conversation_id=None, prompt=None):
        if previous_response_id or conversation_id or prompt:
            raise UserError("Anthropic Messages requires client-managed history.")
        return _request(
            self.model, system_instructions, input, model_settings, tools, output_schema, handoffs,
            cache_prompt_prefix=self._cache_prompt_prefix,
        )

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, **kwargs):
        params = self._params(system_instructions, input, model_settings, tools, output_schema, handoffs, **kwargs)
        async with self._send(params, stream=False) as message:
            _log_incomplete_response(message, self.model, params["max_tokens"], stream=False)
            result, _ = _result(message, self.model, model_settings)
        return result

    def _effective_endpoint_base_url(self) -> str | None:
        if self._raw_base_url:
            return self._raw_base_url
        return os.getenv("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"

    async def _client(self, params):
        default_headers = None
        if self._use_default_provider_headers:
            default_headers = resolve_default_extra_headers(self._effective_endpoint_base_url()) or None
        return AsyncAnthropic(api_key=self._api_key, base_url=self._base_url,
                              timeout=LLM_API_POST_TIMEOUT,
                              default_headers=default_headers,
                              max_retries=sdk_retries(params.pop("num_retries", 0)))

    async def _refresh_auth(self, status):
        return False

    @asynccontextmanager
    async def _send(self, params, *, stream):
        for attempt in range(2):
            async with AsyncExitStack() as stack:
                request = params.copy()
                client = await stack.enter_async_context(await self._client(request))
                try:
                    if stream:
                        result = await stack.enter_async_context(client.messages.stream(**request))
                    else:
                        result = await client.messages.create(**request)
                except APIStatusError as error:
                    if attempt == 0 and await self._refresh_auth(error.status_code):
                        continue
                    raise
                yield result
                return

    async def stream_response(self, system_instructions, input, model_settings, tools, output_schema,
                              handoffs, tracing, **kwargs):
        params = self._params(system_instructions, input, model_settings, tools, output_schema, handoffs, **kwargs)
        sequence = count()
        exposed = False
        response = None
        ended = False
        last_event = None
        tool_fragments = {}
        diagnostic_id = (
            uuid4().hex if os.getenv("SIADA_ANTHROPIC_USAGE_DIAGNOSTICS", "").lower() in {"1", "true", "yes"}
            else None
        )
        async with self._send(params, stream=True) as stream:
            if diagnostic_id:
                await _log_stream_request(stream, diagnostic_id)
            wire_thinking = _accept_data_only_sse(stream, diagnostic_id)
            async for event in stream:
                last_event = event.type
                if event.type == "message_start":
                    response = events.Response(
                        id=event.message.id, model=event.message.model, object="response", created_at=time.time(),
                        status="in_progress", output=[], tools=[], tool_choice="auto",
                        parallel_tool_calls=model_settings.parallel_tool_calls is not False,
                    )
                    yield events.ResponseCreatedEvent(type="response.created", response=response, sequence_number=next(sequence))
                elif event.type == "content_block_start":
                    item = _output(event.content_block, f"{response.id}_{event.index}", self.model)
                    update = {"status": "in_progress"}
                    if item.type == "function_call":
                        update["arguments"] = ""
                        exposed = True
                    yield events.ResponseOutputItemAddedEvent(
                        type="response.output_item.added", item=item.model_copy(update=update),
                        output_index=event.index, sequence_number=next(sequence),
                    )
                    if item.type == "message":
                        yield events.ResponseContentPartAddedEvent(
                            type="response.content_part.added", content_index=0, output_index=event.index,
                            item_id=item.id, part=item.content[0], sequence_number=next(sequence),
                        )
                    elif item.type == "reasoning" and item.summary[0].text:
                        yield events.ResponseReasoningSummaryTextDeltaEvent(
                            type="response.reasoning_summary_text.delta", item_id=item.id,
                            output_index=event.index, summary_index=0, delta=item.summary[0].text,
                            sequence_number=next(sequence),
                        )
                elif event.type == "content_block_delta":
                    delta = event.delta
                    fields = {"item_id": f"{response.id}_{event.index}", "output_index": event.index}
                    if delta.type == "text_delta":
                        exposed |= bool(delta.text)
                        yield events.ResponseTextDeltaEvent(type="response.output_text.delta", **fields,
                            content_index=0, delta=delta.text, logprobs=[], sequence_number=next(sequence))
                    elif delta.type == "thinking_delta" and delta.thinking:
                        yield events.ResponseReasoningSummaryTextDeltaEvent(type="response.reasoning_summary_text.delta",
                            **fields, summary_index=0, delta=delta.thinking, sequence_number=next(sequence))
                    elif delta.type == "input_json_delta":
                        tool_fragments.setdefault(event.index, []).append(delta.partial_json)
                        yield events.ResponseFunctionCallArgumentsDeltaEvent(type="response.function_call_arguments.delta",
                            **fields, delta=delta.partial_json, sequence_number=next(sequence))
                elif event.type == "message_delta":
                    # Some gateways omit message_stop after the terminal delta.
                    # The SDK has already folded this event into the final message.
                    if getattr(event.delta, "stop_reason", None) is not None:
                        ended = True
                elif event.type == "message_stop":
                    ended = True
            http_response = getattr(stream, "response", None)
            http_headers = getattr(http_response, "headers", {})
            if not ended or response is None:
                logger.error(
                    "Anthropic stream has no terminal response: last_event=%s response_started=%s "
                    "status=%s content_type=%s",
                    last_event, response is not None,
                    getattr(http_response, "status_code", None), http_headers.get("content-type"),
                )
                raise MissingFinalResponseError(model=self.model, response_id=getattr(response, "id", None),
                                                last_event=last_event, output_exposed=exposed)
            message = await stream.get_final_message()
            if message.stop_reason is None:
                raise MissingFinalResponseError(model=self.model, response_id=message.id,
                                                last_event=last_event, output_exposed=exposed)
            _log_incomplete_response(message, self.model, params["max_tokens"], stream=True)
            for index, fragments in tool_fragments.items():
                try:
                    arguments = json.loads("".join(fragments))
                except ValueError as error:
                    raise ModelBehaviorError("Invalid JSON in Anthropic tool arguments.") from error
                if not isinstance(arguments, dict) or arguments != message.content[index].input:
                    raise ModelBehaviorError("Invalid Anthropic tool input object.")
        result, usage = _result(message, self.model, model_settings, allow_incomplete=True)
        if diagnostic_id:
            _log_diagnostics(
                "final", diagnostic_id, response_id=message.id, sdk_usage=_usage_counts(message.usage.model_dump()),
                stop_reason=message.stop_reason,
                wire_thinking=wire_thinking,
                sdk_summary_chars=sum(len(block.thinking) for block in message.content if block.type == "thinking"),
                normalized_input_tokens=usage.input_tokens, normalized_output_tokens=usage.output_tokens,
                normalized_total_tokens=usage.total_tokens,
            )
        for index, item in enumerate(result.output):
            fields = {"item_id": item.id, "output_index": index}
            if item.type == "function_call":
                yield events.ResponseFunctionCallArgumentsDoneEvent(
                    type="response.function_call_arguments.done", **fields, arguments=item.arguments,
                    name=item.name, sequence_number=next(sequence),
                )
            elif item.type == "message":
                yield events.ResponseTextDoneEvent(type="response.output_text.done", **fields, content_index=0,
                    text=item.content[0].text, logprobs=[], sequence_number=next(sequence))
                yield events.ResponseContentPartDoneEvent(type="response.content_part.done", **fields, content_index=0,
                    part=item.content[0], sequence_number=next(sequence))
            yield events.ResponseOutputItemDoneEvent(type="response.output_item.done", item=item,
                                                     output_index=index, sequence_number=next(sequence))
        terminal_status = "incomplete" if message.stop_reason in _INCOMPLETE_STOP_REASONS else "completed"
        final = response.model_copy(update={
            "output": result.output, "status": terminal_status, "usage": usage,
            "incomplete_details": (
                IncompleteDetails(reason=_INCOMPLETE_STOP_REASONS[message.stop_reason])
                if terminal_status == "incomplete" else None
            ),
        })
        if result.raw_usage:
            final.raw_usage = result.raw_usage
        if terminal_status == "incomplete":
            yield events.ResponseIncompleteEvent(
                type="response.incomplete", response=final, sequence_number=next(sequence),
            )
        else:
            yield events.ResponseCompletedEvent(
                type="response.completed", response=final, sequence_number=next(sequence),
            )
