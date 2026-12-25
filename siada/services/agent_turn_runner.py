"""Shared model turn execution, with presentation supplied by the caller."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, aclosing
from typing import TYPE_CHECKING, Awaitable, Callable, Any

if TYPE_CHECKING:
    from siada.services.file_session import FileSession


class AgentTurnRunner:
    """Own one streaming model attempt through consumption and cancellation."""

    @staticmethod
    async def run(
        start: Callable[[], Awaitable[Any]],
        consume: Callable[[Any], Awaitable[None]],
        ready: Callable[[Any], None] | None = None,
    ) -> Any:
        result = await start()
        return await AgentTurnRunner.consume(result, consume, ready)

    @staticmethod
    async def consume(
        result: Any,
        consume: Callable[[Any], Awaitable[None]],
        ready: Callable[[Any], None] | None = None,
    ) -> Any:
        aborted = False
        try:
            if ready is not None:
                ready(result)
            await consume(result)
            return result
        except BaseException:
            aborted = True
            cancel = getattr(result, "cancel", None)
            if cancel is not None:
                cancel()
            raise
        finally:
            await AgentTurnRunner._finish_ui_history(result, aborted=aborted)

    @staticmethod
    async def _finish_ui_history(result: Any, *, aborted: bool) -> None:
        context = getattr(getattr(result, "context_wrapper", None), "context", None)
        runtime = getattr(context, "runtime_session", None)
        if runtime is None:
            return
        from siada.services.effective_context_session import EffectiveContextSession

        if isinstance(runtime, EffectiveContextSession):
            task = getattr(result, "run_loop_task", None)
            if aborted and task is not None:
                # The producer must stop before we drain its final queued write.
                await asyncio.gather(task, return_exceptions=True)
            await runtime.flush_ui_history()

    @staticmethod
    @asynccontextmanager
    async def events(result: Any):
        """Share stream cleanup between root and child presentation adapters."""
        aborted = False
        try:
            async with aclosing(result.stream_events()) as events:
                yield events
        except BaseException:
            aborted = True
            cancel = getattr(result, "cancel", None)
            if cancel is not None:
                cancel()
            raise
        finally:
            await AgentTurnRunner._finish_ui_history(result, aborted=aborted)

    @staticmethod
    async def recover(
        *,
        user_input: str | list,
        store: FileSession,
        start: Callable[[Any], Awaitable[Any]],
        consume: Callable[[Any], Awaitable[None]],
        ready: Callable[[Any], None],
        retry: Callable[[int, BaseException, int], None],
        continuation: str,
        max_recoveries: int = 2,
    ) -> Any:
        """Recover interrupted turns only when durable input admission is known."""
        from siada.provider.retry import MissingFinalResponseError, is_retryable_transport_error
        from siada.services.effective_context_session import capture_effective_run
        from siada.services.session_storage import ContextVersionConflict

        next_input = user_input
        admitted_run = None
        for attempt in range(max_recoveries + 1):
            try:
                with capture_effective_run(store) as run:
                    return await AgentTurnRunner.run(
                        lambda: start(next_input), consume, ready,
                    )
            except Exception as error:
                if attempt == max_recoveries or not (
                    isinstance(error, MissingFinalResponseError)
                    or is_retryable_transport_error(error)
                ):
                    raise
                if isinstance(user_input, list) and any(not isinstance(item, dict) for item in user_input):
                    raise
                # A continuation has its own admission ID. Keep checking the
                # original input even if a later attempt also loses its stream.
                original_run = admitted_run or run.bridge
                try:
                    committed = original_run is not None and await original_run.input_was_committed()
                except ContextVersionConflict as conflict:
                    raise error from conflict
                if not committed and admitted_run is not None:
                    raise
                if committed:
                    admitted_run = original_run
                next_input = continuation if admitted_run is not None else user_input
                delay = 2 ** attempt
                retry(attempt + 1, error, delay)
                await asyncio.sleep(delay)
        raise AssertionError("Unreachable stream recovery state")