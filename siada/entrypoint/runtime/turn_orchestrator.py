"""ACP turn adapter over shared agent lifecycle and streaming execution.

Controllers own input transport and presentation. AgentControl owns root/child
lifecycle, and AgentTurnRunner owns stream cancellation and iterator cleanup.
"""

from typing import Any, AsyncIterator, Optional

from siada.entrypoint.runtime.turn_event import TurnEvent, translate_stream_events
from siada.services.response_throughput import ThroughputTurn
from siada.services.siada_runner import SiadaRunner
from siada.session.session_models import RunningSession


class TurnOrchestrator:
    """Run one agent turn and translate its stream into surface-neutral TurnEvents."""

    async def run_agent_turn(
        self,
        *,
        session: RunningSession,
        user_input: Any,
        agent_name: str,
        workspace: str,
        extra_mcp_servers: Optional[list[Any]] = None,
        runtime_source: Optional[str] = None,
        throughput_turn: ThroughputTurn | None = None,
    ) -> AsyncIterator[TurnEvent]:
        """Execute ``SiadaRunner.run_agent`` and yield translated TurnEvents.

        The run_agent await happens lazily on the first iteration, so callers
        wrapping this in try/except (e.g. the ACP runtime's browser-record
        failure paths) observe run_agent errors at the same point as before.
        Surfaces that need the raw ``RunResultStreaming`` handle (cancellation
        via ``result.cancel()``, as the terminal and IM paths do) should keep
        calling ``SiadaRunner.run_agent`` directly until cancellation is
        reworked — this method intentionally does not expose the handle.
        """
        kwargs: dict[str, Any] = dict(
            agent_name=agent_name,
            user_input=user_input,
            workspace=workspace,
            session=session,
            stream=True,
        )
        if extra_mcp_servers:
            kwargs["extra_mcp_servers"] = extra_mcp_servers
        if runtime_source is not None:
            kwargs["runtime_source"] = runtime_source
        if throughput_turn is not None:
            kwargs["throughput_turn"] = throughput_turn
        from siada.services.agent_control import get_agent_control
        from siada.services.agent_turn_runner import AgentTurnRunner

        control = get_agent_control(session.session_id)
        async with control.turn(session.session_id) as state:
            result = await SiadaRunner.run_agent(**kwargs)
            async with AgentTurnRunner.events(result) as events:
                async for turn_event in translate_stream_events(events):
                    yield turn_event
            state.result = str(getattr(result, "final_output", None) or "")
