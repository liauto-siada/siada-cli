"""Loop-owned agent trees, independent of terminal presentation and SDK agents.

An agent identity outlives any one turn.
Each tree belongs to one root session and one event loop. Execution callbacks
own model/session configuration; this layer owns turn tasks and their lifecycle.
"""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Awaitable, Callable
from weakref import WeakKeyDictionary, ref

if TYPE_CHECKING:
    from siada.session.session_models import RunningSession

current_agent_control: ContextVar = ContextVar("current_agent_control", default=None)
_HISTORY_PAGE_BYTES = 256 * 1024
_HISTORY_PAGE_ENTRIES = 64


def _history_entry(entry: dict, index: int) -> tuple[dict, int]:
    """Size the JSON projection without changing the stored entry."""
    # The terminal already hides raw tool output beneath the corresponding call.
    text = "" if entry["kind"] == "tool_output" else entry["text"]
    projected = {**entry, "text": text, "historyIndex": index}
    if len(text) <= _HISTORY_PAGE_BYTES:
        size = len(json.dumps(projected, ensure_ascii=False).encode("utf-8"))
        if size + 2 <= _HISTORY_PAGE_BYTES:
            return projected, size
    # JSON can use six bytes per character (for example, a control character).
    projected["text"] = text[:32 * 1024] + "\n… [truncated for display]"
    return projected, len(json.dumps(projected, ensure_ascii=False).encode("utf-8"))


class AgentControlError(ValueError):
    """An invalid target or lifecycle transition."""


@dataclass(frozen=True)
class AgentStatus:
    agent_id: str
    parent_id: str | None
    status: str
    turn_id: int
    result: str = ""
    error: str = ""


@dataclass
class _Agent:
    agent_id: str
    parent_id: str | None
    execute: Callable[[str], Awaitable[str]] | None = None
    status: str = "idle"
    turn_id: int = 0
    result: str = ""
    error: str = ""
    task: asyncio.Task | None = None
    changed: Callable[[AgentStatus], None] | None = None
    interrupted: bool = False
    closing: bool = False
    session: object | None = None
    context: object | None = None
    command_scope: object | None = None


