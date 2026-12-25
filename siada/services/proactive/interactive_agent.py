"""Configured model decision and the existing coding agent for notebook pages."""

from pathlib import Path
import logging

from siada.services.proactive.journal_prompts import (
    JOURNAL_TASK_PREFIX, interactive_page_code_instructions,
    interactive_page_decision_instructions, interactive_page_input,
)
from siada.services.proactive.production_agent import create_production_context


def journal_page_hooks(*, coding: bool = False):
    """Verify the actual system prompt on every model request, including tool continuations."""
    from agents import AgentHooks
    from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks

    class JournalPageHooks(SiadaAgentHooks if coding else AgentHooks):
        async def on_llm_start(self, context, agent, system_prompt, input_items):
            if not isinstance(system_prompt, str) or not system_prompt.startswith(JOURNAL_TASK_PREFIX):
                raise ValueError("Notebook page requests require the Journal system prefix.")
            logging.getLogger("siada.proactive.interactive").info(
                "Journal system prefix verified for %s", agent.name)
            await super().on_llm_start(context, agent, system_prompt, input_items)

    return JournalPageHooks()


async def decide_interactive_page(data: dict) -> dict:
    from agents import Agent, Runner
    from pydantic import BaseModel, ConfigDict
    from siada.foundation.context import agent_name_scope
    from siada.foundation.log_context import log_scope

    class Decision(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        should_update: bool
        reason: str

    name = "JournalInteractiveDecision"
    _, run_config, context = create_production_context(name, data["work_dir"])
    agent = Agent(name=name, instructions=interactive_page_decision_instructions(), output_type=Decision,
                  hooks=journal_page_hooks())
    with agent_name_scope(name), log_scope(agent=name):
        result = await Runner.run(agent, interactive_page_input(data), context=context,
                                  run_config=run_config, max_turns=1)
    return result.final_output.model_dump()


async def generate_interactive_page(workspace: Path, data: dict) -> None:
    """Extend the normal coding prompt while inheriting model tools and execution hooks."""
    from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
    from siada.foundation.context import agent_name_scope
    from siada.foundation.log_context import log_scope

    class JournalPageCodeAgent(CodeGenAgent):
        async def get_system_prompt(self, run_context):
            base_prompt = await super().get_system_prompt(run_context)
            return interactive_page_code_instructions(base_prompt)

    name = "JournalInteractiveCode"
    _, run_config, context = create_production_context(name, str(workspace))
    context.subagent_enabled = False
    context.memory_tools_enabled = False
    context.max_turns = 36
    # This fresh background session has no checkpoint tracker or persistent
    # history store; the inherited hooks still maintain request-local state.
    agent = JournalPageCodeAgent(name=name, hooks=journal_page_hooks(coding=True))
    with agent_name_scope(name), log_scope(agent=name):
        await agent.run(interactive_page_input(data), context=context, run_config=run_config)