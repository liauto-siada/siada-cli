"""Compatibility exports for centralized notebook production prompts."""

from siada.services.proactive.journal_prompts import (
    goal_task,
    production_input,
    production_instructions,
    review_task,
    topic_task,
)

__all__ = [
    "goal_task",
    "production_input",
    "production_instructions",
    "review_task",
    "topic_task",
]