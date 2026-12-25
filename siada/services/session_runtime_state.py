"""Durable business state and response usage, separate from live resources."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from siada.services.cache_usage import CacheUsage, cache_usage_from_records
from siada.services.response_throughput import CommittedTiming, ResponseTimingSample, publish_throughput
from siada.services.session_storage import SessionStorageError, recover_transaction, session_storage_lock, storage_transaction, write_json
from siada.support.usage_utils import deserialize_usage, serialize_usage

if TYPE_CHECKING:
    from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline


STATE_FILE = "runtime_state.json"
CONTEXT_FIELDS = (
    "todos", "todo_turns_since_write", "todo_turns_since_reminder",
    "hook_pending_input_updates", "pending_reminder_items",
    "pending_hallucination_reminder_items", "pending_repeated_tool_reminder_items",
)


def empty_state(session_id: str) -> dict:
    return {
        "format_version": 1, "session_id": session_id, "state_version": 0,
        "todos": [], "todo_turns_since_write": 0, "todo_turns_since_reminder": 0,
        "hook_pending_input_updates": {}, "pending_notifications": [],
        "pending_reminder_items": [], "pending_hallucination_reminder_items": [],
        "pending_repeated_tool_reminder_items": [], "delivered_notifications": [],
        "usage": None, "usage_records": {}, "request_counters": {}, "context_token_baseline": None,
        "background_tasks": {}, "resume_event": None,
    }


def notification_identity(text: str) -> str:
    """Notification producers embed task identities in their generated text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_state(data: Any, session_id: str) -> dict:
    from siada.tools.todo.models import TodoItem

    try:
        if (not isinstance(data, dict) or data.get("session_id") != session_id
                or type(data.get("format_version")) is not int or data["format_version"] != 1):
            raise ValueError("invalid identity or format")
        for name in ("state_version", "todo_turns_since_write", "todo_turns_since_reminder"):
            if type(data.get(name)) is not int or data[name] < 0:
                raise ValueError(f"invalid {name}")
        if not isinstance(data.get("todos"), list):
            raise ValueError("invalid todos")
        for item in data["todos"]:
            TodoItem.model_validate(item)
        for name in ("pending_notifications", "delivered_notifications"):
            if not isinstance(data.get(name), list) or not all(isinstance(item, str) for item in data[name]):
                raise ValueError(f"invalid {name}")
        for name in ("hook_pending_input_updates", "usage_records", "request_counters"):
            if not isinstance(data.get(name), dict):
                raise ValueError(f"invalid {name}")
        for name in CONTEXT_FIELDS[4:]:
            if not isinstance(data.get(name), list) or not all(isinstance(item, dict) for item in data[name]):
                raise ValueError(f"invalid {name}")
        usage = data.get("usage")
        if usage is not None and (not isinstance(usage, dict) or deserialize_usage(usage) is None):
            raise ValueError("invalid usage")
        tasks = data.get("background_tasks", {})
        if not isinstance(tasks, dict):
            raise ValueError("invalid background tasks")
        for task_id, task in tasks.items():
            if (not isinstance(task_id, str) or not isinstance(task, dict)
                    or task.get("task_id") != task_id
                    or ("agent_id" in task and not isinstance(task["agent_id"], str))
                    or task.get("result_status") not in ("pending", "completed", "failed", "cancelled")
                    or not all(isinstance(task.get(key), str) for key in ("title", "launch_message", "launched_at", "launch_resume_id"))
                    or task.get("notification_status") not in ("none", "pending", "delivered")
                    or (task.get("notification_id") is not None and not isinstance(task["notification_id"], str))
                    or (task.get("notification_text") is not None and not isinstance(task["notification_text"], str))):
                raise ValueError("invalid background task record")
        event = data.get("resume_event")
        if event is not None and (not isinstance(event, dict) or not all(isinstance(event.get(key), str) for key in ("id", "resumed_at"))):
            raise ValueError("invalid resume event")
    except (ValueError, TypeError, KeyError) as error:
        raise SessionStorageError("Invalid structured session state") from error
    # Historical speed aggregates cannot describe the latest response.
    result = copy.deepcopy({
        key: value for key, value in data.items() if key not in {"throughput", "request_throughput"}
    })
    result.setdefault("background_tasks", {})
    result.setdefault("resume_event", None)
    return result


