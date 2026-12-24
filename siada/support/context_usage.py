"""Publish committed context-window usage to interactive frontends."""

import time
from types import SimpleNamespace
from typing import Any

from siada.agent_hub.context_filter.utils import calculate_tokens
from siada.foundation.logging import logger
from siada.provider.token_counting import context_token_counting_info


def publish_restored_context_usage(session: Any, session_data: Any) -> None:
    """Estimate restored effective messages without preparing a model request.

    Dynamic instructions and tool schemas are not yet assembled on resume.
    This display-only estimate leaves actual usage and admission anchors intact.
    """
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
        context_max = model_config.context_window
        send({
            "type": "token_usage",
            "context_size": context_size,
            "context_max": context_max,
            "message": f"{context_size:,} / {context_max:,} tokens",
            "timestamp": time.time(),
        })
    except Exception as error:
        logger.warning("Failed to publish committed context usage: %s", error)
