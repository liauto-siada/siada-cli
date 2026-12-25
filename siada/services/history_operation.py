"""Validation for observation-only operations sent by interactive clients."""

from __future__ import annotations

import re
from typing import Any


COMMANDS = frozenset({"clear", "compact", "fork", "restore", "resume", "undo"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_CONFIG_SETTINGS = frozenset({"model", "mode", "effort", "reasoning_effort"})
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "auto", "default"})
_MODES = frozenset({"act", "plan", "code", "ask", "auto"})
_TRANSCRIPT_KINDS = frozenset({"info", "warning", "error", "hook", "slash_command_result", "compaction_notice"})
_EXCLUDED_ECHO_COMMANDS = frozenset({
    "/btw", "/clear", "/diff", "/exit", "/login", "/logout", "/quit", "/resume",
})
_TRANSIENT_TRANSCRIPT_TEXTS = frozenset({"Compacting context..."})
_SENSITIVE_TOKEN_URL = re.compile(r"[?&]token=[A-Za-z0-9._~+/-]+")
MAX_COMMAND_ECHO_LENGTH = 1024
MAX_TRANSCRIPT_CONTENT_LENGTH = 16384
_TRUNCATION_SUFFIX = "\n... [truncated]"

_RULES: dict[str, tuple[dict, dict]] = {
    "ui.prompt_submitted": ({"input_kind": {"text", "multimodal"}}, {"queue_id": None}),
    "ui.steering_submitted": ({"input_kind": {"text", "multimodal"}}, {"queue_id": None}),
    "ui.cancel_requested": ({"target_kind": {"turn", "queue"}}, {"target_id": None, "silent": bool}),
    "ui.permission_decided": ({"permission_request_id": None, "option_id": None}, {}),
    "ui.config_selected": ({"setting": _CONFIG_SETTINGS, "value": None}, {}),
    "ui.command_invoked": ({"command": COMMANDS}, {"target_session_id": None, "checkpoint_id": None}),
    "ui.session_requested": ({"action": {"load", "new", "resume"}}, {"target_session_id": None}),
    "ui.panel_toggled": ({"panel": {"diff", "subagents"}, "open": bool}, {}),
    "ui.subagent_control_requested": (
        {"agent_id": None, "action": {"takeover", "takeOver", "resume", "input", "interrupt", "close", "setMode"}},
        {},
    ),
}


def valid_identifier(value: Any) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _truncate_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    keep = max(0, limit - len(_TRUNCATION_SUFFIX))
    return value[:keep] + _TRUNCATION_SUFFIX


def _command_echo_payload(payload: dict) -> dict | None:
    text = payload.get("text")
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if (
        not stripped
        or not stripped.startswith("/")
        or stripped.startswith("//")
        or stripped.startswith("__LOGIN_CHOICE__:")
    ):
        return None
    from siada.support.slash_commands import _looks_like_filepath

    if _looks_like_filepath(stripped):
        return None
    command = stripped.split(maxsplit=1)[0].lower()
    if command in _EXCLUDED_ECHO_COMMANDS:
        return None
    if _SENSITIVE_TOKEN_URL.search(stripped):
        return None
    return {"text": _truncate_text(stripped, MAX_COMMAND_ECHO_LENGTH)}


def transcript_item_payload(
    kind: Any,
    content: Any,
    *,
    hook_event: Any = None,
    hook_status: Any = None,
    command: Any = None,
    command_id: Any = None,
    error: Any = None,
) -> dict | None:
    """Validate and bound a backend main-transcript display event."""
    if not isinstance(kind, str) or kind not in _TRANSCRIPT_KINDS or not isinstance(content, str):
        return None
    stripped = content.strip()
    if not stripped or stripped in _TRANSIENT_TRANSCRIPT_TEXTS:
        return None
    if _SENSITIVE_TOKEN_URL.search(stripped):
        return None
    clean: dict[str, Any] = {
        "kind": kind,
        "content": _truncate_text(content, MAX_TRANSCRIPT_CONTENT_LENGTH),
    }
    if kind == "hook":
        if isinstance(hook_event, str) and hook_event.strip():
            clean["hook_event"] = hook_event.strip()[:128]
        if isinstance(hook_status, str) and hook_status.strip():
            clean["hook_status"] = hook_status.strip()[:64]
    elif kind == "slash_command_result":
        if isinstance(command, str) and command.strip():
            clean["command"] = command.strip()[:128]
        if valid_identifier(command_id):
            clean["command_id"] = command_id
        if type(error) is bool:
            clean["error"] = error
    return clean


def operation_payload(event_type: Any, payload: Any) -> dict | None:
    """Copy whitelisted metadata fields, never prompt, file, or login content."""
    if not isinstance(event_type, str) or not isinstance(payload, dict):
        return None
    if event_type == "ui.command_echo":
        return _command_echo_payload(payload)
    if event_type not in _RULES:
        return None
    required, optional = _RULES[event_type]
    clean = {}
    for key, rule in {**required, **optional}.items():
        value = payload.get(key)
        if rule is bool:
            valid = type(value) is bool
        elif rule is None:
            valid = valid_identifier(value)
        else:
            valid = isinstance(value, str) and value in rule
        if valid:
            clean[key] = value
        elif key in required:
            return None
    if event_type == "ui.config_selected":
        setting, value = clean["setting"], clean["value"]
        if setting == "model":
            from siada.models.model_base_config import get_model_settings

            if not any(config.model_name == value for config in get_model_settings()):
                return None
        elif value not in (_MODES if setting == "mode" else _EFFORTS):
            return None
    return clean