def load_state(folder: Path, session_id: str) -> dict | None:
    with session_storage_lock(folder):
        recover_transaction(folder)
        path = folder / STATE_FILE
        if not path.exists():
            return None
        try:
            return validate_state(json.loads(path.read_bytes()), session_id)
        except (ValueError, OSError) as error:
            raise SessionStorageError("Cannot load structured session state") from error


def capture_context(context) -> dict:
    session = context.session
    from siada.services.file_session import FileSession
    from siada.services.managed_agent_session import ManagedAgentSession

    store = session.state.openai_session
    state = (load_state(store.session_folder, session.session_id)
             if isinstance(store, FileSession) else None) or empty_state(session.session_id)
    if isinstance(store, ManagedAgentSession):
        # Managed parents keep their background launch records in their own context.
        state["background_tasks"] = copy.deepcopy(context.background_tasks)
    for name in CONTEXT_FIELDS:
        value = getattr(context, name)
        state[name] = [item.model_dump() for item in value] if name == "todos" else copy.deepcopy(value)
    state["pending_notifications"] = list(context.hook_pending_contexts)
    # A background result may commit between hook capture and request admission.
    # Preserve its durable outbox entry even before its producer updates the live queue.
    for task in state["background_tasks"].values():
        note = task.get("notification_text")
        if (task.get("notification_status") == "pending" and isinstance(note, str)
                and note not in state["pending_notifications"]):
            state["pending_notifications"].append(note)
    state["goal"] = context.goal.model_dump() if context.goal is not None else None
    context.background_tasks = copy.deepcopy(state["background_tasks"])
    state["resume_event"] = copy.deepcopy(context.resume_event)
    if state["usage"] is None:
        state["usage"] = serialize_usage(session.state.usage)
    return state


def save_context(context) -> None:
    """Persist at business boundaries; stale contexts cannot mutate a resumed session."""
    from siada.services.file_session import FileSession

    session = getattr(context, "session", None)
    store = session.state.openai_session if session is not None else None
    if not isinstance(store, FileSession):
        return
    if store.session_id != session.session_id or getattr(context, "bound_session_id", session.session_id) != session.session_id:
        raise SessionStorageError("Context no longer owns the current session")
    with storage_transaction(store.session_folder):
        current = load_state(store.session_folder, session.session_id) or empty_state(session.session_id)
        if current["resume_event"] != context.resume_event:
            raise SessionStorageError("Context belongs to an earlier session resume")
        snapshot = capture_context(context)
        # Request budget overwrites SessionState.usage on legacy filters; actual
        # response usage is updated only by record_response below.
        snapshot.pop("usage")
        snapshot.pop("goal")
        for name in (*CONTEXT_FIELDS, "pending_notifications"):
            current[name] = snapshot[name]
        current["state_version"] += 1
        write_json(store.session_folder / STATE_FILE, validate_state(current, session.session_id))


def apply_state(context, data: dict) -> None:
    from siada.tools.todo.models import TodoItem

    data = validate_state(data, context.session.session_id)
    for name in CONTEXT_FIELDS:
        value = data[name]
        setattr(context, name, [TodoItem.model_validate(item) for item in value] if name == "todos" else copy.deepcopy(value))
    context.hook_pending_contexts = list(data["pending_notifications"])
    context.background_tasks = copy.deepcopy(data["background_tasks"])
    context.resume_event = copy.deepcopy(data["resume_event"])
    # Rehydrating an agent context is not a session switch or resume.
    restore_response_usage(context.session, data, reset_metrics=False)


def restore_response_usage(session: Any, data: dict | None, *, context_snapshot: dict | None = None,
                           reset_metrics: bool = True) -> None:
    """Restore actual usage and a validated optional anchor before the next run."""
    from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline
    from siada.services.file_session import FileSession
    from siada.foundation.logging import logger

    state = session.state
    state.throughput_run = None
    if reset_metrics:
        state.throughput_turn = None
        state.timed_response_ids.clear()
        state.ttft_samples = []
        publish_throughput(session, restored=True)
    state.usage = deserialize_usage(data.get("usage")) if data is not None else None
    state.cache_usage = cache_usage_from_records(data.get("usage_records", {}).values()) if data is not None else None
    state.context_token_baseline = None
    payload = data.get("context_token_baseline") if data is not None else None
    if payload is None:
        logger.info("[CTX-BUILD][resume] session=%s anchor=missing", session.session_id)
        return
    store = state.openai_session
    if getattr(store, "session_id", session.session_id) != session.session_id:
        logger.info(
            "[CTX-BUILD][resume] session=%s anchor=discarded reason=storage_owner_mismatch",
            session.session_id,
        )
        return
    if context_snapshot is None and isinstance(store, FileSession) and store.has_prepared_context:
        context_snapshot = store.get_context_snapshot_sync()
    if context_snapshot is not None:
        state.context_token_baseline = RequestTokenBaseline.from_dict(
            payload, context_snapshot, state.usage, session_id=session.session_id,
        )
    if state.context_token_baseline is None:
        logger.info(
            "[CTX-BUILD][resume] session=%s anchor=discarded reason=invalid_metadata_or_prefix",
            session.session_id,
        )
    else:
        baseline = state.context_token_baseline
        logger.info(
            "[CTX-BUILD][resume] session=%s anchor=restored restore_generation=%d "
            "prefix_items=%d input_tokens=%d response_tokens=%d baseline_tokens=%d",
            session.session_id, baseline.restore_generation, len(baseline.items),
            baseline.input_tokens, baseline.response_tokens, baseline.context_tokens,
        )


