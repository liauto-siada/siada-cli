"""Track one JSONL compaction attempt across retries and the storage commit."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from siada.foundation.logging import logger
from siada.services.session_storage import ContextVersionConflict, SessionStorageError

if TYPE_CHECKING:
    from siada.services.file_session import FileSession

_Result = TypeVar("_Result")


class CompactionEventError(SessionStorageError):
    """A compaction attempt could not be recorded."""


async def wait_for_compaction_write(operation: Callable[[], _Result]) -> _Result:
    """Let the worker settle before reporting the outcome of a cancelled wait."""
    worker = asyncio.create_task(asyncio.to_thread(operation))
    cancellation = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as error:
            cancellation = error
    result = worker.result()
    if cancellation is not None:
        raise cancellation
    return result


class CompactionEvent:
    def __init__(self, store: FileSession, snapshot: dict, trigger: str) -> None:
        self.store = store
        self.snapshot = snapshot
        self.trigger = trigger
        self.compaction_id = uuid4().hex
        self.strategy: str | None = None
        self.prepared = False
        self.failure_reason: str | None = None

    @classmethod
    def for_snapshot(cls, store: object, snapshot: dict, *, trigger: str) -> CompactionEvent | None:
        from siada.services.file_session import FileSession

        if isinstance(store, FileSession) and store.history_file.suffix == ".jsonl":
            return cls(store, snapshot, trigger)
        return None

    def start(self, strategy: str) -> None:
        if self.strategy is not None:
            return
        try:
            self.store.start_compaction(
                self.compaction_id, self.snapshot, trigger=self.trigger, strategy=strategy,
            )
        except (OSError, SessionStorageError) as error:
            raise CompactionEventError("Cannot record compaction attempt") from error
        self.strategy = strategy

    async def start_async(self, strategy: str) -> None:
        if self.strategy is None:
            await wait_for_compaction_write(partial(self.start, strategy))

    def finish(self, status: str, reason_code: str) -> None:
        if self.strategy is None:
            return
        try:
            self.store.finish_compaction(self.compaction_id, status=status, reason_code=reason_code)
        except (OSError, SessionStorageError):
            logger.warning("Failed to persist compaction outcome for session %s", self.store.session_id, exc_info=True)

    def fail(self, error: BaseException) -> None:
        if isinstance(error, asyncio.CancelledError):
            self.finish("cancelled", "interrupted")
        else:
            reason = "version_conflict" if isinstance(error, ContextVersionConflict) else (
                "storage_error" if isinstance(error, (OSError, SessionStorageError)) else "compaction_error"
            )
            self.finish("failed", reason)

    def commit(self, items: list) -> int:
        return self.store.replace_context_items_sync(
            items, expected_version=self.snapshot["context_version"],
            compaction_id=self.compaction_id, compaction_strategy=self.strategy,
        )