class AgentControl:
    """Manage a root and its descendants on the constructing event loop."""

    def __init__(self, root_id: str, max_agents: int = 64):
        self.root_id = root_id
        self._loop = ref(asyncio.get_running_loop())
        self.max_agents = max_agents
        self._agents = {root_id: _Agent(root_id, None)}
        self.root_context = None
        self.storage_dir = None
        self.sender = None
        self._restoring: set[str] = set()
        self._runtime_lease = None
        from siada.services.agent_identity import AgentIdentityStore
        self.identities = AgentIdentityStore(root_id)

    def bind_root(self, context) -> None:
        """Bind host configuration without borrowing root business state in children."""
        self.root_context = context
        self._agents[self.root_id].context = context
        store = getattr(getattr(context, "session", None), "openai_session", None)
        from siada.services.file_session import FileSession
        if not isinstance(store, FileSession):
            return
        folder = getattr(store, "session_folder", None)
        if folder is None or self.storage_dir is not None:
            return
        from pathlib import Path
        from siada.services.managed_agent_session import ManagedAgentSession

        from filelock import FileLock, Timeout
        directory = Path(folder) / "managed_agents"
        directory.mkdir(parents=True, exist_ok=True)
        lease = FileLock(str(directory / ".runtime.lease"))
        try:
            lease.acquire(timeout=0)
        except Timeout as error:
            raise AgentControlError("This agent tree is active in another Siada process") from error
        restored = dict(self._agents)
        try:
            from siada.services.agent_identity import AgentIdentityStore
            identities = AgentIdentityStore(self.root_id, directory)
            for path in directory.glob("sa_*.json"):
                saved = ManagedAgentSession(path.stem, path)
                meta = saved.meta
                if meta.get("rootId") != self.root_id:
                    raise AgentControlError("Agent tree storage owner mismatch")
                restored[path.stem] = _Agent(
                    path.stem, meta["parentId"], status=meta.get("status", "idle"),
                    turn_id=meta.get("turnId", 0), result=meta.get("result", ""),
                    error=meta.get("error", ""), session=saved,
                )
            # Publish only a fully validated tree; a failed restore releases ownership.
            for agent in restored.values():
                seen = {agent.agent_id}
                parent = agent.parent_id
                while parent is not None:
                    if parent in seen or parent not in restored:
                        raise AgentControlError("Invalid stored agent parent tree")
                    seen.add(parent)
                    parent = restored[parent].parent_id
            if len(restored) > self.max_agents:
                raise AgentControlError("Stored agent tree exceeds the identity limit")
            # Old trees have no ordinals. Assign once in their prior stable ID order,
            # visiting parents first; the navigation ledger freezes that migration.
            pending = [self.root_id]
            while pending:
                parent_id = pending.pop(0)
                children = sorted(
                    (agent for agent in restored.values() if agent.parent_id == parent_id),
                    key=lambda agent: agent.agent_id,
                )
                for agent in children:
                    identities.assign(agent.agent_id, parent_id, getattr(agent.session, "meta", {}))
                    pending.append(agent.agent_id)
        except BaseException:
            lease.release()
            raise
        self._agents = restored
        self.identities = identities
        self._runtime_lease = lease
        self.storage_dir = directory

    def emit(self, method: str, params: dict) -> None:
        params = {**params, "rootId": self.root_id}
        if self.sender is not None:
            self.sender(method, params)
        else:
            from siada.tools.agent.sub_agent_notifier import _send_notification
            _send_notification(method, params)

    async def ensure_loaded(self, agent_id: str) -> None:
        agent = self._get(agent_id)
        if agent_id == self.root_id or agent.execute is not None:
            return
        if agent.status == "closed":
            return
        if agent_id in self._restoring:
            raise AgentControlError("Agent is already loading")
        self._restoring.add(agent_id)
        try:
            await self.ensure_loaded(agent.parent_id)
            parent = self._get(agent.parent_id).context
            if parent is None or agent.session is None:
                raise AgentControlError("Agent has no restorable runtime")
            from siada.tools.agent.run_subtask import restore_managed_agent
            await restore_managed_agent(self, parent, agent)
            await self._deliver_result(agent)
        finally:
            self._restoring.discard(agent_id)

    def view(self, agent_id: str, *, include_history: bool = True) -> dict:
        agent = self._get(agent_id)
        meta = getattr(agent.session, "meta", {})
        identity = self.identities.items.get(agent_id, {})
        running_session = getattr(agent.context, "session", None)
        root_config = getattr(running_session, "siada_config", None)
        usage_owner = getattr(running_session, "state", None) if agent_id == self.root_id else agent.session
        cache_usage = getattr(usage_owner, "cache_usage", None)
        pending = getattr(agent.session, "pending", [])
        view = {
            "agent_id": agent_id, "parent_id": agent.parent_id,
            "status": agent.status, "turn_id": agent.turn_id,
            "rootId": self.root_id, "parentId": agent.parent_id,
            "title": identity.get("displayName", "Main agent" if agent_id == self.root_id else "Agent"),
            "displayName": identity.get("displayName", "Main agent"),
            "ordinal": identity.get("ordinal", 0),
            "number": self.identities.number(agent_id),
            "taskTitle": meta.get("taskTitle", meta.get("title", "")),
            "model": (
                meta.get("runningModel") if agent.status == "running" else meta.get("model")
            ) or getattr(getattr(root_config, "llm_config", None), "model_name", None),
            "nextModel": meta.get("model"), "controlMode": meta.get("controlMode", "parent"),
            "userStopped": meta.get("userStopped", False),
            "sequence": getattr(agent.session, "sequence", 0),
            "cacheUsage": cache_usage.to_payload() if cache_usage is not None else None,
            "pendingCount": len(pending),
        }
        if include_history:
            view.update(
                result=agent.result,
                error=agent.error,
                entries=copy.deepcopy(getattr(agent.session, "entries", [])),
                pending=copy.deepcopy(pending),
            )
        return view

    def history_page(self, agent_id: str, before: int | None = None) -> dict:
        agent = self._get(agent_id)
        history = getattr(agent.session, "entries", [])
        if before is not None and (type(before) is not int or not 0 < before <= len(history)):
            raise AgentControlError("Invalid agent history cursor")
        start = len(history) if before is None else before
        page = []
        page_bytes = 2  # Array delimiters.
        while start and len(page) < _HISTORY_PAGE_ENTRIES:
            entry, size = _history_entry(history[start - 1], start - 1)
            if page_bytes + size + (2 if page else 0) > _HISTORY_PAGE_BYTES:
                break
            page_bytes += size + (2 if page else 0)
            page.append(entry)
            start -= 1
        return {
            "rootId": self.root_id, "agent_id": agent_id,
            "entries": list(reversed(page)), "historyBefore": start or None,
        }

    def history_view(self, agent_id: str) -> dict:
        agent = self._get(agent_id)
        return {
            **self.view(agent_id, include_history=False),
            **self.history_page(agent_id),
            "error": agent.error[:5000],
        }

    def publish_history_entry(self, agent_id: str, entry_id: str) -> None:
        session = self._get(agent_id).session
        index, entry = next(
            (index, entry) for index, entry in enumerate(session.entries) if entry.get("id") == entry_id
        )
        projected, _ = _history_entry(entry, index)
        self.emit("context/agentEntry", {
            "agentId": agent_id, "sequence": session.sequence, "entry": projected,
        })

    async def save(self, agent_id: str) -> None:
        agent = self._get(agent_id)
        await self.identities.save()
        session = agent.session
        if session is not None:
            session.meta.update({
                "rootId": self.root_id, "parentId": agent.parent_id,
                "status": agent.status, "turnId": agent.turn_id,
                "result": agent.result, "error": agent.error,
            })
            await session.save()

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self.loop:
            raise AgentControlError("Agent control belongs to a different event loop")

    @property
    def loop(self):
        return self._loop()

    def _publish(self, agent: _Agent) -> None:
        if agent.session is not None:
            agent.session.sequence += 1
        if agent.changed is not None:
            from siada.foundation.logging import logger
            try:
                agent.changed(self.snapshot(agent.agent_id))
            except Exception:
                logger.warning("Agent status observer failed", exc_info=True)
        self.emit("context/agentSnapshot", self.history_view(agent.agent_id))

    def _get(self, agent_id: str) -> _Agent:
        self._check_loop()
        try:
            return self._agents[agent_id]
        except KeyError:
            raise AgentControlError(f"Unknown agent: {agent_id}") from None

    def authorize(self, caller_id: str, target_id: str) -> None:
        """Allow control of descendants only; never self, ancestors or siblings."""
        self._get(caller_id)
        target = self._get(target_id)
        parent = target.parent_id
        while parent is not None:
            if parent == caller_id:
                return
            parent = self._get(parent).parent_id
        raise AgentControlError("Only descendant agents can be controlled")

    def register(
        self, agent_id: str, parent_id: str,
        execute: Callable[[str], Awaitable[str]],
        changed: Callable[[AgentStatus], None] | None = None,
        session=None, context=None,
    ) -> None:
        parent = self._get(parent_id)
        if parent.status == "closed" or parent.closing:
            raise AgentControlError("Parent agent is closed")
        if agent_id in self._agents:
            raise AgentControlError(f"Agent already registered: {agent_id}")
        if sum(a.status != "closed" for a in self._agents.values()) >= self.max_agents:
            raise AgentControlError("Agent capacity reached; close idle agents first")
        if len(self._agents) >= self.max_agents:
            closed = next((a.agent_id for a in self._agents.values() if a.status == "closed"), None)
            if closed is not None:
                del self._agents[closed]
        self._agents[agent_id] = _Agent(
            agent_id, parent_id, execute, changed=changed, session=session, context=context,
        )
        self.identities.assign(agent_id, parent_id, getattr(session, "meta", {}))

    def snapshot(self, agent_id: str) -> AgentStatus:
        agent = self._get(agent_id)
        return AgentStatus(
            agent.agent_id, agent.parent_id, agent.status, agent.turn_id,
            agent.result, agent.error,
        )

    def was_interrupted(self, agent_id: str) -> bool:
        return self._get(agent_id).interrupted

    def list_agents(self, caller_id: str | None = None) -> list[dict]:
        self._check_loop()
        if caller_id is not None:
            self._get(caller_id)
        ids = []
        for agent_id in self._agents:
            if caller_id is not None and agent_id != caller_id:
                try:
                    self.authorize(caller_id, agent_id)
                except AgentControlError:
                    continue
            item = asdict(self.snapshot(agent_id))
            if self._agents[agent_id].session is not None:
                view = self.view(agent_id, include_history=False)
                item.update({key: view[key] for key in (
                    "title", "displayName", "number", "ordinal",
                    "model", "nextModel", "controlMode", "userStopped",
                )})
            ids.append(item)
        return ids

    @asynccontextmanager
    async def turn(self, agent_id: str, *, _reserved: bool = False):
        """Track an externally driven turn, including the root's input adapter."""
        agent = self._get(agent_id)
        if agent.status == "closed" or (
            agent.status == "running"
            and not (_reserved and agent.task is asyncio.current_task())
        ):
            raise AgentControlError(f"Agent is {agent.status}: {agent_id}")
        from siada.services.command_scope import CommandScope, current_command_scope
        if not _reserved:
            agent.turn_id += 1
        agent.status = "running"
        agent.error = ""
        agent.result = ""
        agent.task = asyncio.current_task()
        token = current_agent_control.set(self)
        agent.command_scope = CommandScope()
        command_token = current_command_scope.set(agent.command_scope)
        try:
            self._publish(agent)
            try:
                yield agent
            finally:
                # Keep the turn reserved until the old SDK admissions are gone.
                if agent.session is not None:
                    await agent.session.finish_input_admissions()
        except asyncio.CancelledError:
            try:
                await asyncio.to_thread(agent.command_scope.cancel)
            finally:
                agent.status = "cancelled"
            raise
        except BaseException as exc:
            agent.status = "failed"
            agent.error = f"{type(exc).__name__}: {exc}"
            raise
        else:
            agent.status = "completed"
        finally:
            if agent.status == "running":
                agent.status = "cancelled"
            agent.task = None
            if agent.session is not None:
                if agent.session.meta.get("initiator") == "user":
                    agent.session.meta["pendingResult"] = {
                        "id": f"{agent_id}:turn:{agent.turn_id}",
                        "text": f"[User-directed agent {agent_id} turn {agent.turn_id} {agent.status}]\n{agent.result or agent.error}",
                    }
            try:
                try:
                    await self.save(agent_id)
                    await self._deliver_result(agent)
                finally:
                    self._publish(agent)
            finally:
                current_agent_control.reset(token)
                current_command_scope.reset(command_token)
            for queued in tuple(self._agents.values()):
                self._start_queued(queued)

    def _start_queued(self, agent) -> None:
        if agent.status in {"running", "closed", "failed", "cancelled"} or agent.closing or agent.session is None:
            return
        if sum(a.parent_id is not None and a.status == "running" for a in self._agents.values()) >= 11:
            return
        if agent.session.meta.get("userStopped"):
            return
        pending = [
            item for item in agent.session.pending
            if item.get("trigger", True) and
            (item["origin"] == "user" or agent.session.meta.get("controlMode") != "user")
        ]
        if pending:
            pending[0]["started"] = True
            agent.session.meta["activeInput"] = pending[0]["id"]
            self.start(agent.agent_id, pending[0]["text"])

    async def _deliver_result(self, agent) -> None:
        pending = getattr(agent.session, "meta", {}).get("pendingResult")
        if not pending or agent.parent_id is None:
            return
        parent = self._get(agent.parent_id)
        context = parent.context
        if context is None:
            return
        if context.session is not None and context.session_id != parent.agent_id:
            return
        identity, text = pending["id"], pending["text"]
        if parent.session is not None:
            if identity not in parent.session.receipts:
                from siada.services.session_runtime_state import capture_context
                async with parent.session._operation_lock:
                    previous_state = parent.session.context_state
                    context.hook_pending_contexts.append(text)
                    parent.session.context_state = capture_context(context)
                    parent.session.receipts[identity] = {
                        "text": text, "origin": "child", "state": "delivered",
                    }
                    try:
                        await parent.session.save()
                    except Exception:
                        context.hook_pending_contexts.remove(text)
                        parent.session.context_state = previous_state
                        parent.session.receipts.pop(identity, None)
                        raise
        elif context.session is not None and getattr(context.session.openai_session, "session_folder", None):
            from siada.services.session_runtime_state import (
                load_state, notification_identity, stage_notification,
            )
            store = context.session.openai_session
            state = await asyncio.to_thread(load_state, store.session_folder, context.session_id)
            delivered = (state or {}).get("delivered_notifications", [])
            queued = (state or {}).get("pending_notifications", [])
            if notification_identity(text) not in delivered and text not in queued:
                if text not in context.hook_pending_contexts:
                    await asyncio.to_thread(stage_notification, context, text)
                else:
                    from siada.services.session_runtime_state import save_context
                    await asyncio.to_thread(save_context, context)
        elif text not in context.hook_pending_contexts:
            context.hook_pending_contexts.append(text)
        agent.session.meta.pop("pendingResult", None)
        try:
            await self.save(agent.agent_id)
        except Exception:
            agent.session.meta["pendingResult"] = pending
            raise
        from siada.tools.agent.subagent_async import _fire_session_wakeup
        _fire_session_wakeup(agent.parent_id)

    def start(self, agent_id: str, instruction: str) -> asyncio.Task:
        """Start a new turn. Busy agents reject input instead of losing it."""
        agent = self._get(agent_id)
        if not instruction.strip():
            raise AgentControlError("Instruction must not be empty")
        if agent.status in {"running", "closed"} or agent.task is not None or agent.closing:
            raise AgentControlError(f"Agent is busy or closed: {agent_id}")
        if agent.execute is None:
            raise AgentControlError("Root input is owned by its controller")
        running_children = sum(
            a.parent_id is not None and a.status == "running" for a in self._agents.values()
        )
        if running_children >= 11:
            raise AgentControlError("Maximum concurrent agent count reached (max 12 including root)")

        async def run():
            # The task reference is reserved synchronously by start(), so clear
            # it only inside the owning task before entering the shared scope.
            async with self.turn(agent_id, _reserved=True) as state:
                state.result = await agent.execute(instruction)
                return state.result

        task = self.loop.create_task(run(), name=f"agent-turn-{agent_id}-{agent.turn_id + 1}")
        agent.task = task
        agent.status = "running"
        agent.interrupted = False
        agent.turn_id += 1
        self._publish(agent)

        def completed(done):
            # Cancellation before the coroutine's first instruction skips turn().
            if agent.task is done:
                agent.task = None
                agent.status = "cancelled" if done.cancelled() else "failed"
                self._publish(agent)
            if not done.cancelled():
                done.exception()  # Background failures remain in status, not stderr.

        task.add_done_callback(completed)
        return task

    async def wait(self, agent_id: str, timeout: float = 30) -> AgentStatus:
        """Timeout or waiter cancellation never cancels the agent."""
        agent = self._get(agent_id)
        task = agent.task
        if task is not None:
            if task is asyncio.current_task():
                raise AgentControlError("An agent cannot wait for its own turn")
            done, _ = await asyncio.wait({task}, timeout=max(0, timeout))
            if done and not task.cancelled():
                task.exception()
        return self.snapshot(agent_id)

    async def interrupt(self, agent_id: str, *, descendants: bool = False) -> AgentStatus:
        agent = self._get(agent_id)
        targets = [agent]
        if descendants:
            for child in self._agents.values():
                if child.agent_id == agent_id:
                    continue
                try:
                    self.authorize(agent_id, child.agent_id)
                except AgentControlError:
                    continue
                targets.append(child)
        current = asyncio.current_task()
        tasks = [a.task for a in targets if a.task is not None and not a.task.done()]
        if current in tasks:
            raise AgentControlError("An agent cannot interrupt its own turn")
        for task in tasks:
            for target in targets:
                if target.task is task:
                    target.interrupted = True
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return self.snapshot(agent_id)

    async def close(self, agent_id: str) -> AgentStatus:
        """Close a subtree and release callbacks holding history and resources."""
        self._get(agent_id)
        for agent in self._agents.values():
            if agent.agent_id != agent_id:
                try:
                    self.authorize(agent_id, agent.agent_id)
                except AgentControlError:
                    continue
            # Reserve closure before awaiting cancellation. A cancelled agent's
            # finally block cannot create a descendant that escapes this drain.
            agent.closing = True
        await self.interrupt(agent_id, descendants=True)
        for agent in self._agents.values():
            if agent.agent_id != agent_id:
                try:
                    self.authorize(agent_id, agent.agent_id)
                except AgentControlError:
                    continue
            agent.status = "closed"
            agent.execute = None
            await self.save(agent.agent_id)
            self._publish(agent)
            agent.changed = None
        return self.snapshot(agent_id)

    async def shutdown(self) -> None:
        """Unload a host runtime without permanently closing recorded agents."""
        for agent in self._agents.values():
            agent.closing = True
        try:
            await self.interrupt(self.root_id, descendants=True)
            for agent in self._agents.values():
                await self.save(agent.agent_id)
                agent.execute = None
                agent.changed = None
        finally:
            if self._runtime_lease is not None:
                self._runtime_lease.release()
                self._runtime_lease = None

    async def user_request(self, action: str, agent_id: str, **params) -> dict:
        """Host-confirmed user operations, independent of model descendant policy."""
        import uuid

        self._get(agent_id)
        if action == "list":
            await self.identities.save()
            return {"agents": [self.view(key, include_history=False) for key in self._agents]}
        if action == "history":
            before = params.get("before")
            if before is None:
                raise AgentControlError("Agent history cursor is required")
            return self.history_page(agent_id, before)
        if action in {"get", "resume"}:
            await self.ensure_loaded(agent_id)
            # Viewing an agent must not wait for full-context persistence.
            # Runtime reconstruction persists its own changes when needed.
            return self.history_view(agent_id) if action == "resume" else self.view(agent_id)
        agent = self._get(agent_id)
        if action == "interrupt":
            expected = params.get("turnId")
            if expected is not None and expected != agent.turn_id:
                raise AgentControlError("Active turn changed; refresh before interrupting")
            if agent.session is not None:
                agent.session.meta["userStopped"] = True
            await self.interrupt(agent_id)
            await self.save(agent_id)
            return self.history_view(agent_id)
        if action == "close":
            await self.close(agent_id)
            return self.history_view(agent_id)
        if action in {"takeover", "release"}:
            await self.ensure_loaded(agent_id)
            if agent.session is None:
                raise AgentControlError("Root control is owned by the host")
            agent.session.meta["controlMode"] = "user" if action == "takeover" else "parent"
            if action == "release":
                agent.session.meta["userStopped"] = False
            await self.save(agent_id)
            self._publish(agent)
            if action == "release" and agent.status != "running":
                self._start_queued(agent)
            return self.history_view(agent_id)
        if action == "model":
            await self.ensure_loaded(agent_id)
            if agent.session is None or agent.status == "closed" or agent.closing:
                raise AgentControlError("Model configuration target is unavailable")
            from siada.models.model_base_config import get_model_config
            model = params.get("model")
            if not isinstance(model, str) or get_model_config(model) is None:
                raise AgentControlError("Unknown model")
            async with agent.session._operation_lock:
                before = copy.deepcopy(agent.session.meta)
                agent.session.meta["model"] = model
                agent.session.meta["configVersion"] = before.get("configVersion", 0) + 1
                try:
                    await self.save(agent_id)
                except Exception:
                    agent.session.meta.clear()
                    agent.session.meta.update(before)
                    raise
                self._publish(agent)
                return self.history_view(agent_id)
        if action == "input":
            await self.ensure_loaded(agent_id)
            if agent.status == "closed" or agent.closing or agent.session is None:
                raise AgentControlError("Agent is closed or unavailable")
            text = params.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 100000:
                raise AgentControlError("Input must contain bounded text")
            expected = params.get("turnId")
            if expected is not None and expected != agent.turn_id:
                raise AgentControlError("Active turn changed; refresh before sending input")
            identity = params.get("requestId") or uuid.uuid4().hex
            if not isinstance(identity, str) or len(identity) > 128:
                raise AgentControlError("Invalid request identity")
            previous = identity in agent.session.receipts
            receipt = await agent.session.enqueue(identity, text, "user")
            if agent.status != "running" and (not previous or (
                receipt["state"] == "accepted" and not receipt.get("started")
            )):
                agent.session.meta["userStopped"] = False
                agent.session.meta["initiator"] = "user"
                receipt["started"] = True
                agent.session.meta["activeInput"] = identity
                try:
                    self.start(agent_id, text)
                except AgentControlError:
                    receipt.pop("started", None)
                    if sum(a.parent_id is not None and a.status == "running" for a in self._agents.values()) < 11:
                        raise
                    self._publish(agent)
            return {"accepted": True, "requestId": identity, "state": receipt["state"]}
        raise AgentControlError(f"Unknown agent operation: {action}")


