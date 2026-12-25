"""Renderer for Claude 5.x (Opus 5.5+, Fable/Mythos 5.1+) system prompts."""

from ..models.claude.instructions import CLAUDE_INTRO, build_claude_objective
from ..models.claude.rules import get_claude_rules_section
from ..selection.profiles import PromptProfile
from .builder import render_system_prompt
from .context import SystemPromptContext


def render_claude_system_prompt(
    profile: PromptProfile, context: SystemPromptContext
) -> str:
    intro = CLAUDE_INTRO
    if context.username:
        intro += f"\n\nThe current user is {context.username}."
    rules = get_claude_rules_section(
        context.cwd,
        context.os_name,
        context.home_dir,
        context.interactive_mode,
        model_name=profile.model_name,
    )
    return render_system_prompt(
        intro=intro,
        capabilities=context.capabilities,
        rules=rules,
        objective=build_claude_objective(),
        profile=profile,
        user_memory=context.user_memory,
        preferred_language=context.preferred_language,
        agent_name=context.agent_name,
        skills_section=context.skills_section,
        agents_section=context.agents_section,
    )
