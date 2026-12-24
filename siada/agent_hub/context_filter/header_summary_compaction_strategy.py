"""
Summarize-and-retain-recent compaction strategy for CLI/TUI sessions.

Summarizes replaced history via LLM and preserves the recent message tail.
The historical module and class names remain for compatibility.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from siada.agent_hub.context_filter.compaction_strategy import (
    CompactionResult,
    CompactionStrategy,
)

if TYPE_CHECKING:
    from siada.models.model_run_config import ModelRunConfig


class SummarizeWithHeaderCompaction(CompactionStrategy):
    """
    Checkpoint-and-recent-history compaction.

    Uses the shared tiered trigger and token-budgeted recent selection.
    Replaces all non-retained messages with an LLM-generated checkpoint,
    followed by the recent message tail, without a fixed first-message header.

    Typically used for CLI / TUI sessions.
    """

    @property
    def preserve_ratio(self) -> float:
        return 0.3

    @property
    def summary_budget_ratio(self) -> float:
        """Max portion of context window for the LLM summarization call.

        Lowered from 0.9 to 0.75 to leave headroom for token estimation
        inaccuracy (tiktoken vs Anthropic native counting) and the extra
        compact system/user prompts appended by call_llm_to_compact().
        """
        return 0.75

    @property
    def keep_budget_ratio(self) -> float:
        """Budget ratio for the kept history portion after compaction."""
        return 0.60

    async def _compact_impl(
        self,
        model_run_config: "ModelRunConfig",
        real_api_messages,
        *,
        fixed_overhead_tokens: int = 0,
        current_instructions: str | None = None,
    ) -> CompactionResult:
        return await self._compact_recent_checkpoint(
            model_run_config, real_api_messages, fixed_overhead_tokens=fixed_overhead_tokens,
            current_instructions=current_instructions,
        )
