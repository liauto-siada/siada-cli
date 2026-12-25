"""Durable, isolated SDK context and input receipts for a managed agent."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from siada.services.cache_usage import CacheUsage
from siada.services.session_storage import write_json
from siada.tools.agent.sub_agent_compaction_filter import InMemorySession

if TYPE_CHECKING:
    from siada.foundation.code_agent_context import CodeAgentContext


class ManagedAgentSession(InMemorySession):
    """Keep effective context separate from presentation and management state."""

    def __init__(self, agent_id: str, path: Path | None = None):
        super().__init__()
        self.session_id = agent_id
        self.path = path
        self.session_folder = path.parent / agent_id if path is not None else None
        self.model_name = None
        self.meta: dict[str, Any] = {}
        self.entries: list[dict] = []
        self.pending: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.sequence = 0
        self.context_state: dict = {}
        self.cache_usage = CacheUsage()
        self._lock = asyncio.Lock()
        self._operation_lock = asyncio.Lock()
        if path is not None and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or data.get("agent_id") != agent_id:
                raise ValueError("Managed agent storage identity mismatch")
            self._items = data["context"]
            self.meta = data["meta"]
            self.entries = data["entries"]
            self.pending = data["pending"]
            self.receipts = data["receipts"]
            self.sequence = data["sequence"]
            self.context_state = data.get("context_state", {})
            self.cache_usage = CacheUsage.from_payload(data.get("cache_usage"))
            if not all(isinstance(value, list) for value in (self._items, self.entries, self.pending)):
                raise ValueError("Invalid managed agent context")
            if self.meta.get("status") in {"running", "closing"}:
                self.meta["status"] = "cancelled"
                self.meta["error"] = "Previous turn interrupted by process shutdown"
                self.meta["userStopped"] = True
            active = self.meta.get("activeInput")
            if active and self.meta.get("admittedRequest") == active:
                receipt = self.receipts.get(active)
                if receipt is not None:
                    receipt["state"] = "consumed"
                    self.pending = [item for item in self.pending if item["id"] != active]
                    if not any(entry.get("id") == active for entry in self.entries):
                        self.note("user", receipt["text"], entry_id=active, origin=receipt["origin"])
            # Old SDK task bookkeeping cannot survive a process. Its admitted
            # input is already in context; a resumed turn gets a fresh admission.

    async def get_runtime_items(self) -> list:
        """Read a detached snapshot of committed effective context for a fork."""
        async with self._operation_lock:
            return await self.get_items()

    async def finish_input_admissions(self) -> None:
        """Release SDK deduplication state after a turn and its retries end."""
        # Let an in-flight write or rollback settle even if the turn is being
        # interrupted. Durable context and user request receipts are unaffected.
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                async with self._operation_lock:
                    self._clear_input_admissions()
                break
            except asyncio.CancelledError as error:
                cancellation = error
        if cancellation is not None:
            raise cancellation

    def payload(self) -> dict:
        return copy.deepcopy({
            "version": 1, "agent_id": self.session_id, "meta": self.meta,
            "context": self._items, "entries": self.entries, "pending": self.pending,
            "receipts": self.receipts, "sequence": self.sequence,
            "context_state": self.context_state,
            "cache_usage": self.cache_usage.to_payload(),
        })

    async def save(self) -> None:
        if self.path is None:
            return
        # Serialize writes, snapshot only after acquiring the lock, and settle
        # the worker before propagating cancellation so commit is never guessed.
        async with self._lock:
            payload = self.payload()
            task = asyncio.create_task(asyncio.to_thread(write_json, self.path, payload))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def _mutate(self, operation, *args) -> Any:
        async with self._operation_lock:
            before = (
                copy.deepcopy(self._items), copy.deepcopy(self._admitted_inputs),
                self._pending_input_admission_id,
            )
            result = await operation(*args)
            try:
                await self.save()
            except Exception:
                self._items, self._admitted_inputs, self._pending_input_admission_id = before
                raise
            return result

    async def add_items(self, items: list) -> None:
        await self._mutate(super().add_items, items)

    async def admit_notifications(self, context: CodeAgentContext) -> None:
        """Move a recursive parent's notifications into its next model input."""
        pending = context.hook_pending_contexts
        if not pending:
            return
        async with self._operation_lock:
            notes = pending.copy()
            start = len(self._items)
            self._items.extend({"role": "system", "content": note} for note in notes)
            pending.clear()
            delivered = [
                task_id for task_id, record in context.background_tasks.items()
                if record.get("notification_status") == "pending" and record.get("notification_text") in notes
            ]
            for task_id in delivered:
                context.background_tasks[task_id]["notification_status"] = "delivered"

            def snapshot_notifications() -> None:
                if self.context_state:
                    self.context_state["pending_notifications"] = pending.copy()
                    self.context_state["background_tasks"] = copy.deepcopy(context.background_tasks)

            snapshot_notifications()
            commit = asyncio.create_task(self.save())
            cancellation = None
            try:
                while not commit.done():
                    try:
                        await asyncio.shield(commit)
                    except asyncio.CancelledError as error:
                        cancellation = error
                commit.result()
            except Exception:
                del self._items[start:]
                pending[:0] = notes
                for task_id in delivered:
                    context.background_tasks[task_id]["notification_status"] = "pending"
                snapshot_notifications()
                raise
            if cancellation is not None:
                raise cancellation

    async def admit_input(self, admission_id: str, items: list) -> None:
        previous = self.meta.get("admittedRequest")
        self.meta["admittedRequest"] = self.meta.get("activeInput")
        try:
            await self._mutate(super().admit_input, admission_id, items)
        except Exception:
            self.meta["admittedRequest"] = previous
            raise
        identity = self.meta.get("activeInput")
        if identity in self.receipts:
            item = self.receipts[identity]
            if item["state"] != "consumed":
                item["state"] = "consumed"
                if item in self.pending:
                    self.pending.remove(item)
                self.note("user", item["text"], entry_id=identity, origin=item["origin"])
                await self.save()

    async def replace_context_items(self, items: list) -> None:
        await self._mutate(super().replace_context_items, items)

    async def pop_item(self):
        return await self._mutate(super().pop_item)

    async def clear_session(self) -> None:
        await self._mutate(super().clear_session)

    def note(self, kind: str, text: str, *, entry_id: str | None = None, **fields) -> None:
        self.sequence += 1
        entry = {"kind": kind, "text": text, **fields}
        if entry_id:
            entry["id"] = entry_id
            for index, existing in enumerate(self.entries):
                if existing.get("id") == entry_id:
                    self.entries[index] = entry
                    return
        # The SDK can expose its final message both as an item and final_output.
        if self.entries and kind == "message" and self.entries[-1].get("text") == text:
            self.entries[-1] = entry
        else:
            self.entries.append(entry)

    async def enqueue(self, identity: str, text: str, origin: str, trigger: bool = True) -> dict:
        async with self._operation_lock:
            return await self._enqueue(identity, text, origin, trigger)

    async def _enqueue(self, identity: str, text: str, origin: str, trigger: bool) -> dict:
        if identity in self.receipts:
            receipt = self.receipts[identity]
            if receipt["text"] != text or receipt["origin"] != origin or receipt.get("trigger", True) != trigger:
                raise ValueError("Request identity reused with different input")
            return receipt
        if len(self.pending) >= 100:
            raise ValueError("Agent input queue is full")
        item = {"id": identity, "text": text, "origin": origin, "state": "accepted", "trigger": trigger}
        self.pending.append(item)
        self.receipts[identity] = item
        try:
            await self.save()
        except Exception:
            self.pending.remove(item)
            self.receipts.pop(identity, None)
            raise
        return item

    async def consume_pending(self) -> list[dict]:
        """Commit input before the model sees it; failed commits retain the queue."""
        async with self._operation_lock:
            return await self._consume_pending()

    async def _consume_pending(self) -> list[dict]:
        if not self.pending:
            return []
        from siada.services.memory.holographic.marker import wrap_user_input

        batch = [
            item for item in self.pending
            if item["origin"] == "user" or self.meta.get("controlMode") != "user"
        ]
        if not batch:
            return []
        before = copy.deepcopy(self._items)
        self._items.extend([
            {"role": "user", "content": (
                wrap_user_input(item["text"]) if item["origin"] == "user"
                else f"Message from {item['origin']}:\n" + item["text"]
            )} for item in batch
        ])
        for item in batch:
            self.pending.remove(item)
        for item in batch:
            item["state"] = "consumed"
        try:
            await self.save()
        except Exception:
            self._items = before
            self.pending[:0] = batch
            for item in batch:
                item["state"] = "accepted"
            raise
        for item in batch:
            self.note("user", item["text"], entry_id=item["id"], origin=item["origin"])
        return batch