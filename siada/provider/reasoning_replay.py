"""Shared reasoning-content replay hook for all Chat Completions providers.

The SDK default (``default_should_replay_reasoning_content``) only replays
reasoning content for DeepSeek models.  This module provides a project-wide
hook that extends the replay to GLM models (e.g. glm-5.1, glm-5.2), Kimi
(e.g. kimi-k3) and Qwen (e.g. kivy-qwen-3.8-max) as well, so that
reasoning/thinking content is preserved across multi-turn tool-call
conversations regardless of which provider is used.

Qwen joins the list because the converter now sends
``preserve_thinking: true`` for Qwen models (DashScope preserved thinking,
the Qwen counterpart of GLM's ``clear_thinking: false``), so their responses
carry reasoning content that must be replayed on subsequent turns.

Usage:
    # In providers that call Converter.items_to_messages directly:
    from siada.provider.reasoning_replay import should_replay_reasoning_content
    Converter.items_to_messages(..., should_replay_reasoning_content=should_replay_reasoning_content)

"""

from __future__ import annotations

from agents.models.reasoning_content_replay import (
    ReasoningContentReplayContext,
    default_should_replay_reasoning_content,
)

# Model-family keywords that require reasoning-content replay in addition to
# the SDK default (DeepSeek).
_REASONING_REPLAY_MODEL_KEYWORDS: tuple[str, ...] = ("glm", "kimi", "qwen")


def is_anthropic_route(*model_names: str | None) -> bool:
    """Recognize direct and provider-qualified Claude/Anthropic model names."""
    return any(
        isinstance(model_name, str)
        and ("claude" in model_name.lower() or "anthropic" in model_name.lower())
        for model_name in model_names
    )


def strip_anthropic_reasoning_items(items: list, *model_names: str | None) -> list:
    """Drop reasoning replay carriers when client-side compaction changes the prefix.

    Anthropic binds signed thinking blocks to the original conversation prefix.
    The Agents SDK reconstructs those blocks from top-level ``reasoning`` items,
    including ``provider_data.thinking_blocks`` and ``encrypted_content``.
    Removing those items at a compaction boundary keeps text and tool history
    while preventing invalid signatures from being replayed. Other model
    families retain their existing reasoning replay behavior.
    """
    if not is_anthropic_route(*model_names):
        return items
    return [
        item for item in items
        if (item.get("type") if isinstance(item, dict) else getattr(item, "type", None)) != "reasoning"
    ]


def should_replay_reasoning_content(context: ReasoningContentReplayContext) -> bool:
    """Decide whether to replay reasoning content into the next assistant message.

    Extends the SDK default (which only replays for DeepSeek) to also replay
    for GLM (e.g. glm-5.1, glm-5.2), Kimi (e.g. kimi-k3) and Qwen
    (e.g. kivy-qwen-3.8-max) models so that reasoning/thinking content is
    preserved across multi-turn tool-call conversations.

    The origin-model check prevents cross-model contamination: reasoning from
    a DeepSeek model will not be replayed into a GLM request, and vice versa.
    """
    model_lower = context.model.lower()
    for keyword in _REASONING_REPLAY_MODEL_KEYWORDS:
        if keyword in model_lower:
            origin_model = context.reasoning.origin_model
            return (
                origin_model is not None and keyword in origin_model.lower()
            ) or context.reasoning.provider_data == {}
    return default_should_replay_reasoning_content(context)
