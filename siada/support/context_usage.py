"""Publish committed context-window usage to interactive frontends."""

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline
from siada.agent_hub.context_filter.utils import calculate_tokens
from siada.foundation.logging import logger
from siada.provider.token_counting import context_token_counting_info


def publish_restored_context_usage(session: Any, session_data: Any) -> None:
    """Display restored context usage without preparing a model request."""
    config = session.siada_config
    if getattr(getattr(config, "io", None), "acp_enabled", False) is not True:
        return
    try:
        from siada.services.file_session import FileSession

        if session_data.session_id != session.session_id:
            raise ValueError("Restored context usage belongs to another session")
        store = session.state.openai_session
        snapshot = session_data.context_snapshot
        if isinstance(store, FileSession):
            if store.session_id != session.session_id:
                raise ValueError("Restored context storage belongs to another session")
            if store.has_prepared_context:
                snapshot = store.get_context_snapshot_sync()
        if snapshot is not None:
            if snapshot.get("session_id") != session.session_id:
                raise ValueError("Restored context snapshot belongs to another session")
            messages = snapshot["items"]
        else:
            task_state = session.state.task_message_state
            native = [item for item in task_state.get_messages() if not item.get("_injected")]
            messages = task_state.get_real_messages()
            index = task_state.get_real_message_last_index()
            if messages:
                if 0 <= index < len(native):
                    messages = messages + native[index + 1:]
            else:
                messages = native
        context = SimpleNamespace(session=session, model_run_config=config.llm_config)
        baseline = getattr(session.state, "context_token_baseline", None)
        if snapshot is not None and isinstance(baseline, RequestTokenBaseline):
            count = len(baseline.items)
            saved_model = session_data.metadata.get("model_name")
            if (baseline.session_id == session.session_id
                    and baseline.restore_generation == snapshot.get("restore_generation", 0)
                    and (not saved_model or saved_model == config.llm_config.model_name)
                    and messages[:count] == baseline.items):
                send = getattr(config.io, "_send_lifecycle_event", None)
                if callable(send):
                    context_size = baseline.context_tokens
                    if len(messages) > count:
                        info = context_token_counting_info(context)
                        context_size += calculate_tokens(
                            info.model_name or config.llm_config.model_name,
                            messages[count:], counting_info=info,
                        )
                    _send_context_usage(send, config.llm_config, context_size)
                return
        publish_context_usage(context, messages, instructions=None)
    except Exception as error:
        logger.warning("Failed to publish restored context usage: %s", error)


def publish_context_usage(
    context: Any,
    messages: list[dict],
    *,
    instructions: str | None,
    tools: Any = None,
) -> None:
    """Send a local estimate after a context rewrite or session restoration.

    The next provider response still supplies the authoritative usage update.
    Notification and estimation failures must not affect the committed context.
    """
    try:
        session = getattr(context, "session", None)
        config = getattr(session, "siada_config", None)
        io = getattr(config, "io", None)
        if getattr(io, "acp_enabled", False) is not True:
            return
        send = getattr(io, "_send_lifecycle_event", None)
        if not callable(send):
            return

        model_config = context.model_run_config
        counting_info = context_token_counting_info(context)
        model_name = counting_info.model_name or model_config.model_name
        context_size = calculate_tokens(
            model_name, messages, tools=tools, counting_info=counting_info,
        )
        context_size += calculate_tokens(
            model_name, instructions or "", counting_info=counting_info,
        )
        _send_context_usage(send, model_config, context_size)
    except Exception as error:
        logger.warning("Failed to publish committed context usage: %s", error)


def _send_context_usage(send: Callable[[dict], Any], model_config: Any, context_size: int) -> None:
    context_max = model_config.context_window
    send({
        "type": "token_usage",
        "context_size": context_size,
        "context_max": context_max,
        "message": f"{context_size:,} / {context_max:,} tokens",
        "timestamp": time.time(),
    })
