"""Model-facing controls for existing descendant agents."""

from dataclasses import asdict
from typing import Literal

from agents import RunContextWrapper, function_tool

from siada.foundation.code_agent_context import CodeAgentContext
from siada.services.agent_control import AgentControlError, get_agent_control


@function_tool
async def manage_agent(
    run_ctx: RunContextWrapper[CodeAgentContext],
    action: Literal["list", "send", "message", "wait", "interrupt", "close"],
    agent_id: str = "",
    instruction: str = "",
    timeout: float = 30,
) -> dict:
    """Control agents created by run_subtask within your own descendant tree.

    list returns stable agent ids, status, turn number, result and error.
    send starts a follow-up turn in the same child history; busy agents reject
    input, so wait or interrupt first. wait targets one agent's current turn.
    timeout is in seconds (default 30, range 0–300). Zero reads the status
    immediately. If the wait expires, the agent keeps running and the tool
    returns its current status.
    message queues attributed context without waking an idle agent.
    interrupt stops the target turn; a later send can continue its history.
    close cancels the whole target subtree and releases its history. Closed
    agents cannot restart. You cannot control yourself, ancestors or siblings.
    Use the agent_id returned by run_subtask to address the child immediately.
    The task_id identifies its background completion notification.
    """
    context = run_ctx.context
    if not getattr(context, "subagent_enabled", True):
        return {"error": "Sub-agent control is disabled by configuration"}
    root_id = (
        getattr(context, "root_session_id", None)
        or getattr(context, "session_id", None)
    )
    caller_id = getattr(context, "subagent_self_id", None) or root_id
    try:
        control = get_agent_control(root_id)
        if action == "list":
            return {"agents": control.list_agents(caller_id)}
        control.authorize(caller_id, agent_id)
        if action in {"send", "message"}:
            await control.ensure_loaded(agent_id)
            target = control._get(agent_id)
            if target.status == "closed" or target.closing:
                raise AgentControlError("Agent is closed")
            store = target.session
            if store is not None and (
                action == "message" or store.meta.get("controlMode") == "user"
            ):
                import uuid
                receipt = await store.enqueue(uuid.uuid4().hex, instruction, f"agent:{caller_id}", action == "send")
                return {"agent_id": agent_id, "accepted": True, "state": receipt["state"],
                        "control_mode": store.meta.get("controlMode", "parent")}
            if store is not None and store.meta.get("userStopped"):
                raise AgentControlError("Agent was stopped by the user; explicit user continuation is required")
            if store is not None:
                store.meta["initiator"] = caller_id
                import uuid
                if target.status == "running":
                    raise AgentControlError("Agent is busy")
                receipt = await store.enqueue(uuid.uuid4().hex, instruction, f"agent:{caller_id}")
                receipt["started"] = True
                store.meta["activeInput"] = receipt["id"]
            try:
                task = control.start(agent_id, instruction)
            except AgentControlError:
                if store is not None:
                    store.pending.remove(receipt)
                    receipt["state"] = "rejected"
                    await store.save()
                raise
            from siada.tools.agent.subagent_async import register_background_subtask

            async def result():
                # Session shutdown cancels this waiter and its owned child.
                return await task

            task_id = register_background_subtask(context, result)
            # The reservation exists immediately, before its coroutine starts.
            return {"agent_id": agent_id, "task_id": task_id, "accepted": True}
        if action == "wait":
            return asdict(await control.wait(agent_id, min(max(timeout, 0), 300)))
        if action == "interrupt":
            if getattr(control._get(agent_id).session, "meta", {}).get("controlMode") == "user":
                raise AgentControlError("Agent is under user control")
            return asdict(await control.interrupt(agent_id))
        if action == "close":
            if getattr(control._get(agent_id).session, "meta", {}).get("controlMode") == "user":
                raise AgentControlError("Agent is under user control")
            return asdict(await control.close(agent_id))
        return {"error": f"Unknown action: {action}"}
    except AgentControlError as error:
        return {"error": str(error)}