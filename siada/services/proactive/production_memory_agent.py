"""Model-directed memory retrieval and consolidation before application production."""

from time import perf_counter
from typing import Literal

from siada.foundation.log_context import log_scope
from siada.services.proactive.journal_prompts import (
    production_memory_search_input, production_memory_search_instructions,
)
from siada.services.proactive.production_agent import create_production_context
from siada.services.proactive.production_logging import production_event

MEMORY_SEARCH_TIMEOUT_SECONDS = 180


async def run_production_memory_agent(task: dict, reference: dict) -> str:
    """Run one read-only retrieval agent, allowing multiple searches before its summary."""
    from agents import Agent, Runner, RunContextWrapper, ToolCallOutputItem, function_tool
    from siada.foundation.code_agent_context import CodeAgentContext
    from siada.foundation.context import agent_name_scope
    from siada.services.proactive.work_logging import proactive_work_log
    from siada.tools.memory.memory_tool import SEARCH_MEMORY_DOCS, _search_memory_impl_v2

    # Tool errors are returned to the model by the SDK. Track completion locally
    # so an error transcript followed by a plausible summary cannot pass admission.
    successful_searches = 0

    @function_tool(name_override="search_memory", description_override=SEARCH_MEMORY_DOCS)
    async def search_memory(
        ctx: RunContextWrapper[CodeAgentContext],
        query: str,
        detail_level: Literal["brief", "medium", "detailed"] = "medium",
    ) -> str:
        nonlocal successful_searches
        output = await _search_memory_impl_v2(
            ctx, query, detail_level, raise_on_unavailable=True,
        )
        successful_searches += 1
        return output

    name = "ProductionMemorySearch"
    model, run_config, context = create_production_context(name, task["work_dir"])
    agent = Agent(name=name, instructions=production_memory_search_instructions(), tools=[search_memory])
    started = perf_counter()
    with log_scope(agent=name), agent_name_scope(name):
        production_event("memory_agent_started", task=task)
        async with proactive_work_log(task, model, agent_name=name) as hooks:
            result = await Runner.run(
                agent, production_memory_search_input(task, reference), context=context,
                run_config=run_config, max_turns=12, hooks=hooks,
            )
        summary = result.final_output
        search_calls = sum(isinstance(item, ToolCallOutputItem) for item in result.new_items)
        if not isinstance(summary, str) or not summary.strip() or not search_calls:
            raise ValueError("Memory retrieval must search and return a nonempty consolidated summary.")
        if successful_searches != search_calls:
            raise ValueError("Memory retrieval included an unavailable or failed search.")
        production_event("memory_agent_completed", task=task, search_calls=search_calls,
                         summary_characters=len(summary),
                         duration_seconds=round(perf_counter() - started, 3))
    return summary.strip()