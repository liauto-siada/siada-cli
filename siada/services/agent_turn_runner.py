"""Shared model turn execution, with presentation supplied by the caller."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, aclosing
from typing import Awaitable, Callable, Any


class AgentTurnRunner:
    """Own one streaming model attempt through consumption and cancellation."""

    @staticmethod
    async def run(
        start: Callable[[], Awaitable[Any]],
        consume: Callable[[Any], Awaitable[None]],
        ready: Callable[[Any], None] | None = None,
    ) -> Any:
        result = await start()
        try:
            if ready is not None:
                ready(result)
            await consume(result)
            return result
        except BaseException:
            cancel = getattr(result, "cancel", None)
            if cancel is not None:
                cancel()
            raise

    @staticmethod
    @asynccontextmanager
    async def events(result: Any):
        """Share stream cleanup between root and child presentation adapters."""
        try:
            async with aclosing(result.stream_events()) as events:
                yield events
        except BaseException:
            cancel = getattr(result, "cancel", None)
            if cancel is not None:
                cancel()
            raise

    @staticmethod
    async def recover(
        *,
        user_input: str | list,
        store: Any,
        start: Callable[[Any], Awaitable[Any]],
        consume: Callable[[Any], Awaitable[None]],
        ready: Callable[[Any], None],
        retry: Callable[[int, BaseException, int], None],
        continuation: str,
        max_recoveries: int = 2,
    ) -> Any:
        """Recover interrupted turns only when durable input admission is known."""
        from siada.provider.retry import MissingFinalResponseError, is_retryable_transport_error

        read_history = getattr(store, "get_history_items", store.get_items)
        initial_history = await read_history()
        original_items = (
            [{"role": "user", "content": user_input}]
            if isinstance(user_input, str) else user_input
        )
        next_input = user_input
        for attempt in range(max_recoveries + 1):
            try:
                return await AgentTurnRunner.run(
                    lambda: start(next_input), consume, ready,
                )
            except Exception as error:
                if attempt == max_recoveries or not (
                    isinstance(error, MissingFinalResponseError)
                    or is_retryable_transport_error(error)
                ):
                    raise
                history = await read_history()
                if history[:len(initial_history)] != initial_history:
                    raise
                additions = history[len(initial_history):]
                if any(not isinstance(item, dict) for item in additions) or any(
                    _content_parts(item) is None for item in original_items
                ):
                    raise

                def contains_input(original):
                    if original in additions:
                        return True
                    parts = _content_parts(original)
                    return bool(parts) and any(
                        item.get("role") == original.get("role")
                        and _content_parts(item) is not None
                        and all(part in _content_parts(item) for part in parts)
                        for item in additions
                    )

                admitted = bool(original_items) and all(
                    contains_input(item) for item in original_items
                )
                next_input = continuation if admitted else user_input
                delay = 2 ** attempt
                retry(attempt + 1, error, delay)
                await asyncio.sleep(delay)
        raise AssertionError("Unreachable stream recovery state")


def _content_parts(item):
    if not isinstance(item, dict):
        return None
    content = item.get("content")
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    if not isinstance(content, list):
        return None
    parts = []
    for part in content:
        if not isinstance(part, dict):
            return None
        if part.get("type") in {"input_text", "text"}:
            parts.append({"type": "input_text", "text": part.get("text")})
        else:
            parts.append(part)
    return parts