def record_response(context, response, *, identity: str | None = None, baseline: RequestTokenBaseline | None = None,
                    publish: bool = True) -> CommittedTiming | None:
    """Persist actual usage, optionally with an already admitted response anchor.

    The bridge defers live publication when joining a message transaction; only
    its outer transaction can confirm that both response items and anchor committed.
    """
    from agents.models.fake_id import FAKE_RESPONSES_ID
    from siada.services.file_session import FileSession

    session = getattr(context, "session", None)
    store = session.state.openai_session if session is not None else None
    if not isinstance(store, FileSession):
        if publish and session is not None:
            usage = getattr(response, "usage", None)
            details = getattr(usage, "input_tokens_details", None)
            sample = CacheUsage.from_tokens(getattr(usage, "input_tokens", 0), getattr(details, "cached_tokens", 0))
            if sample.prompt_total:
                session.state.cache_usage = (getattr(session.state, "cache_usage", None) or CacheUsage()) + sample
        return
    if context.bound_session_id != session.session_id or store.session_id != session.session_id:
        raise SessionStorageError("Response belongs to a replaced session")
    if baseline is not None and baseline.session_id != session.session_id:
        raise SessionStorageError("Response anchor belongs to another session")
    usage = serialize_usage(response.usage)
    if usage is None:
        raise SessionStorageError("Response usage could not be serialized")
    # Real provider response IDs identify a callback replay, not a logical retry.
    identity = identity or getattr(response, "response_id", None)
    if not identity or identity == FAKE_RESPONSES_ID:
        identity = getattr(response, "_siada_usage_identity", None) or uuid.uuid4().hex
        response._siada_usage_identity = identity
    with storage_transaction(store.session_folder):
        current = load_state(store.session_folder, session.session_id) or empty_state(session.session_id)
        run = getattr(context, "throughput_run", None)
        sample = getattr(response, "_siada_output_sample", None)
        timing = (identity, sample) if (
            run is not None and run.context is context and not getattr(context, "is_subagent", False)
            and run.is_current() and current["resume_event"] == context.resume_event
            and getattr(response, "_siada_output_sample_owner", run) is run
            and isinstance(sample, ResponseTimingSample) and sample.output_tokens == response.usage.output_tokens
        ) else None
        records = current["usage_records"]
        if identity in records and records[identity] != usage:
            raise SessionStorageError("Response identity was reused with different usage")
        records[identity] = usage
        current["usage"] = usage
        current["context_token_baseline"] = baseline.to_dict() if baseline is not None else None
        current["state_version"] += 1
        write_json(store.session_folder / STATE_FILE, validate_state(current, session.session_id))
    # Failed commits retain the previous live usage/anchor as well as the disk pair.
    if publish:
        session.state.usage = response.usage
        session.state.context_token_baseline = baseline
        session.state.cache_usage = cache_usage_from_records(records.values())
        if run is not None:
            run.committed(timing)
    return timing


