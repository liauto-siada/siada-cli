"""Standalone completion using the active model configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from siada.foundation.context import LLM_CONFIG, get_context_var

if TYPE_CHECKING:
    from agents import ModelResponse


async def simple_completion(prompt: str, *, agent_name: str | None = None, **kwargs: Any) -> ModelResponse:
    from siada.provider.one_shot import one_shot_completion

    config = get_context_var(LLM_CONFIG)
    kwargs.update(model=config.model_name, provider=config.provider)
    return await one_shot_completion(prompt, agent_name=agent_name, **kwargs)