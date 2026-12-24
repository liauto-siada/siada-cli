from typing import Any

from agents import Agent, ModelResponse, AgentHooks, TContext, RunContextWrapper
from siada.foundation.code_agent_context import CodeAgentContext


class ContextTrackProcessor(AgentHooks):
    """
    Processor for tracking message history during agent execution.
    
    This processor manages the message history in the task_message_state,
    resetting it before LLM calls and adding new messages after responses.
    """

    async def on_agent_start(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
    ) -> None:
        """No-op — defined so `SiadaAgentHooks`'s composite delegation
        (which calls `processor.on_agent_start(...)` on every processor)
        doesn't raise AttributeError."""
        pass

    async def on_agent_end(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        output: Any,
    ) -> None:
        """No-op — see `on_agent_start`."""
        pass

    async def on_llm_end(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        response: ModelResponse,
    ) -> None:
        """Called immediately after the LLM call returns for this agent."""
        
        # Add response messages to the message history
        input_items = response.to_input_items()
        siada_context = context.context
        if siada_context.session is None:
            return
        if getattr(siada_context, "runtime_session", None) is None:
            siada_context.session.state.task_message_state.add_messages(messages=input_items)
        import asyncio
        from siada.services.cache_usage import publish_main_cache_usage
        from siada.services.session_runtime_state import record_response, save_context

        await asyncio.to_thread(record_response, siada_context, response)
        siada_context.session.state.usage = response.usage
        await asyncio.to_thread(save_context, siada_context)
        runtime = getattr(siada_context, "runtime_session", None)
        if runtime is not None:
            await runtime.response_received(response)
        publish_main_cache_usage(siada_context.session)
