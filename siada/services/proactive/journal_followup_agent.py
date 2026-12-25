"""Run one journal follow-up turn with optional memory retrieval and terminal summary."""

from collections.abc import Callable
from contextlib import aclosing

from siada.services.proactive.journal_prompts import (
    get_journal_followup_agent_instructions, get_journal_image_instruction, journal_input,
)


async def run_journal_followup_agent(
    stage: str, messages: list[dict], current_time: str, *,
    model: str, provider: str, recent_records: list[dict] | None,
    on_question_preview: Callable[[str], None] | None = None,
) -> dict:
    from agents import (
        Agent, ModelSettings, RawResponsesStreamEvent, RunConfig, RunContextWrapper,
        Runner, StopAtTools, function_tool,
    )

    from siada.config.conf_store import get_conf_section
    from siada.foundation.context import agent_name_scope
    from siada.provider.provider_factory import get_provider, resolve_provider_by_model
    from siada.services.input_processor import process_input
    from siada.services.model_wrapper import ModelProviderWrapper
    from siada.services.proactive.business_services.journal import QUESTION_MAX_LENGTH, Question, Summary
    from siada.services.proactive.models import check_time
    from siada.services.proactive.production_references import production_references

    completed_summary: Summary | None = None

    @function_tool(failure_error_function=None)
    def summarize_note(content: str, occurred_time: str | None) -> dict:
        """Return the finished note and its event time as the final result."""
        nonlocal completed_summary
        summary = Summary(content=content, occurred_time=occurred_time)
        check_time(summary.occurred_time)
        completed_summary = summary
        return summary.model_dump()

    tools = [summarize_note]
    memory = {}
    search_enabled = stage == "question" and get_conf_section("memory").get("enabled", True)
    if search_enabled:
        from siada.tools.memory.memory_tool import _search_memory_impl_v2

        memory = (await production_references()).get("memory", {})
        searched = False

        @function_tool(is_enabled=lambda _context, _agent: not searched)
        async def search_memory(context: RunContextWrapper, query: str) -> str:
            """Look up a specific reference in the user's past Siada conversations."""
            nonlocal searched
            if searched or not query.strip():
                return "No memory lookup performed."
            searched = True
            return await _search_memory_impl_v2(context, query, "brief")

        tools.append(search_memory)

    name = "JournalRecording"
    model_input = journal_input(messages, current_time)
    instructions = get_journal_followup_agent_instructions(
        stage, recent_records, memory, search_enabled=search_enabled,
    )
    if isinstance(model_input, list):
        instructions += "\n" + get_journal_image_instruction()
    agent = Agent(
        name=name,
        instructions=instructions,
        tools=tools,
        model_settings=ModelSettings(
            parallel_tool_calls=False,
            tool_choice=summarize_note.name if stage == "summary" else None,
        ),
        tool_use_behavior=StopAtTools(stop_at_tool_names=[summarize_note.name]),
    )
    with agent_name_scope(name):
        run_config = RunConfig(
            model=model,
            model_provider=ModelProviderWrapper(
                get_provider(resolve_provider_by_model(model, provider)),
                input_processor=process_input,
            ),
            tracing_disabled=True,
        )
        if stage == "question":
            result = Runner.run_streamed(
                agent, model_input, run_config=run_config, max_turns=2 if search_enabled else 1,
            )
            preview = ""
            tool_turn = False
            try:
                async with aclosing(result.stream_events()) as events:
                    async for event in events:
                        if on_question_preview is None or not isinstance(event, RawResponsesStreamEvent):
                            continue
                        data = event.data
                        if data.type == "response.created":
                            tool_turn = False
                        elif data.type in {"response.output_item.added", "response.output_item.done"} and (
                            data.item.type == "function_call"
                        ):
                            tool_turn = True
                            if preview:
                                preview = ""
                                on_question_preview(preview)
                        elif (data.type == "response.output_text.delta" and not tool_turn
                              and len(preview) < QUESTION_MAX_LENGTH):
                            preview = (preview + data.delta)[:QUESTION_MAX_LENGTH]
                            on_question_preview(preview)
            finally:
                if not result.is_complete:
                    result.cancel()
        else:
            result = await Runner.run(agent, model_input, run_config=run_config, max_turns=1)
    if completed_summary is not None:
        return completed_summary.model_dump()
    if stage == "summary":
        raise ValueError("The recording agent did not call summarize_note.")
    return Question(question=result.final_output.strip()).model_dump()