_CONTROLS: WeakKeyDictionary = WeakKeyDictionary()


def get_agent_control(root_id: str) -> AgentControl:
    """Return only the current loop's control for this root session."""
    if not root_id:
        raise AgentControlError("Agent control requires a root session identity")
    loop = asyncio.get_running_loop()
    controls = _CONTROLS.setdefault(loop, {})
    if root_id not in controls:
        controls[root_id] = AgentControl(root_id)
    return controls[root_id]


def find_live_root_session(root_id: str) -> RunningSession | None:
    """Find a lease-owning root on this loop without creating a control."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    control = _CONTROLS.get(loop, {}).get(root_id)
    if control is None or control._agents[root_id].closing:
        return None
    if control._runtime_lease is None or not control._runtime_lease.is_locked:
        return None
    session = getattr(control.root_context, "session", None)
    if session is None or session.session_id != root_id:
        return None
    folder = getattr(session.openai_session, "session_folder", None)
    if folder is None or control.storage_dir != folder / "managed_agents":
        return None
    return session


async def close_agent_control(root_id: str) -> None:
    controls = _CONTROLS.get(asyncio.get_running_loop(), {})
    control = controls.get(root_id)
    if control is not None:
        await control.shutdown()
        controls.pop(root_id, None)


async def close_loop_agent_controls() -> None:
    """Release the complete runtime when its owning loop shuts down."""
    controls = _CONTROLS.get(asyncio.get_running_loop(), {})
    for root_id in tuple(controls):
        await close_agent_control(root_id)