def commit_request_state(context, delivered: list[str], *, request_identity: str) -> None:
    """Run inside message admission's transaction before clearing live queues."""
    store = context.session.state.openai_session
    current = load_state(store.session_folder, store.session_id) or empty_state(store.session_id)
    if current["resume_event"] != context.resume_event:
        raise SessionStorageError("Request belongs to an earlier session resume")
    snapshot = capture_context(context)
    for name in CONTEXT_FIELDS:
        current[name] = snapshot[name]
    current["pending_notifications"] = list(snapshot["pending_notifications"])
    for text in delivered:
        if text in current["pending_notifications"]:
            current["pending_notifications"].remove(text)
        identity = notification_identity(text)
        if identity not in current["delivered_notifications"]:
            current["delivered_notifications"].append(identity)
        for task in current["background_tasks"].values():
            if task.get("notification_id") == identity:
                task["notification_status"] = "delivered"
    for name in CONTEXT_FIELDS[4:]:
        current[name] = []
    current["request_counters"][request_identity] = {
        "todo_turns_since_write": context.todo_turns_since_write,
        "todo_turns_since_reminder": context.todo_turns_since_reminder,
    }
    current["state_version"] += 1
    write_json(store.session_folder / STATE_FILE, validate_state(current, store.session_id))
    context.background_tasks = copy.deepcopy(current["background_tasks"])


def restore_state(folder: Path, session_id: str, snapshot: dict) -> dict:
    """Restore business state without erasing actual usage or delivery receipts."""
    from siada.services.goal.models import Goal

    saved = validate_state(snapshot, session_id)
    if "goal" not in snapshot:
        raise SessionStorageError("Checkpoint has no structured goal state")
    goal = Goal.model_validate(snapshot["goal"]) if snapshot["goal"] is not None else None
    current = load_state(folder, session_id) or empty_state(session_id)
    saved["state_version"] = current["state_version"] + 1
    saved["usage_records"] = {**saved["usage_records"], **current["usage_records"]}
    saved["delivered_notifications"] = list(dict.fromkeys(
        saved["delivered_notifications"] + current["delivered_notifications"],
    ))
    saved["pending_notifications"] = [text for text in saved["pending_notifications"]
                                      if notification_identity(text) not in saved["delivered_notifications"]]
    saved["request_counters"] = {**saved["request_counters"], **current["request_counters"]}
    # A checkpoint rollback cannot recreate tasks or roll back the current restore event.
    saved["background_tasks"] = {**saved["background_tasks"], **current["background_tasks"]}
    saved["resume_event"] = current["resume_event"]
    write_json(folder / STATE_FILE, saved)
    if goal is None:
        (folder / "goal.json").unlink(missing_ok=True)
    else:
        write_json(folder / "goal.json", goal.model_dump())
    return saved


def stage_notification(context, text: str) -> None:
    """Late background producers must not requeue an already admitted notice."""
    from siada.services.file_session import FileSession

    session = getattr(context, "session", None)
    store = session.state.openai_session if session is not None else None
    if not isinstance(store, FileSession):
        if text not in context.hook_pending_contexts:
            context.hook_pending_contexts.append(text)
        return
    with storage_transaction(store.session_folder):
        state = load_state(store.session_folder, store.session_id) or empty_state(store.session_id)
        if notification_identity(text) in state["delivered_notifications"]:
            return
        if text not in context.hook_pending_contexts:
            context.hook_pending_contexts.append(text)
        save_context(context)


def stage_session_notification(session: Any, text: str) -> None:
    """Stage lifecycle output before a live agent context has been built.

    Restored state takes precedence over a stale live context. Keep the staged
    snapshot in memory on write failure so preparation retries cannot lose it.
    """
    state = session.state
    context = getattr(state, "agent_context", None)
    if context is not None and state.pending_runtime_state is None:
        if getattr(context, "session", None) is not session:
            raise SessionStorageError("Hook context no longer owns the current session")
        stage_notification(context, text)
        return

    from siada.services.file_session import FileSession

    store = state.openai_session
    if isinstance(store, FileSession) and store.session_id != session.session_id:
        raise SessionStorageError("Hook output belongs to a replaced session")
    if isinstance(store, FileSession):
        with storage_transaction(store.session_folder):
            current = (state.pending_runtime_state
                       or load_state(store.session_folder, session.session_id)
                       or empty_state(session.session_id))
            current = validate_state(current, session.session_id)
            current["pending_notifications"].append(text)
            state.pending_runtime_state = current
            current["state_version"] += 1
            write_json(store.session_folder / STATE_FILE, current)
    else:
        current = state.pending_runtime_state or empty_state(session.session_id)
        current["pending_notifications"].append(text)
        state.pending_runtime_state = current


async def stage_session_notification_async(session: Any, text: str) -> None:
    """Finish staging before cancellation releases the turn's ownership lock."""
    import asyncio

    task = asyncio.create_task(asyncio.to_thread(stage_session_notification, session, text))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError
