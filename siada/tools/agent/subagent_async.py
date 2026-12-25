"""
Background-task registry for ``run_subtask`` runs.

After launch admission, ``run_subtask`` returns to the parent. This module
owns the resulting ``asyncio.Task`` for the rest of its lifetime:

- ``register_background_subtask`` wraps the sub-agent coroutine, creates the
  task, and tracks it under the parent session's id so an unfinished task is
  never silently lost.
- On completion (success or failure), the wrapper stages a short notification
  message into the parent's ``CodeAgentContext.hook_pending_contexts`` — the
  same queue ``SiadaRunHooks.on_llm_start`` already drains into the next LLM
  call as a system message (see ``siada/agent_hub/hooks/siada_run_hooks.py``).
  This is how the parent agent "hears back" from the sub-agent without any
  new injection machinery.
- ``shutdown_session_background_subtasks`` drains (or cancels, on timeout)
  every task still tracked for a session — called at session end so no task
  is left dangling when the process exits. Mirrors the same
  register/shutdown shape already used by
  ``siada.services.memory.memory_update.registry`` for the pre-compaction
  memory scheduler.
- ``register_session_wakeup`` lets the interaction layer (Controller) attach a
  per-session callback that fires the moment a background task's completion
  note has been staged. Without it, a task that finishes *after* the parent's
  turn has ended would sit in ``hook_pending_contexts`` until the user's next
  message triggers the next LLM call; the wakeup lets the idle input loop
  break out immediately and auto-inject the result as a continuation turn.
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, Set

from siada.foundation.logging import logger

if TYPE_CHECKING:
    from siada.foundation.code_agent_context import CodeAgentContext


# session_id -> {task_id -> asyncio.Task}. Module-private; access only via
# the functions below.
_SESSION_TASKS: Dict[str, Dict[str, "asyncio.Task"]] = {}
# Launch admission is separate from completion; futures carry errors as values.
_SESSION_LAUNCHES: Dict[str, Dict[str, "asyncio.Future"]] = {}

# session_id -> wakeup callback. Invoked (best-effort) right after a
# background task's completion note is staged, from the task's own thread
# (ConversationTurn's dedicated loop) — callbacks must be thread-safe and
# non-blocking. Guarded by _SESSION_WAKEUP_LOCK: registration happens on the
# main (Controller) thread while firing happens on the dedicated-loop thread.
_SESSION_WAKEUP: Dict[str, Callable[[], None]] = {}
_SESSION_WAKEUP_LOCK = threading.Lock()


def register_session_wakeup(session_id: str, callback: Callable[[], None]) -> None:
    """Register (or replace) the wakeup callback fired when any of this
    session's background sub-agent tasks stages its completion note."""
    with _SESSION_WAKEUP_LOCK:
        _SESSION_WAKEUP[session_id] = callback


def unregister_session_wakeup(session_id: str) -> None:
    """Remove the wakeup callback for a session (session end / teardown)."""
    with _SESSION_WAKEUP_LOCK:
        _SESSION_WAKEUP.pop(session_id, None)


def _fire_session_wakeup(session_id: str) -> None:
    """Invoke the registered wakeup callback, if any. Never raises — a broken
    callback must not kill the background task that just completed."""
    with _SESSION_WAKEUP_LOCK:
        callback = _SESSION_WAKEUP.get(session_id)
    if callback is None:
        return
    try:
        callback()
    except Exception as e:
        logger.warning(
            "[subagent_async] session=%s wakeup callback failed: %s", session_id, e
        )


def _tasks_for_session(session_id: str) -> Dict[str, "asyncio.Task"]:
    return _SESSION_TASKS.setdefault(session_id, {})


def background_session_id(agent_context: "CodeAgentContext") -> str:
    """A nested caller owns its launches even when borrowing the root session."""
    child_id = getattr(agent_context, "subagent_self_id", None)
    if isinstance(child_id, str) and child_id:
        return child_id
    return agent_context.session_id or "unknown-session"


@dataclass(frozen=True)
class ManagedAgentLaunch:
    """A single child's identity and first-turn admission result on its owning loop."""

    agent_id: str
    ready: asyncio.Future[BaseException | None]


def register_background_subtask(
    agent_context: "CodeAgentContext",
    run_coro_factory: Callable[[], Awaitable[str]],
    *, instruction: str = "", on_launch_failure: Callable[[], None] | None = None,
    launch: ManagedAgentLaunch | None = None,
) -> str:
    """Schedule a sub-agent run in the background and return its task id.

    Args:
        agent_context: The PARENT agent's CodeAgentContext. Its
            ``hook_pending_contexts`` list receives the completion
            notification; its ``session_id`` is the tracking key.
        run_coro_factory: Zero-arg callable returning the awaitable that
            actually executes the sub-agent (typically a closure over
            ``run_subtask_impl(...)``). Deferred (not a bare coroutine) so
            the coroutine object is only created inside the task, avoiding
            "coroutine was never awaited" warnings if scheduling itself
            somehow fails.

    Returns:
        A short task id the parent (and, if surfaced, the model) can use to
        refer to this background run.
    """
    task_id = uuid.uuid4().hex[:8]
    session_id = background_session_id(agent_context)
    if task_id in _SESSION_TASKS.get(session_id, {}):
        raise RuntimeError("Background task identity already exists")
    ready = launch.ready if launch else asyncio.get_running_loop().create_future()

    async def persist(function: Callable[..., None], *args: Any) -> None:
        from siada.services.file_session import FileSession

        session = getattr(agent_context, "session", None)
        store = session.state.openai_session if session is not None else None
        if isinstance(store, FileSession):
            # Cancellation must not race a still-running disk write.
            write = asyncio.create_task(asyncio.to_thread(function, agent_context, *args))
            cancelled = None
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError as error:
                    cancelled = cancelled or error
            write.result()
            if cancelled is not None:
                raise cancelled
        else:
            function(agent_context, *args)

    async def _wrapped() -> None:
        from siada.services.background_task_state import record_launch, record_result

        try:
            await persist(record_launch, task_id, instruction, launch.agent_id if launch else None)
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError) and task_id in getattr(agent_context, "background_tasks", {}):
                try:
                    await persist(record_result, task_id, "cancelled", f"[Background sub-agent task {task_id} cancelled before execution]")
                except Exception as storage_error:
                    logger.warning("[subagent_async] cancelled launch state failed: %s", type(storage_error).__name__)
            ready.set_result(error)
            if on_launch_failure is not None:
                on_launch_failure()
            logger.warning("[subagent_async] launch admission failed: %s", type(error).__name__)
            return
        if launch is None:
            ready.set_result(None)
        try:
            summary = await run_coro_factory()
            if not ready.done():
                raise RuntimeError("Sub-agent finished before its first turn was admitted")
            status = "completed"
            note = (
                f"[Background sub-agent task {task_id} completed]\n{summary}"
            )
            logger.info(
                "[subagent_async] task=%s session=%s completed, summary_len=%d",
                task_id, session_id, len(summary or ""),
            )
        except asyncio.CancelledError as error:
            if not ready.done():
                ready.set_result(error)
            logger.info("[subagent_async] task=%s session=%s cancelled", task_id, session_id)
            note = f"[Background sub-agent task {task_id} cancelled]"
            await persist(record_result, task_id, "cancelled", note)
            raise
        except Exception as e:
            if not ready.done():
                ready.set_result(e)
            status = "failed"
            note = f"[Background sub-agent task {task_id} failed]\n{type(e).__name__}: {e}"
            logger.warning(
                "[subagent_async] task=%s session=%s failed: %s", task_id, session_id, e
            )
        except BaseException as error:
            if not ready.done():
                ready.set_result(error)
            raise

        # Stage the completion note for the parent's next LLM call. Best
        # effort: a context that has since been torn down (e.g. process
        # exiting) must not raise out of the background task.
        try:
            current_id = background_session_id(agent_context)
            if current_id != session_id:
                logger.warning("[subagent_async] completion belongs to a replaced session: %s", session_id)
                return
            await persist(record_result, task_id, status, note)
            from siada.services.session_runtime_state import stage_notification
            if getattr(agent_context, "is_subagent", False):
                # A child may borrow the root's configuration session. Its
                # notification queue still belongs to its own retained context.
                agent_context.hook_pending_contexts.append(note)
                store = getattr(getattr(agent_context, "session", None), "openai_session", None)
                from siada.services.managed_agent_session import ManagedAgentSession
                if isinstance(store, ManagedAgentSession):
                    from siada.services.session_runtime_state import capture_context
                    store.context_state = capture_context(agent_context)
                    await store.save()
            elif agent_context.session is None:
                stage_notification(agent_context, note)
            else:
                await asyncio.to_thread(stage_notification, agent_context, note)
        except Exception as e:
            logger.warning(
                "[subagent_async] task=%s failed to stage completion note: %s",
                task_id, e,
            )

        # Wake the (possibly idle) input loop so the staged note can be
        # injected as an auto-continuation turn immediately, instead of
        # waiting for the user's next message. Fired strictly AFTER staging
        # so a woken loop that drains the queue always sees the note.
        _fire_session_wakeup(session_id)

    task = asyncio.create_task(_wrapped(), name=f"run_subtask-async-{task_id}")
    tasks = _tasks_for_session(session_id)
    tasks[task_id] = task
    _SESSION_LAUNCHES.setdefault(session_id, {})[task_id] = ready

    def _cleanup(_task: "asyncio.Task", *, _tid=task_id, _sid=session_id) -> None:
        if not ready.done():
            ready.set_result(asyncio.CancelledError("Background launch was cancelled"))
            if on_launch_failure is not None:
                on_launch_failure()
        owned = _SESSION_TASKS.get(_sid)
        if owned is not None:
            owned.pop(_tid, None)
            if not owned:
                _SESSION_TASKS.pop(_sid, None)
        _SESSION_LAUNCHES.get(_sid, {}).pop(_tid, None)
        if not _SESSION_LAUNCHES.get(_sid):
            _SESSION_LAUNCHES.pop(_sid, None)
        if not _task.cancelled() and _task.exception() is not None:
            logger.warning("[subagent_async] task cleanup observed failure: %s", type(_task.exception()).__name__)

    task.add_done_callback(_cleanup)

    logger.info(
        "[subagent_async] task=%s session=%s scheduled in background",
        task_id, session_id,
    )
    return task_id


async def wait_for_background_launch(session_id: str, task_id: str) -> None:
    """Wait for admission and drain this launch if its caller is cancelled."""
    ready = _SESSION_LAUNCHES.get(session_id, {}).get(task_id)
    if ready is None:
        raise RuntimeError("Background launch has no admission receipt")
    task = _SESSION_TASKS.get(session_id, {}).get(task_id)
    try:
        error = await asyncio.shield(ready)
    except asyncio.CancelledError:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise
    if error is not None:
        raise error


async def shutdown_session_background_subtasks(
    session_id: str, timeout: float = 30.0
) -> None:
    """Await (or cancel, on timeout) every background sub-agent task for a session.

    Call this at session end so a still-running ``async=True`` sub-agent is
    never silently dropped. Safe to call even when there are no tracked
    tasks (no-op).
    """
    tasks_map = _SESSION_TASKS.pop(session_id, None)
    if not tasks_map:
        return

    pending = list(tasks_map.values())
    try:
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True), timeout=timeout
        )
    except asyncio.TimeoutError:
        cancelled = 0
        for t in pending:
            if not t.done():
                t.cancel()
                cancelled += 1
        logger.warning(
            "[subagent_async] shutdown timeout (%ss) for session=%s; cancelled %d pending task(s)",
            timeout, session_id, cancelled,
        )


