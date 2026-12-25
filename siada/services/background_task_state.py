"""Durable launch facts and resume events, separate from live task ownership."""

import copy
import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from filelock import FileLock, Timeout

from siada.services.session_runtime_state import STATE_FILE, empty_state, load_state, notification_identity, validate_state
from siada.services.session_storage import SessionStorageError, storage_transaction, write_json


class ActiveSessionError(SessionStorageError):
    """The saved session still belongs to a live agent runtime."""


def launch_message(task_id: str, agent_id: str | None = None) -> str:
    if agent_id is not None:
        return json.dumps({"agent_id": agent_id, "task_id": task_id})
    return (f"Sub-agent started in the background (task_id={task_id}). "
            "You will be notified with its summary once it completes — "
            "continue with other work in the meantime.")


def _store(context: Any) -> Any:
    from siada.services.file_session import FileSession

    session = getattr(context, "session", None)
    store = session.state.openai_session if session is not None else None
    if not isinstance(store, FileSession):
        return None
    if store.session_id != session.session_id or getattr(context, "bound_session_id", session.session_id) != session.session_id:
        raise SessionStorageError("Background task no longer owns the current session")
    return store


def record_launch(context: Any, task_id: str, instruction: str, agent_id: str | None = None) -> None:
    from siada.tools.agent.sub_agent_notifier import make_title

    event = getattr(context, "resume_event", None)
    record = {
        "task_id": task_id, "title": make_title(instruction), "launch_message": launch_message(task_id, agent_id),
        "launched_at": datetime.now(timezone.utc).isoformat(),
        "launch_resume_id": event["id"] if event else "initial",
        "result_status": "pending", "notification_status": "none", "notification_id": None, "notification_text": None,
    }
    if agent_id is not None:
        record["agent_id"] = agent_id
    store = _store(context)
    if store is None:
        tasks = copy.deepcopy(getattr(context, "background_tasks", {}))
        if task_id in tasks:
            raise SessionStorageError("Background task identity already exists")
        tasks[task_id] = record
    else:
        with storage_transaction(store.session_folder):
            state = load_state(store.session_folder, store.session_id) or empty_state(store.session_id)
            if state["resume_event"] != event:
                raise SessionStorageError("Background launch belongs to an earlier session resume")
            if task_id in state["background_tasks"]:
                raise SessionStorageError("Background task identity already exists")
            state["background_tasks"][task_id] = record
            state["state_version"] += 1
            write_json(store.session_folder / STATE_FILE, validate_state(state, store.session_id))
            tasks = state["background_tasks"]
    context.background_tasks = copy.deepcopy(tasks)


def record_result(context: Any, task_id: str, status: str, note: str) -> None:
    """Keep result identity until the existing notification admission confirms delivery."""
    store = _store(context)

    def update(tasks: dict) -> None:
        record = tasks.get(task_id)
        if record is None:
            raise SessionStorageError("Background task has no launch record")
        record.update(result_status=status, notification_status="pending", notification_id=notification_identity(note), notification_text=note)

    if store is None:
        tasks = copy.deepcopy(getattr(context, "background_tasks", {}))
        update(tasks)
    else:
        with storage_transaction(store.session_folder):
            state = load_state(store.session_folder, store.session_id) or empty_state(store.session_id)
            if state["resume_event"] != getattr(context, "resume_event", None):
                raise SessionStorageError("Background result belongs to an earlier session resume")
            update(state["background_tasks"])
            if note not in state["pending_notifications"]:
                state["pending_notifications"].append(note)
            state["state_version"] += 1
            write_json(store.session_folder / STATE_FILE, validate_state(state, store.session_id))
            tasks = state["background_tasks"]
    context.background_tasks = copy.deepcopy(tasks)


def stage_resume(store: Any, state: dict, *, migrate_jsonl: bool = False) -> tuple[dict, str]:
    """Record a restore event without recreating or claiming ownership of old tasks."""
    event = {"id": uuid4().hex, "resumed_at": datetime.now(timezone.utc).isoformat()}
    note = (
        f"[Session resume notice] resume_id={event['id']}\n"
        "# Session Resumed\n"
        "This session has been resumed from saved history and business state. "
        "Resume did not recreate background sub-agents, processes, terminals, or connections. "
        "Earlier task IDs and running states are historical records, not proof of current execution. "
        "Old background tasks may no longer execute or send completion notifications; do not wait "
        "indefinitely based on an earlier launch message. Review saved results and verify current "
        "availability before deciding whether further work is needed. Do not automatically restart "
        "tasks or repeat completed operations; current permissions and explicit requests still apply."
    )

    def update(current: dict) -> dict:
        current["resume_event"] = event
        current["pending_notifications"].append(note)
        current["state_version"] += 1
        return validate_state(current, current["session_id"])

    if store is None:
        return update(copy.deepcopy(state)), note
    # The live tree uses this lease. Updating resume_event while it owns the
    # lease would invalidate its in-flight background completions.
    directory = store.session_folder / "managed_agents"
    directory.mkdir(parents=True, exist_ok=True)
    lease = FileLock(str(directory / ".runtime.lease"))
    try:
        lease.acquire(timeout=0)
    except Timeout as exc:
        raise ActiveSessionError(
            "This session is active in another Siada process. Return to its original window to continue."
        ) from exc
    try:
        with storage_transaction(store.session_folder):
            if migrate_jsonl:
                store.migrate_to_jsonl_sync()
            current = load_state(store.session_folder, store.session_id) or empty_state(store.session_id)
            current = update(current)
            write_json(store.session_folder / STATE_FILE, current)
            return current, note
    finally:
        lease.release()


def consume_resume_event(context: Any) -> None:
    """Support direct SDK bridge callers that bypass SiadaRunner preparation."""
    from siada.services.session_runtime_state import apply_state, save_context

    session = getattr(context, "session", None)
    note = getattr(getattr(session, "state", None), "pending_session_resume_note", None)
    if not isinstance(note, str):
        store = _store(context)
        if store is not None:
            state = load_state(store.session_folder, store.session_id)
            if state is not None:
                if state["resume_event"] != getattr(context, "resume_event", None):
                    raise SessionStorageError("Request context belongs to an earlier session resume")
                context.background_tasks = copy.deepcopy(state["background_tasks"])
                for task in state["background_tasks"].values():
                    text = task.get("notification_text")
                    if (task.get("notification_status") == "pending" and isinstance(text, str)
                            and text not in context.hook_pending_contexts):
                        context.hook_pending_contexts.append(text)
        return
    state = session.state.pending_runtime_state
    if state is not None:
        apply_state(context, state)
    if note not in context.hook_pending_contexts:
        context.hook_pending_contexts.append(note)
    save_context(context)
    session.state.pending_runtime_state = None
    session.state.pending_session_resume_note = None
