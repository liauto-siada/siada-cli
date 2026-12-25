"""Opt-in, session-local model and tool diagnostics."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)


def _omit_inline_images(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _omit_inline_images(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_omit_inline_images(item) for item in value]
    if isinstance(value, str) and value.startswith("data:image/") and ";base64," in value:
        header, _, data = value.partition(",")
        return f"{header},[omitted {len(data)} characters]"
    return value


class TaskTrace:
    def __init__(self, session_dir: Path, *, enabled: bool = False) -> None:
        self.path = session_dir / "task_trace.jsonl"
        self._enabled = enabled
        self._task_id: ContextVar[str | None] = ContextVar("voice_trace_task_id", default=None)

    @property
    def active(self) -> bool:
        return self._task_id.get() is not None

    @contextmanager
    def task(self) -> Iterator[None]:
        if not self._enabled:
            yield
            return
        token = self._task_id.set(uuid4().hex)
        try:
            yield
        finally:
            self._task_id.reset(token)

    async def record(self, event: str, **fields: Any) -> None:
        task_id = self._task_id.get()
        if task_id is None:
            return
        entry = {"ts": time.time(), "task_id": task_id, "event": event, **fields}
        try:
            await asyncio.to_thread(self._append, entry)
        except (OSError, TypeError, ValueError):
            # Diagnostics must not change the outcome of the task being traced.
            _LOGGER.warning("Could not write voice task trace to %s", self.path, exc_info=True)

    def _append(self, entry: dict[str, Any]) -> None:
        # Only inline image payloads are elided; prompt text and responses are retained.
        if entry["event"] == "model.request":
            entry = {**entry, "messages": _omit_inline_images(entry["messages"])}
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            stream.write(line)