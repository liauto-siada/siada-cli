"""Shared compatibility helpers for OpenAI Chat Completions models."""

from __future__ import annotations

from functools import wraps
from inspect import signature
from typing import Any

from agents.models.chatcmpl_converter import Converter
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import AsyncOpenAI

from siada.provider.request_config import sdk_retries


def _install_tool_output_image_adapter() -> None:
    """Preserve tool-result images for every model, installing once across reloads."""
    current_converter = Converter.items_to_messages
    if getattr(current_converter, "_siada_tool_output_image_adapter", False):
        return

    original_converter = current_converter.__func__
    converter_signature = signature(original_converter)

    @wraps(original_converter)
    def items_to_messages(cls: type[Converter], *args: Any, **kwargs: Any) -> list[Any]:
        bound = converter_signature.bind(cls, *args, **kwargs)
        bound.arguments["preserve_tool_output_all_content"] = True
        return original_converter(*bound.args, **bound.kwargs)

    setattr(items_to_messages, "_siada_tool_output_image_adapter", True)
    Converter.items_to_messages = classmethod(items_to_messages)


_install_tool_output_image_adapter()


def _item_field(item: Any, field: str) -> Any:
    if isinstance(item, dict):
        return item.get(field)
    return getattr(item, field, None)


def reorder_tool_call_output_items(items: list) -> list:
    """Move each tool result next to its matching call without mutating input."""
    output_indices: dict[Any, int] = {}
    for index, item in enumerate(items):
        if _item_field(item, "type") == "function_call_output":
            call_id = _item_field(item, "call_id")
            if call_id and call_id not in output_indices:
                output_indices[call_id] = index

    if not output_indices:
        return items

    moved: set[int] = set()
    reordered: list = []
    for index, item in enumerate(items):
        if index in moved:
            continue
        reordered.append(item)
        if _item_field(item, "type") != "function_call":
            continue
        output_index = output_indices.get(_item_field(item, "call_id"))
        if output_index is not None and output_index > index and output_index not in moved:
            reordered.append(items[output_index])
            moved.add(output_index)
    return reordered


def is_kimi_chat_model(model_name: object) -> bool:
    if not isinstance(model_name, str):
        return False
    lower = model_name.lower()
    return "kimi" in lower or "moonshot" in lower


def repair_kimi_tool_message_ordering(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep each assistant's tool calls together and put their results directly after it.

    Repair only complete, unambiguous blocks. Once all outstanding calls have
    results, start a fresh block so a later round can safely reuse a call ID.
    """
    pending: set[str] = set()
    results: dict[str, dict[str, Any]] = {}
    assistants: list[tuple[dict[str, Any], list[str]]] = []
    block_start = 0
    copied_through = 0
    ambiguous = False
    repaired: list[dict[str, Any]] | None = None

    for index, message in enumerate(messages):
        role = message.get("role") if isinstance(message, dict) else None
        if role not in ("assistant", "tool"):
            pending.clear()
            results.clear()
            assistants.clear()
            ambiguous = False
            continue
        if ambiguous:
            continue

        if role == "assistant":
            calls = message.get("tool_calls") or []
            if not calls and not pending:
                continue
            if not isinstance(calls, list) or not all(
                isinstance(call, dict) and isinstance(call.get("id"), str) and call["id"]
                for call in calls
            ):
                ambiguous = True
                continue
            call_ids = [call["id"] for call in calls]
            if len(call_ids) != len(set(call_ids)) or any(
                call_id in pending or call_id in results for call_id in call_ids
            ):
                ambiguous = True
                continue
            if not pending:
                block_start = index
            assistants.append((message, call_ids))
            pending.update(call_ids)
            continue

        if not pending:
            continue
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str) or call_id not in pending:
            ambiguous = True
            continue
        results[call_id] = message
        pending.remove(call_id)
        if pending:
            continue

        # A single assistant followed by all of its results is already valid,
        # including when the result order differs from the call order.
        if len(assistants) > 1:
            if repaired is None:
                repaired = []
            repaired.extend(messages[copied_through:block_start])
            for assistant, call_ids in assistants:
                repaired.append(assistant)
                repaired.extend(results[call_id] for call_id in call_ids)
            copied_through = index + 1
        assistants.clear()
        results.clear()

    if repaired is None:
        return messages
    repaired.extend(messages[copied_through:])
    return repaired


class ChatCompletionsClient(AsyncOpenAI):
    """Apply Kimi tool-result pairing to converted Chat Completions messages."""

    async def post(self, path: str, *, body: object | None = None, **kwargs: Any) -> Any:
        if path == "/chat/completions":
            if (retries := sdk_retries()) is not None:
                kwargs["options"] = {**(kwargs.get("options") or {}), "max_retries": retries}
            if isinstance(body, dict):
                messages = body.get("messages")
                if is_kimi_chat_model(body.get("model")) and isinstance(messages, list):
                    repaired = repair_kimi_tool_message_ordering(messages)
                    if repaired is not messages:
                        body = {**body, "messages": repaired}
        return await super().post(path, body=body, **kwargs)


class RefreshingOpenAIClientMixin:
    """Refresh a provider-owned OpenAI client before each model call."""

    _client_factory: Any

    def _refresh_openai_client(self) -> AsyncOpenAI:
        client = self._client_factory.get_client()
        self._client = client
        return client

    async def get_response(self, *args: Any, **kwargs: Any) -> Any:
        self._refresh_openai_client()
        return await super().get_response(*args, **kwargs)

    async def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        self._refresh_openai_client()
        stream = super().stream_response(*args, **kwargs)
        try:
            async for event in stream:
                yield event
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                await aclose()