async def shutdown_loop_background_subtasks() -> None:
    """Cancel and drain registered descendants belonging to this runtime loop.

    Session ids alone are not loop ownership: a process can host multiple IM
    controllers and temporary cron loops. Never await a foreign loop's tasks.
    """
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    while True:
        pending = [
            task
            for tasks in tuple(_SESSION_TASKS.values())
            for task in tuple(tasks.values())
            if task is not current and task.get_loop() is loop and not task.done()
        ]
        if not pending:
            from siada.services.agent_control import close_loop_agent_controls
            await close_loop_agent_controls()
            return
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def wait_for_session_background_subtasks(
    session_id: str, timeout: float = 30.0
) -> bool:
    """Wait up to ``timeout`` seconds for a session's pending background
    sub-agent tasks to finish, WITHOUT cancelling them on timeout.

    Used when a conversation turn's model output looks like a final,
    no-more-tool-calls completion while background ``run_subtask``
    tasks are still outstanding (see ``Controller._maybe_await_background_subtask_summary``):
    give the tasks a bounded grace period to land their real result before
    deciding whether to hand control back to the user or inject an
    auto-continuation turn with their summaries.

    Deliberately does NOT use ``asyncio.wait_for(asyncio.gather(...), ...)``
    like ``shutdown_session_background_subtasks`` does -- ``wait_for``
    cancels its awaited future (here, the ``gather``, which cancels all its
    children) on timeout, which would kill still-useful in-progress work
    just because this particular caller stopped waiting. Polls ``done()``
    instead so a timeout here only means "stop waiting", never "cancel".

    Must be called on the event loop the tasks were created on (same
    requirement as ``shutdown_session_background_subtasks``).

    Returns:
        True if there was nothing to wait for, or everything finished within
        ``timeout``. False if one or more tasks are still running when the
        deadline is reached (they are left running, untouched).
    """
    tasks_map = _SESSION_TASKS.get(session_id)
    if not tasks_map:
        return True

    pending = list(tasks_map.values())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if all(t.done() for t in pending):
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.1, remaining))


def has_pending_background_subtasks(session_id: str) -> bool:
    """Return True if `session_id` still has unfinished background sub-agent tasks."""
    tasks_map = _SESSION_TASKS.get(session_id)
    return bool(tasks_map)


def cancel_session_background_subtasks(session_id: str) -> int:
    """Request cancellation of every background sub-agent task for a session.

    Unlike ``shutdown_session_background_subtasks`` (async, awaits/cancels
    from *within* the owning event loop), this is a plain sync function safe
    to call from a **different thread** than the one running the tasks —
    e.g. the main thread handling a Ctrl+C while the tasks live on
    ``ConversationTurn``'s dedicated background-loop thread. Calling
    ``task.cancel()`` directly from another thread is not thread-safe (the
    task's internal state is only safe to mutate on its own loop), so this
    schedules the cancellation via ``loop.call_soon_threadsafe`` instead of
    cancelling immediately in-line.

    Does not wait for the tasks to actually finish cancelling; the tasks'
    own ``done_callback`` (registered in ``register_background_subtask``)
    still fires normally and removes them from the registry once they do.

    Returns:
        The number of tasks for which cancellation was requested.
    """
    tasks_map = _SESSION_TASKS.get(session_id)
    if not tasks_map:
        return 0

    requested = 0
    for task_id, task in list(tasks_map.items()):
        if task.done():
            continue
        try:
            loop = task.get_loop()
            loop.call_soon_threadsafe(task.cancel)
            requested += 1
        except Exception as e:
            logger.warning(
                "[subagent_async] task=%s session=%s failed to request cancellation: %s",
                task_id, session_id, e,
            )

    if requested:
        logger.info(
            "[subagent_async] requested cancellation of %d background task(s) for session=%s",
            requested, session_id,
        )
    return requested
