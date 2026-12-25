"""Host-owned agent operations shared by terminal and ACP transports."""

import asyncio

from siada.services.agent_control import AgentControlError, get_agent_control


async def dispatch_agent_request(context, params: dict) -> dict:
    root_id = context.root_session_id or context.session_id
    if params.get("rootId") != root_id:
        raise AgentControlError("Agent request belongs to a different root session")
    agent_id = params.get("agentId") or root_id
    if not isinstance(agent_id, str):
        raise AgentControlError("Invalid agent identity")
    control = get_agent_control(root_id)
    control.bind_root(context)
    action = params.get("action")
    if action == "input":
        text = params.get("text")
        if text == "/model":
            from siada.services.model_info_service import ModelInfoService

            models = await asyncio.to_thread(ModelInfoService.get_selectable_model_names)
            control.emit("ui/showModelSelector", {
                "models": models,
                "currentModel": control.view(agent_id).get("nextModel"),
                "modelNotes": ModelInfoService.get_model_notes(),
            })
            return {"accepted": True, "selector": "model"}
        if isinstance(text, str) and text.startswith("/model "):
            return await control.user_request("model", agent_id, model=text[7:].strip())
        if isinstance(text, str) and text.startswith("/"):
            raise AgentControlError("Use the parent session for commands other than /model")
    options = {key: value for key, value in params.items() if key not in {"action", "agentId", "rootId"}}
    return await control.user_request(action, agent_id, **options)