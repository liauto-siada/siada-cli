"""
run_subtask tool

Launches a SubTaskAgent with a clean context window to execute a bounded task.

The whole feature is gated behind the ``sub_agent.enabled`` master switch
(conf.yaml, default true): when it is off, ``CodeGenAgent`` never puts this
tool in the agent's tool list, the matching capability bullet is dropped from
the system prompt, and this module's own entry point rejects any call that
still reaches it (see the ``subagent_enabled`` check in ``run_subtask``).

Every launch runs in the background. The tool acknowledges launch admission;
the parent receives the summary through the session's notification queue.
``fork`` controls whether a generic child inherits the parent's prompt, tools
and history. Named agents use their own definition.
"""
import asyncio
import copy
from collections.abc import Callable
from dataclasses import dataclass
from inspect import getattr_static
from typing import Any, AsyncIterator, Optional

from contextlib import AsyncExitStack, aclosing
from pathlib import Path

from agents import RunContextWrapper, RunConfig, RunResultStreaming, FunctionTool, function_tool, RunItemStreamEvent, RawResponsesStreamEvent, ToolOutputText, ToolOutputImage
from siada.foundation.agent_logging import LoggingRunner as Runner
from agents.items import ToolCallItem, ToolCallOutputItem, MessageOutputItem, ReasoningItem
from agents.tracing import trace as agent_trace

from siada.agent_hub.coder.sub_task_agent import SubTaskAgent, _build_default_tools
from siada.agent_hub.coder.prompt.selection.model_features import is_gpt6_or_newer_model
from siada.agent_hub.coder.prompt.selection.profiles import PromptFamily, resolve_prompt_profile
from siada.foundation.code_agent_context import CodeAgentContext
from siada.foundation.logging import logger as logging
from siada.foundation.setting import settings
from siada.foundation.tool_arguments import is_null_placeholder
from siada.models.model_run_config import ModelRunConfig
from siada.provider.retry import MissingFinalResponseError, is_retryable_model_error
from siada.provider.token_counting import token_counting_info_from_config
from siada.services.agents import (
    UserAgentDefinition,
    filter_tools_for_agent,
    get_agent_definition,
    load_agents_for_cwd,
    load_preloaded_skills,
    open_agent_mcp_servers,
)
from siada.services.cache_usage import CacheUsage, publish_cache_usage
from siada.services.sub_agent_run_config import (
    SubAgentRunConfig,
    adapt_fork_tools_for_effective_model,
    build_sub_agent_run_config,
)
from siada.tools.agent.subagent_async import (
    ManagedAgentLaunch,
    background_session_id,
    register_background_subtask,
    wait_for_background_launch,
)
from siada.tools.agent.subagent_guard import is_blocked_for_subagent, rejection_message_for
from siada.tools.agent.subagent_recursion import (
    MAX_NESTING_DEPTH,
    check_can_spawn,
    register_alive,
    release_alive,
)
from siada.tools.agent import subagent_persistence
from siada.tools.agent.sub_agent_compaction_filter import (
    InMemorySession,
    make_sub_agent_compaction_filter,
    make_sub_agent_session_input_callback,
)
from siada.tools.agent.sub_agent_notifier import (
    finish_sub_agent,
    new_sub_agent_id,
    push_sub_agent_message,
    start_sub_agent,
)
from siada.tools.agent.sub_agent_reasoning_stream import SubAgentReasoningStream
from siada.tools.agent.sub_agent_usage import SubAgentUsageHooks
from siada.tools.tool_call_format.formatter_factory import ToolCallFormatterFactory
from siada.tools.coder.apply_patch_presentation import (
    is_apply_patch_call,
    is_apply_patch_output,
    render_apply_patch_call_summary,
    render_apply_patch_display,
)


RUN_SUBTASK_DOCS = """\
Launch a sub-agent with a clean context window to execute a specific, bounded task.

Proactively reach for this tool when a piece of work has a clear, self-contained
boundary, would otherwise pollute your own context with a large amount of
unrelated intermediate exploration, or can be carried out independently in
parallel with other work — don't wait for the user to explicitly ask for a
sub-agent.

Args:
    display_name: A short role name for this child, such as Backend, Context or
        Review. Do not include numbering; the runtime assigns the hierarchy
        number. Supply a name when creating an agent; keep the full task in
        instruction. Names and hierarchy numbers persist across turns and resume.
    instruction: The complete input for the sub-agent. The caller is responsible
        for assembling all necessary context (e.g. design document path, previous
        step result, task directive) into this single string.
    agent: Name of a user-defined agent to run the task with, when the system
        prompt lists one whose description matches the task (see the AGENT TYPES
        section). The named agent supplies its own system prompt, tools, skills,
        MCP servers and effort level. To use the general-purpose sub-agent,
        set this field to JSON null: "agent": null. The strict schema requires
        the field even when no named agent is selected. Stringified null and
        empty placeholders are also accepted for compatibility, unless they
        match an existing named agent.
    fork: Whether the sub-agent should inherit your current context (your tools,
        your system prompt, and your full conversation history so far) instead of
        starting with a clean slate. Set this to True when you will still need the
        sub-agent's intermediate reasoning / context later, or when its work is a
        continuation of what you're doing rather than an isolated side-task.
        Defaults to False. Ignored when `agent` names a user-defined agent, which
        always brings its own configuration.

Returns:
    A JSON receipt with the child's agent_id and the notification's task_id.
    The first turn has been accepted. Continue independent work.
    Siada queues the completion summary for your next model call and wakes
    an idle parent session. If you have no independent work left, you can run
    a short sleep in the main session and read any notifications after it
    returns. To wait for one specific child, use manage_agent(action="wait")
    with the agent_id from this receipt.
"""

NEUTRAL_RUN_SUBTASK_DOCS = (
    RUN_SUBTASK_DOCS.partition("\n\n")[0]
    + "\n\n" + RUN_SUBTASK_DOCS[RUN_SUBTASK_DOCS.index("Args:"):]
)


# Adapted from Codex V2's spawn_agent description, commit 83086188ae0614bd882818ff1aa23f3194962012.
# OpenAI Codex, Copyright 2025 OpenAI. Apache-2.0; see docs/CREDITS.md.
GPT6_RUN_SUBTASK_DOCS = """\
Spawns an agent to work on the specified task.

""" + RUN_SUBTASK_DOCS[RUN_SUBTASK_DOCS.index("Args:"):]


# ---- User-defined agents (`.agents/agents/*.md`) -------------------------


def _resolve_workspace(agent_context: Optional[CodeAgentContext]) -> Path:
    """Workspace directory a user-agent definition is resolved against."""
    root_dir = getattr(agent_context, "root_dir", None)
    return Path(root_dir) if root_dir else Path.cwd()


def resolve_user_agent_definition(
    agent_name: str,
    agent_context: Optional[CodeAgentContext],
) -> Optional[UserAgentDefinition]:
    """Look up a user-defined agent by name in the workspace's agent roots."""
    return get_agent_definition(_resolve_workspace(agent_context), agent_name)


def unknown_agent_message(agent_name: str, agent_context: Optional[CodeAgentContext]) -> str:
    """Model-facing error text for an agent name that resolves to nothing."""
    outcome = load_agents_for_cwd(_resolve_workspace(agent_context))
    if outcome.agents:
        available = ", ".join(f"`{a.name}`" for a in outcome.agents)
        return (
            f"Unknown agent '{agent_name}'. Available agents: {available}. "
            "Re-issue the call with one of those names, or set "
            '"agent": null (JSON null, without quotes) to use the '
            "general-purpose sub-agent."
        )
    return (
        f"Unknown agent '{agent_name}': no user-defined agents were found. "
        "Agents are defined as Markdown files with YAML frontmatter under "
        "`<project>/.agents/agents/`, `<project>/.siada-cli/agents/`, or "
        '`~/.siada-cli/agents/`. Set "agent": null (JSON null, without quotes) '
        "to use the general-purpose sub-agent."
    )


# ---- Helper functions --------------------------------

_REASONING_ONLY_MAX_RETRIES = 2
_STREAM_ERROR_MAX_RETRIES = 2
_STREAM_ERROR_RETRY_INPUT = (
    "The previous model response was interrupted by a transient error. "
    "Continue the assigned task from the existing session and completed tool "
    "results. Do not repeat completed actions. Check the current state before "
    "repeating any action whose outcome is uncertain. Return a final answer "
    "when finished."
)
_REASONING_ONLY_RETRY_INPUT = (
    "Your previous response ended with reasoning and no final answer. "
    "Continue the assigned task from the existing session and completed tool "
    "results. Return a final answer when finished."
)


@dataclass
class _ReasoningRetryState:
    retries: int = 0


def _is_empty_reasoning_result(result: RunResultStreaming) -> bool:
    """Identify a possibly truncated completion without assuming a network fault."""
    output = result.final_output
    empty = output is None or (isinstance(output, str) and not output.strip())
    items = getattr(result, "new_items", None)
    return bool(empty and items and isinstance(items[-1], ReasoningItem))


async def _run_subtask_attempts(
    *,
    reasoning_retry_state: _ReasoningRetryState | None = None,
    **run_kwargs: Any,
) -> AsyncIterator[RunResultStreaming]:
    """Retry reasoning-only completions while retaining the existing session.

    The caller must consume each result's stream before requesting the next
    attempt. Completed tool work remains in the session; the original task is
    not submitted again.
    """
    retry_state = reasoning_retry_state or _ReasoningRetryState()
    for _ in range(_REASONING_ONLY_MAX_RETRIES + 1):
        # Each continuation admits different input under a new logical-run ID.
        # Reusing the old callback would either duplicate input or reject it.
        run_kwargs["run_config"].session_input_callback = (
            make_sub_agent_session_input_callback(run_kwargs["session"])
        )
        result = Runner.run_streamed(**run_kwargs)
        yield result
        if not _is_empty_reasoning_result(result):
            return
        if retry_state.retries == _REASONING_ONLY_MAX_RETRIES:
            raise RuntimeError(
                "Sub-agent returned an empty reasoning-only result after "
                f"{retry_state.retries + 1} attempts."
            )
        retry_state.retries += 1
        logging.warning(
            "[run_subtask] Empty reasoning-only result; retrying (%d/%d).",
            retry_state.retries, _REASONING_ONLY_MAX_RETRIES,
        )
        run_kwargs["input"] = _REASONING_ONLY_RETRY_INPUT


def _tool_output_to_text(output) -> str:
    """Mirror stream_utils.render_tool_call_output's type dispatch, returning text.

    Used to push tool outputs to the sub-agent detail view (via ACP) without
    rendering them to the main message flow.
    """
    if hasattr(output, "format_for_display"):
        return output.format_for_display()
    if isinstance(output, list):
        parts = []
        for item in output:
            if isinstance(item, ToolOutputText):
                parts.append(item.text)
            elif isinstance(item, ToolOutputImage):
                parts.append("✓ Image loaded successfully")
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if isinstance(output, ToolOutputImage):
        return "✓ Image loaded successfully"
    if isinstance(output, ToolOutputText):
        return output.text
    return str(output) if output is not None else ""


def _clone_context_for_subagent(
    agent_context: CodeAgentContext,
    *,
    depth: int = 1,
    self_id: Optional[str] = None,
    llm_config: Optional[Any] = None,
) -> CodeAgentContext:
    """Build the sub-agent's own CodeAgentContext, marked ``is_subagent=True``.

    Kept minimal (root_dir only) to match the pre-existing non-fork behaviour;
    the ``is_subagent`` flag is what the recursion guard
    (``subagent_guard.is_blocked_for_subagent``) checks at tool-invocation
    time, regardless of fork mode.

    ``depth`` / ``allow_recursive_subagents`` / ``root_session_id`` are
    propagated so a depth-1 sub-agent context (when recursion is enabled)
    carries what it needs to itself call ``run_subtask`` one more level
    (depth check + concurrency tracking + persistence path). When recursion
    is disabled (default), ``allow_recursive_subagents`` is False and these
    extra fields are inert — behaviour is identical to before.

    ``session`` is only propagated when recursion is enabled: a depth-1
    sub-agent that itself calls ``run_subtask`` needs a live ``session`` on
    its own context, because ``build_sub_agent_run_config`` (called for the
    depth-2 spawn) hard-requires ``context.session`` to source the LLM
    config. Gating this on ``allow_recursive_subagents`` keeps the default
    (off) path's cloned context exactly as before (``session=None``).

    ``llm_config`` is this run's *effective* LLM configuration (the model
    the spawned sub-agent will actually run on — which may differ from the
    root session's model via a named-agent ``model`` or
    ``sub_agent.llm_config`` override). It is stored as the clone's
    ``subagent_llm_config`` so a grandchild spawned from that context
    inherits its direct parent's effective model/provider instead of the
    root session's. Like ``session``, it is only propagated when recursion
    is enabled, keeping the default path's clone unchanged.
    """
    return CodeAgentContext(
        root_dir=agent_context.root_dir,
        is_subagent=True,
        interactive_mode=False,
        subagent_depth=depth,
        root_session_id=agent_context.root_session_id,
        allow_recursive_subagents=agent_context.allow_recursive_subagents,
        subagent_self_id=self_id,
        session=agent_context.session if agent_context.allow_recursive_subagents else None,
        subagent_llm_config=(
            llm_config if agent_context.allow_recursive_subagents else None
        ),
    )


async def _build_fork_materials(run_ctx: RunContextWrapper[CodeAgentContext]):
    """Assemble the three fork-alignment materials from the parent's run context.

    Returns a ``(tools, instructions, history)`` tuple:

    - ``tools``: the parent agent's current tool list (``run_ctx.agent.tools``),
      used verbatim so the tool-schema prefix layer is byte-identical.
    - ``instructions``: the parent's system prompt for this turn, recomputed via
      ``agent.get_system_prompt(run_ctx)`` (same context -> same rendered text).
    - ``history``: a detached copy of the parent's authoritative effective
      context, read through its session store rather than a captured UI mirror.

    Falls back to ``(None, None, [])`` per-field when the parent agent isn't
    reachable (e.g. ``run_ctx`` is a bare ``RunContextWrapper`` in tests) so
    callers can still fall through to non-fork behaviour.
    """
    parent_agent = getattr(run_ctx, "agent", None)
    tools = list(parent_agent.tools) if parent_agent is not None else None
    instructions: Optional[str] = None
    if parent_agent is not None:
        try:
            instructions = await parent_agent.get_system_prompt(run_ctx)
        except Exception as e:
            logging.warning(f"[run_subtask][fork] failed to get parent system prompt: {e}")

    history = []
    agent_context = run_ctx.context
    if agent_context is not None and agent_context.session is not None:
        store = agent_context.session.openai_session
        history = list(await store.get_runtime_items()) if store is not None else []

    return tools, instructions, history


def _sub_agent_model_name(model: Any) -> Optional[str]:
    """Find a named model through wrappers without resolving a new model."""
    seen: set[int] = set()
    while not isinstance(model, str):
        if model is None:
            return None
        if id(model) in seen:
            raise ValueError("Sub-agent model wrappers contain a cycle.")
        seen.add(id(model))
        # Avoid creating synthetic wrapper attributes through __getattr__.
        if getattr_static(model, "wrapped_model", None) is not None:
            wrapped = getattr(model, "wrapped_model", None)
            if wrapped is not None:
                model = wrapped
                continue
        name = getattr(model, "model", None)
        return name if isinstance(name, str) and name else None
    return model or None


def _sub_agent_model_matches_config(model: Any, config: ModelRunConfig) -> bool:
    """Compare configured names and provider-normalized model identities."""
    selected = _sub_agent_model_name(model)
    configured = getattr(config, "model_name", None)
    if not selected or not isinstance(configured, str) or selected == configured:
        return True

    configured_route = token_counting_info_from_config(config)
    if not isinstance(model, str) and selected == configured_route.model_name:
        return True
    selected_route = token_counting_info_from_config(config, model_name=selected)
    return bool(
        configured_route.model_name
        and selected_route.model_name
        and selected_route == configured_route
    )


# ---- Implementation function --------------------------------

async def run_subtask_impl(
    instruction: str,
    agent_context: Optional[CodeAgentContext] = None,
    run_config: Optional[RunConfig] = None,
    *,
    model_run_config: Optional[ModelRunConfig] = None,
    fork: bool = False,
    run_ctx: Optional[RunContextWrapper[CodeAgentContext]] = None,
    child_depth: int = 1,
    agent_definition: Optional[UserAgentDefinition] = None,
    display_name: Optional[str] = None,
    fork_materials: Optional[dict] = None,
    launch: ManagedAgentLaunch | None = None,
):
    """Create a reusable child identity and execute its first isolated turn."""
    from siada.services.agent_control import AgentControlError, get_agent_control
    from siada.services.agent_identity import legacy_agent_name, short_agent_name
    from siada.services.managed_agent_session import ManagedAgentSession

    root_id = (
        getattr(agent_context, "root_session_id", None)
        or getattr(agent_context, "session_id", None)
    )
    # Standalone callers without a session retain the historical one-shot API.
    if not isinstance(root_id, str) or not root_id:
        if launch is not None:
            raise ValueError("Launching a managed sub-agent requires a parent session ID")
        return await _run_subtask_turn(
            instruction, agent_context, run_config, fork=fork, run_ctx=run_ctx,
            child_depth=child_depth, agent_definition=agent_definition,
            model_run_config=model_run_config, fork_materials=fork_materials,
        )
    control = get_agent_control(root_id)
    if getattr(agent_context, "subagent_self_id", None) is None:
        control.bind_root(agent_context)
    agent_id = launch.agent_id if launch else new_sub_agent_id()
    if agent_id == root_id or agent_id in control.identities.items:
        raise AgentControlError(f"Agent identity already exists: {agent_id}")
    memory_session = ManagedAgentSession(
        agent_id, control.storage_dir / f"{agent_id}.json" if control.storage_dir else None,
    )
    sa_item = start_sub_agent(agent_context, instruction, agent_id=agent_id)
    task = None
    try:
        memory_session.meta["displayName"] = short_agent_name(
            display_name or (agent_definition.name if isinstance(agent_definition, UserAgentDefinition) else None)
            or legacy_agent_name(sa_item.title)
        )
        await _install_managed_agent(
            control, agent_context, sa_item, memory_session, fork=fork,
            run_ctx=run_ctx, child_depth=child_depth, agent_definition=agent_definition,
            run_config=run_config, model_run_config=model_run_config, initial_turn=True,
            fork_materials=fork_materials, launch=launch,
        )
        task = control.start(agent_id, instruction)
        if launch is not None:
            return await task
        return await asyncio.shield(task)
    except BaseException as error:
        if task is None or (launch is not None and not launch.ready.done()):
            try:
                if agent_id in control._agents and control._agents[agent_id].session is memory_session:
                    await control.close(agent_id)
            finally:
                status = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
                finish_sub_agent(agent_context, agent_id, status, str(error))
        elif (
            isinstance(error, asyncio.CancelledError)
            and not asyncio.current_task().cancelling()
            and control.was_interrupted(agent_id)
        ):
            return f"Sub-agent {agent_id} was interrupted; its history is retained."
        raise


async def _install_managed_agent(
    control, agent_context, sa_item, memory_session, *, fork=False, run_ctx=None,
    child_depth=1, agent_definition=None, run_config=None, initial_turn=False,
    model_run_config=None, fork_materials=None, launch: ManagedAgentLaunch | None = None,
):
    """Build a fresh execution adapter around a persisted, independently owned session."""
    from dataclasses import asdict
    from siada.session.session_models import RunningSession
    from siada.services.session_runtime_state import capture_context, apply_state

    parent_id = getattr(agent_context, "subagent_self_id", None) or control.root_id
    if fork_materials is None:
        fork_materials = {}
    child_context = _clone_context_for_subagent(
        agent_context, depth=child_depth, self_id=sa_item.id,
    )
    child_context.root_session_id = control.root_id
    # Managed children resolve their own session configuration on every turn.
    # Legacy cloned contexts keep upstream's explicit per-run inheritance.
    child_context.subagent_llm_config = None
    parent_session = getattr(agent_context, "session", None)
    if parent_session is not None:
        config = copy.copy(parent_session.siada_config)
        config.llm_config = copy.deepcopy(parent_session.siada_config.llm_config)
        if model_run_config is not None:
            config.llm_config = copy.copy(model_run_config)
        elif isinstance(run_config, SubAgentRunConfig):
            config.llm_config = copy.copy(run_config.model_run_config)
        elif run_config is None:
            from siada.services.sub_agent_run_config import (
                resolve_sub_agent_llm_config, _model_override_llm_config, _with_reasoning_effort,
            )
            config.llm_config = copy.copy(resolve_sub_agent_llm_config(agent_context))
            if agent_definition is not None and agent_definition.model:
                config.llm_config = (
                    _model_override_llm_config(agent_definition.model, config.llm_config)
                    or config.llm_config
                )
            if agent_definition is not None and agent_definition.effort:
                config.llm_config = _with_reasoning_effort(config.llm_config, agent_definition.effort)
                config.llm_config.user_reasoning_effort = agent_definition.effort
        child_context.session = RunningSession(config, session_id=sa_item.id)
        child_context.session.state.openai_session = memory_session
        child_context.session.state.agent_context = child_context
        child_context.bound_session_id = sa_item.id
    if memory_session.context_state:
        apply_state(child_context, memory_session.context_state)
    first_turn = initial_turn
    base_run_config = run_config
    saved = memory_session.meta
    if not initial_turn and child_context.session is not None and saved.get("model"):
        from siada.services.sub_agent_run_config import make_sub_agent_model_config
        config = make_sub_agent_model_config(
            saved.get("runningModel") or saved["model"],
            agent_context.model_run_config.provider,
        )
        for name, value in saved.get("reasoningSettings", {}).items():
            setattr(config, name, value)
        child_context.session.siada_config.llm_config = config
    if initial_turn:
        saved.update({
            "rootId": control.root_id, "parentId": parent_id, "title": sa_item.title,
            "depth": child_depth, "fork": fork, "configVersion": 0,
            "controlMode": "parent", "userStopped": False,
        })
        if isinstance(agent_definition, UserAgentDefinition):
            definition = asdict(agent_definition)
            definition["path"] = str(definition["path"])
            saved["definition"] = definition

    def changed(state):
        status = "cancelled" if state.status == "closed" else state.status
        summary = "Agent closed" if state.status == "closed" else state.error or state.result
        finish_sub_agent(agent_context, sa_item.id, status, summary)

    def record_cache_usage(sample: CacheUsage) -> None:
        # Persist with the managed session's normal response and turn saves.
        memory_session.cache_usage += sample
        publish_cache_usage(control.root_id, sa_item.id, memory_session.cache_usage, control.emit)

    async def execute(next_instruction: str) -> str:
        nonlocal first_turn, base_run_config, launch
        initial = first_turn
        first_turn = False
        await control.save(sa_item.id)
        if initial and launch is not None:
            launch.ready.set_result(None)
            launch = None
        if not initial:
            sa_item.status = "running"
            sa_item.summary = ""
        if base_run_config is None or saved.get("model") is not None:
            if saved.get("model") and child_context.session is not None and saved["model"] != child_context.model_run_config.model_name:
                from siada.services.sub_agent_run_config import make_sub_agent_model_config
                previous = child_context.session.siada_config.llm_config
                config = make_sub_agent_model_config(saved["model"], previous.provider)
                config.carry_over_reasoning_settings(previous)
                child_context.session.siada_config.llm_config = config
            base_run_config = build_sub_agent_run_config(
                child_context if child_context.session is not None else agent_context,
                effort=agent_definition.effort if agent_definition is not None else None,
                model=saved.get("model") or (agent_definition.model if agent_definition is not None else None),
                use_sub_agent_defaults=False,
            )
        effective_model = base_run_config.model
        if isinstance(effective_model, str):
            saved.setdefault("model", effective_model)
            saved["runningModel"] = effective_model
            saved["runningConfigVersion"] = saved.get("configVersion", 0)
            memory_session.model_name = effective_model
        if child_context.session is not None:
            saved["provider"] = child_context.model_run_config.provider
            saved["reasoningSettings"] = {
                name: getattr(child_context.model_run_config, name, None)
                for name in ("reasoning_effort", "user_reasoning_effort", "enable_thinking",
                             "thinking_tokens", "temperature", "parallel_tool_calls")
            }
        if initial:
            memory_session.note("user", next_instruction, origin=f"agent:{parent_id}")
        await memory_session.save()
        try:
            return await _run_subtask_turn(
                next_instruction, agent_context,
                copy.copy(base_run_config),
                fork=fork, run_ctx=run_ctx, child_depth=child_depth,
                agent_definition=agent_definition,
                memory_session=memory_session, sa_item=sa_item,
                initial_turn=initial, fork_materials=fork_materials,
                child_context=child_context,
                record_cache_usage=record_cache_usage,
                model_run_config=(
                    base_run_config.model_run_config if isinstance(base_run_config, SubAgentRunConfig)
                    else model_run_config
                ),
            )
        finally:
            if child_context.session is not None:
                memory_session.context_state = capture_context(child_context)
            await memory_session.save()

    if not initial_turn and sa_item.id in control._agents:
        agent = control._agents[sa_item.id]
        agent.execute, agent.changed, agent.context = execute, changed, child_context
    else:
        control.register(
            sa_item.id, parent_id, execute, changed,
            session=memory_session, context=child_context,
        )
    # A new background child saves its reserved first turn before acknowledging.
    if launch is None:
        await control.save(sa_item.id)


async def restore_managed_agent(control, parent_context, agent):
    """Rehydrate a recorded child without submitting a task or reseeding its history."""
    from pathlib import Path
    from siada.services.agents.models import UserAgentDefinition, AgentScope
    from siada.tools.agent.sub_agent_notifier import SubAgentItem

    saved = agent.session.meta
    definition = saved.get("definition")
    if definition:
        definition = {**definition, "path": Path(definition["path"]), "scope": AgentScope(definition["scope"])}
        definition = UserAgentDefinition(**definition)
    item = SubAgentItem(agent.agent_id, saved.get("title", agent.agent_id), agent.status, agent.result)
    parent_context.sub_agent_items.append(item)
    await _install_managed_agent(
        control, parent_context, item, agent.session,
        child_depth=saved["depth"], agent_definition=definition,
        fork=saved.get("fork", False),
    )


async def _run_subtask_turn(
    instruction: str,
    agent_context: Optional[CodeAgentContext] = None,
    run_config: Optional[RunConfig] = None,
    *,
    model_run_config: Optional[ModelRunConfig] = None,
    fork: bool = False,
    run_ctx: Optional[RunContextWrapper[CodeAgentContext]] = None,
    child_depth: int = 1,
    agent_definition: Optional[UserAgentDefinition] = None,
    memory_session: Optional[InMemorySession] = None,
    sa_item=None,
    initial_turn: bool = True,
    fork_materials: Optional[dict] = None,
    child_context: Optional[CodeAgentContext] = None,
    record_cache_usage: Callable[[CacheUsage], None] | None = None,
):
    """
    Internal implementation of run_subtask, intended to be called directly in tests.

    Args:
        instruction: The complete input for the sub-agent.
        agent_context: CodeAgentContext used for root_dir and the sub-agent
            display-state push. When None, a minimal context with the current
            working directory is created.
        run_config: RunConfig to use. When None, one is built from the session
            config (requires an active agent session).
        model_run_config: Effective model configuration for an explicitly
            supplied RunConfig. Supply this when its model or provider differs
            from the parent session and the RunConfig was not built by Siada.
        fork: When True, aligns the sub-agent's tools / system prompt / seeded
            history with the parent agent's current turn (see
            ``_build_fork_materials``) so the model provider's prompt cache can
            be reused. Requires ``run_ctx`` (the parent's live
            ``RunContextWrapper``/``ToolContext``) to actually source those
            materials; falls back to non-fork behaviour with a warning if
            ``run_ctx`` is not supplied or the parent agent isn't reachable
            through it.
        run_ctx: The parent's ``RunContextWrapper`` (or ``ToolContext``) for
            this call. Only consulted when ``fork=True``.
        child_depth: The nesting depth the SPAWNED sub-agent will run at (1
            for a normal main-agent-launched sub-agent, 2 for a sub-sub-agent
            launched by a sub-agent under ``allow_recursive_subagents``).
            Only meaningful when recursion is enabled; otherwise always 1.
        agent_definition: A user-defined agent (``.agents/agents/*.md``) whose
            configuration drives this run: its body becomes the system prompt,
            its ``tools`` / ``skills`` / ``mcpServers`` / ``effort`` / ``model``
            are applied. When set, ``fork`` is ignored (a definition always
            brings its own tools and prompt, so the parent's cache-aligned
            prefix cannot be reused).

    Returns:
        Plain-text summary produced by the SubTaskAgent.
    """
    if agent_definition is not None and fork:
        logging.warning(
            "[run_subtask] fork=True is ignored for user-defined agent '%s' "
            "(the definition supplies its own tools and prompt).",
            agent_definition.name,
        )
        fork = False

    if run_config is None:
        run_config = build_sub_agent_run_config(
            agent_context,
            effort=agent_definition.effort if agent_definition is not None else None,
            model=agent_definition.model if agent_definition is not None else None,
        )

    # Effective LLM configuration for this sub-agent run, resolved once here:
    #   - an explicit ``model_run_config`` argument (tests / custom RunConfig
    #     callers),
    #   - the SubAgentRunConfig built from the session + definition/conf
    #     overrides (the normal path),
    #   - the parent's own effective config (bare RunConfig whose model was
    #     already validated to match the parent's).
    # It drives both the compaction hooks below and — when recursion is
    # enabled — the cloned context handed to this run, so a grandchild
    # spawned from it inherits this run's effective model/provider instead
    # of the root session's model.
    if model_run_config is not None:
        effective_llm_config: Optional[Any] = model_run_config
    elif isinstance(run_config, SubAgentRunConfig):
        effective_llm_config = run_config.model_run_config
    elif child_context is not None and child_context.session is not None:
        effective_llm_config = child_context.model_run_config
    elif agent_context is not None and agent_context.session is not None:
        effective_llm_config = agent_context.model_run_config
    else:
        effective_llm_config = None

    # Create an in-memory session for this sub-agent run. It accumulates history
    # across turns (replacing the default no-session / RunState-only path) and
    # serves as the write-back target for the compaction callback below.
    in_memory_session = memory_session if memory_session is not None else InMemorySession()

    # Attach the two cooperating compaction hooks whenever the parent context
    # has a live session (i.e. model_run_config is accessible). In tests that
    # supply run_config directly without a session, both hooks are skipped.
    #   - session_input_callback: seeds this run's new input into the session so
    #     the filter's session.get_items() does not lose it.
    #   - call_model_input_filter: performs the actual per-model-call compaction,
    #     reading from (and writing back to) the session.
    effective_context = child_context if child_context is not None and child_context.session else agent_context
    from siada.services.managed_agent_session import ManagedAgentSession
    if (effective_context and effective_context.session) or isinstance(in_memory_session, ManagedAgentSession):
        run_config.session_input_callback = make_sub_agent_session_input_callback(in_memory_session)
        if effective_context and effective_context.session:
            # Per-run snapshot: compaction must follow the model THIS run
            # selected even if the parent session's model changes later.
            compaction_model_config = copy.copy(
                effective_llm_config if effective_llm_config is not None
                else effective_context.model_run_config
            )
            if not _sub_agent_model_matches_config(run_config.model, compaction_model_config):
                if model_run_config is None and not isinstance(run_config, SubAgentRunConfig):
                    raise ValueError(
                        "An explicit RunConfig with a different model requires "
                        "model_run_config for sub-agent compaction."
                    )
                raise ValueError(
                    "Sub-agent model and compaction model configuration do not match."
                )
            run_config.call_model_input_filter = make_sub_agent_compaction_filter(
                compaction_model_config, in_memory_session, notice_context=effective_context,
            )
        else:
            async def uncounted_filter(data):
                from agents.run_config import ModelInputData
                return ModelInputData(
                    input=await in_memory_session.get_items(),
                    instructions=data.model_data.instructions,
                )
            run_config.call_model_input_filter = uncounted_filter
        original_filter = run_config.call_model_input_filter

        async def managed_filter(data):
            from siada.services.managed_agent_session import ManagedAgentSession
            if isinstance(in_memory_session, ManagedAgentSession):
                await in_memory_session.consume_pending()
                await in_memory_session.admit_notifications(child_context)
                from siada.services.agent_control import get_agent_control
                owner = get_agent_control(child_context.root_session_id)
                owner.emit("context/agentSnapshot", owner.history_view(child_context.subagent_self_id))
            return await original_filter(data)

        run_config.call_model_input_filter = managed_filter

    logging.info(
        f"[run_subtask] Launching sub-agent (fork={fork}): {instruction[:80]}..."
    )

    # Inherit the parent agent's resolved web-tools switch so the sub-agent
    # respects the same provider-based default / manual toggle as the parent.
    # Prefer the resolved provider name written per-run by _build_run_config
    # (agent_context.provider) — the actual provider used for model calls — and
    # fall back to the raw llm_config value with model-based routing applied.
    from siada.tools.web import resolve_web_tools_enabled, resolve_provider_from_context
    sub_web_enabled = resolve_web_tools_enabled(
        resolve_provider_from_context(agent_context),
        getattr(agent_context, "web_tools_enabled", None),
    )
    model_name = None
    try:
        model_name = agent_context.model_run_config.model_name
    except (AttributeError, TypeError):
        pass

    # The sub-agent may run on a different model than the parent (see
    # ``resolve_sub_agent_llm_config``).  Tool-protocol decisions must follow
    # the *effective* sub-agent model: the non-fork default tool set is built
    # for the model that will actually serve this run, and inherited fork
    # tools must not carry the native Responses apply_patch tool onto a
    # chat-completions model (its tool conversion rejects hosted tools).
    sub_model_name = getattr(run_config, "model", None)
    if not isinstance(sub_model_name, str) or not sub_model_name:
        sub_model_name = getattr(sub_model_name, "model", None) or model_name

    # ---- Fork alignment: tools / instructions / seeded history ----
    #
    # Only attempted when the caller actually asked for fork AND handed us
    # the parent's live run_ctx (the source of its current tool list +
    # renderable system prompt). Any failure — or fork=False — falls straight
    # through to the pre-existing non-fork path (fork_tools/instructions stay
    # None, seeded_history stays empty), so this is purely additive.
    fork_tools = None
    fork_instructions = None
    seeded_history: list = []
    if fork and run_ctx is not None:
        if fork_materials:
            fork_tools, fork_instructions, seeded_history = fork_materials["value"]
        else:
            fork_tools, fork_instructions, seeded_history = await _build_fork_materials(run_ctx)
            if fork_materials is not None:
                fork_materials["value"] = (fork_tools, fork_instructions, seeded_history)
        if fork_tools is None:
            logging.warning(
                "[run_subtask][fork] parent agent not reachable via run_ctx; "
                "falling back to non-fork tool set/prompt for this run."
            )
        else:
            from siada.services.managed_agent_session import ManagedAgentSession
            if isinstance(in_memory_session, ManagedAgentSession):
                in_memory_session.meta["forkInstructions"] = fork_instructions
                in_memory_session.meta["forkTools"] = [getattr(tool, "name", "") for tool in fork_tools]
                await in_memory_session.save()
            fork_tools = adapt_fork_tools_for_effective_model(fork_tools, sub_model_name)
            logging.info(
                "[run_subtask][fork] aligned tools=%d instructions_len=%d history_items=%d",
                len(fork_tools), len(fork_instructions or ""), len(seeded_history),
            )
    elif fork and run_ctx is None and getattr(in_memory_session, "meta", {}).get("forkInstructions"):
        from siada.services.siada_runner import SiadaRunner
        parent_agent = await SiadaRunner.get_agent(agent_context.session.siada_config.agent_name)
        available = {getattr(tool, "name", ""): tool for tool in parent_agent.tools}
        names = in_memory_session.meta["forkTools"]
        if any(name not in available for name in names):
            raise ValueError("Restored fork requires tools unavailable in its parent")
        fork_tools = adapt_fork_tools_for_effective_model([available[name] for name in names], sub_model_name)
        fork_instructions = in_memory_session.meta["forkInstructions"]
    elif fork and run_ctx is None:
        logging.warning(
            "[run_subtask][fork] fork=True but no run_ctx supplied; "
            "falling back to non-fork tool set/prompt for this run."
        )

    if seeded_history and initial_turn:
        # Seed the fork's own in-memory session with the parent's real
        # (post-compaction) message history BEFORE the run starts, so the
        # first model call's history-layer prefix matches the parent's.
        # Preserve order and repeated messages; fork history is not a new-run
        # input admission and must not be deduplicated by content.
        await in_memory_session.add_items(seeded_history)

    sa_item = sa_item or start_sub_agent(agent_context, instruction)

    # Recursion controls the spawned agent's tool set, not transcript logging.
    recursive_enabled = bool(agent_context and agent_context.allow_recursive_subagents)
    include_run_subtask = recursive_enabled and child_depth < MAX_NESTING_DEPTH

    # ---- User-defined agent (`.agents/agents/*.md`) ----
    #
    # A definition replaces the generic sub-agent surface: its body becomes the
    # system prompt, its `tools` restrict the default tool set, its `skills` are
    # preloaded into the prompt, and its `mcpServers` are connected for the run
    # (see the `async with` below). `effort` and `model` were already applied
    # when the RunConfig was built. Everything here is a no-op without a
    # definition.
    definition_tools = None
    preloaded_skills: list = []
    if agent_definition is not None:
        preloaded_skills = load_preloaded_skills(
            agent_definition, _resolve_workspace(agent_context)
        )
        definition_tools = filter_tools_for_agent(
            _build_default_tools(
                web_tools_enabled=sub_web_enabled,
                include_run_subtask=include_run_subtask,
                model_name=sub_model_name or model_name,
            ),
            agent_definition,
        )
        logging.info(
            "[run_subtask] agent='%s' tools=%d preloaded_skills=%d mcp_servers=%d",
            agent_definition.name,
            len(definition_tools),
            len(preloaded_skills),
            len(agent_definition.mcp_servers),
        )

    persist = bool(
        agent_context is not None
        and isinstance(agent_context.root_dir, str) and agent_context.root_dir
        and isinstance(agent_context.root_session_id, str) and agent_context.root_session_id
    )
    if persist and initial_turn:
        try:
            subagent_persistence.record_start(
                agent_context.root_dir,
                agent_context.root_session_id,
                agent_id=sa_item.id,
                parent_id=agent_context.subagent_self_id,
                depth=child_depth,
                title=sa_item.title,
                instruction=instruction,
            )
        except OSError:
            logging.warning("[run_subtask] Failed to initialize sub-agent log", exc_info=True)
            persist = False

    def append_usage(kind: str, text: str) -> None:
        if persist:
            subagent_persistence.append_log(
                agent_context.root_dir, agent_context.root_session_id,
                sa_item.id, kind, text,
            )

    usage_hooks = SubAgentUsageHooks(sub_model_name or "unknown", append_usage, record_cache_usage=record_cache_usage)
    run_status = "failed"

    # Wrap execution in a dedicated trace so sub-agent spans are recorded under
    # a "SubTaskAgent" trace (distinct from the parent agent's "Agent workflow"
    # trace). Without this, Runner.run_streamed detects get_current_trace() is
    # already set and reuses the parent trace — making log routing impossible.
    with agent_trace(
        workflow_name="SubTaskAgent",
        disabled=run_config.tracing_disabled,
    ):
        mcp_stack = AsyncExitStack()
        try:
            # Connect the definition's MCP servers for the duration of this run:
            # servers the global MCP manager already connected are reused as-is,
            # servers only configured (or defined inline) in the definition are
            # created, connected here, and cleaned up on the way out. The stack
            # stays empty — and both calls are no-ops — without a definition.
            definition_mcp_servers = (
                await mcp_stack.enter_async_context(
                    open_agent_mcp_servers(agent_definition)
                )
                if agent_definition is not None
                else []
            )

            run_kwargs = dict(
                starting_agent=SubTaskAgent(
                    web_tools_enabled=sub_web_enabled,
                    fork_tools=fork_tools,
                    fork_instructions=fork_instructions,
                    include_run_subtask=include_run_subtask,
                    model_name=sub_model_name or model_name,
                    definition_prompt=(
                        agent_definition.prompt if agent_definition is not None else None
                    ),
                    preloaded_skills=preloaded_skills,
                    mcp_servers=definition_mcp_servers,
                    tools_override=definition_tools,
                ),
                input=instruction,
                context=child_context if child_context is not None else _clone_context_for_subagent(
                    agent_context,
                    depth=child_depth,
                    self_id=sa_item.id,
                    llm_config=effective_llm_config,
                ),
                run_config=run_config,
                hooks=usage_hooks,
                max_turns=settings.MAX_TURNS,
                session=in_memory_session,
            )

            result = None

            async def stream_events():
                nonlocal result
                # Error recovery must not reset the reasoning-only budget.
                reasoning_retry_state = _ReasoningRetryState()
                for retry_index in range(_STREAM_ERROR_MAX_RETRIES + 1):
                    try:
                        async with aclosing(_run_subtask_attempts(
                            reasoning_retry_state=reasoning_retry_state, **run_kwargs,
                        )) as attempts:
                            async for result in attempts:
                                def persist_reasoning(text: str) -> None:
                                    if persist:
                                        subagent_persistence.append_log(
                                            agent_context.root_dir, agent_context.root_session_id,
                                            sa_item.id, "thinking", text,
                                        )

                                reasoning = SubAgentReasoningStream(
                                    lambda text, **kwargs: push_sub_agent_message(
                                        sa_item.id, "thinking", text, **kwargs,
                                    ),
                                    persist_reasoning,
                                )
                                try:
                                    from siada.services.agent_turn_runner import AgentTurnRunner
                                    async with AgentTurnRunner.events(result) as events:
                                        async for event in events:
                                            if isinstance(event, RawResponsesStreamEvent):
                                                reasoning.handle_raw(event.data)
                                            elif isinstance(event, RunItemStreamEvent):
                                                reasoning.flush()
                                                if isinstance(event.item, ReasoningItem):
                                                    reasoning.complete_item(event.item.raw_item)
                                            yield event
                                finally:
                                    reasoning.finish()
                        return
                    except Exception as error:
                        # ModelWrapper stops replaying after answer or tools
                        # are exposed. Here a new run continues committed history,
                        # including completed tools, after a midstream failure.
                        if (
                            retry_index == _STREAM_ERROR_MAX_RETRIES
                            or not (
                                isinstance(error, MissingFinalResponseError)
                                or is_retryable_model_error(error)
                            )
                        ):
                            raise
                        delay = 2 ** retry_index
                        usage_hooks.record_incomplete_request("retrying")
                        notice = (
                            f"Model response interrupted ({type(error).__name__}); "
                            f"continuing in {delay}s "
                            f"({retry_index + 1}/{_STREAM_ERROR_MAX_RETRIES})."
                        )
                        logging.warning(
                            "[run_subtask] subagent=%s session=%s retry=%s/%s "
                            "error=%s delay=%ss",
                            sa_item.id, in_memory_session.session_id,
                            retry_index + 1, _STREAM_ERROR_MAX_RETRIES,
                            type(error).__name__, delay,
                        )
                        append_usage("request_retry", notice)
                        push_sub_agent_message(sa_item.id, "thinking", notice)
                        await asyncio.sleep(delay)
                        # If setup failed before input admission, retain the
                        # original task rather than sending an orphan notice.
                        run_kwargs["input"] = (
                            _STREAM_ERROR_RETRY_INPUT
                            if await in_memory_session.get_items() else instruction
                        )

            native_patch_calls: dict[str, object] = {}
            async for event in stream_events():
                if not isinstance(event, RunItemStreamEvent):
                    continue

                item = event.item

                # Sub-agent activity is pushed only to the sub-agent detail
                # view via ACP; it is not rendered in the main message flow.
                if isinstance(item, ToolCallItem):
                    raw = item.raw_item
                    call_id = getattr(raw, "call_id", "")
                    if is_apply_patch_call(raw):
                        tool_name = "apply_patch"
                        native_patch_calls[call_id] = raw
                        content = render_apply_patch_call_summary(raw)
                    else:
                        tool_name = getattr(raw, "name", str(raw))
                        arguments = getattr(raw, "arguments", "") or ""
                        formatter = ToolCallFormatterFactory.get_formatter(tool_name)
                        content, _ = formatter.format_input(call_id, tool_name, arguments)
                    push_sub_agent_message(sa_item.id, "tool_call", content, tool_name=tool_name)
                    if persist:
                        subagent_persistence.append_log(
                            agent_context.root_dir, agent_context.root_session_id,
                            sa_item.id, "tool_call", content, tool_name=tool_name,
                        )

                elif isinstance(item, ToolCallOutputItem):
                    raw_output = getattr(item, "raw_item", None)
                    if is_apply_patch_output(raw_output):
                        call_id = (
                            raw_output.get("call_id", "")
                            if isinstance(raw_output, dict)
                            else getattr(raw_output, "call_id", "")
                        )
                        output_text = render_apply_patch_display(
                            custom_data=getattr(item, "custom_data", None),
                            raw_call=native_patch_calls.get(call_id),
                            output=item.output,
                        )
                    else:
                        output_text = _tool_output_to_text(item.output)
                    push_sub_agent_message(sa_item.id, "tool_output", output_text)
                    if persist:
                        subagent_persistence.append_log(
                            agent_context.root_dir, agent_context.root_session_id,
                            sa_item.id, "tool_output", output_text,
                        )

                elif isinstance(item, MessageOutputItem):
                    text_parts = [
                        part.text
                        for part in getattr(item.raw_item, "content", [])
                        if getattr(part, "type", None) == "output_text" and hasattr(part, "text")
                    ]
                    if text_parts:
                        thinking_text = "".join(text_parts)
                        push_sub_agent_message(sa_item.id, "thinking", thinking_text)
                        if persist:
                            subagent_persistence.append_log(
                                agent_context.root_dir, agent_context.root_session_id,
                                sa_item.id, "thinking", thinking_text,
                            )
            run_status = "completed"
        except asyncio.CancelledError as e:
            # A cancelled sub-agent run (user stop / session shutdown /
            # cancel_session_background_subtasks) is not a failure: record it
            # as "cancelled" with a non-empty summary — str(CancelledError) is
            # usually empty, which used to surface as a red ✗ with a blank
            # summary in the sub-agent panel. Re-raise so cancellation
            # semantics upstream (no retry, no resume) are preserved.
            reason = str(e).strip()
            summary = f"Cancelled: {reason}" if reason else "Cancelled before completion"
            run_status = "cancelled"
            finish_sub_agent(agent_context, sa_item.id, "cancelled", summary)
            if persist:
                subagent_persistence.record_finish(
                    agent_context.root_dir, agent_context.root_session_id,
                    sa_item.id, "cancelled", summary,
                )
            raise
        except BaseException as e:
            finish_sub_agent(agent_context, sa_item.id, "failed", str(e))
            if persist:
                subagent_persistence.record_finish(
                    agent_context.root_dir, agent_context.root_session_id,
                    sa_item.id, "failed", str(e),
                )
            raise
        finally:
            usage_hooks.finish(run_status)
            # Closes the definition's MCP servers (no-op when the stack is
            # empty). Runs on success, failure, and cancellation alike.
            await mcp_stack.aclose()

    # Final end-of-run snapshot: capture the full session context after the
    # sub-agent has finished streaming (i.e. after the last turn and any last
    # compaction have been written back to the session). This complements the
    # per-turn dump points (session-input-callback / filter-entry /
    # before-compaction / after-compaction) with a single authoritative
    # end-state. Like every dump point it is a no-op unless dump mode is enabled
    # and never raises into the caller.
    await in_memory_session.dump_items("subtask-finished")

    summary: str = result.final_output
    if not isinstance(summary, str):
        summary = str(summary)
    push_sub_agent_message(sa_item.id, "message", summary)
    finish_sub_agent(agent_context, sa_item.id, "completed", summary)
    if persist:
        subagent_persistence.record_finish(
            agent_context.root_dir, agent_context.root_session_id,
            sa_item.id, "completed", summary,
        )
    logging.info(
        f"[run_subtask] Sub-agent finished — summary: {summary[:120]}"
    )
    return summary



# ---- Public tool function --------------------------------

@function_tool(name_override="run_subtask", description_override=RUN_SUBTASK_DOCS)
async def run_subtask(
    run_ctx: RunContextWrapper[CodeAgentContext],
    instruction: str,
    agent: Optional[str] = None,
    fork: bool = False,
    display_name: Optional[str] = None,
):
    agent_context = run_ctx.context

    # Master switch (conf.yaml `sub_agent.enabled`, default true): when the
    # feature is disabled the tool is already absent from the main agent's
    # tool list, but a call can still reach the tool object through an
    # inherited (fork) tool list built before the switch was turned off.
    if agent_context is not None and not getattr(agent_context, "subagent_enabled", True):
        logging.info("[run_subtask] Rejected: sub-agent feature disabled by conf.yaml")
        return (
            "The `run_subtask` tool is disabled by configuration "
            "(`sub_agent.enabled: false` in conf.yaml). "
            "Continue the task yourself using your other tools."
        )

    # Recursion guard: this tool is present in a fork sub-agent's schema
    # (needed for tool-list byte alignment), but must not actually execute
    # while running inside a sub-agent. Non-fork sub-agents never see this
    # tool at all (excluded from SubTaskAgent._build_default_tools), so this
    # branch is only reachable from a fork sub-agent.
    if is_blocked_for_subagent("run_subtask", agent_context):
        return rejection_message_for("run_subtask")

    # ---- User-defined agent resolution ----
    #
    # `agent` names a definition from `.agents/agents/*.md` (or one of the
    # compatibility roots). An unresolvable name is reported back to the model
    # as text — with the list of names that do exist — instead of raising, so
    # the parent agent can correct itself within the same turn.
    agent_definition: Optional[UserAgentDefinition] = None
    if agent:
        agent_definition = resolve_user_agent_definition(agent, agent_context)
        if agent_definition is None and not is_null_placeholder(agent):
            logging.info(f"[run_subtask] Unknown agent '{agent}' requested")
            return unknown_agent_message(agent, agent_context)
    if is_null_placeholder(display_name):
        display_name = None

    launch = ManagedAgentLaunch(new_sub_agent_id(), asyncio.get_running_loop().create_future())

    # ---- Recursive-mode extras: nesting-depth + concurrency cap ----
    #
    # Only consulted when sub_agent.allow_recursive_subagents is on
    # (agent_context.allow_recursive_subagents). When it's off, child_depth
    # stays at the pre-existing hardcoded value of 1 (meaningless — the
    # field is inert unless recursion is enabled) and no concurrency
    # bookkeeping happens at all, so this branch is a pure addition with zero
    # effect on the default path.
    recursive_enabled = bool(agent_context and agent_context.allow_recursive_subagents)
    root_session_id = getattr(agent_context, "root_session_id", None)
    child_depth = 1
    if recursive_enabled:
        parent_depth = getattr(agent_context, "subagent_depth", 0)
        decision = check_can_spawn(parent_depth, root_session_id)
        if not decision.allowed:
            logging.info(f"[run_subtask][recursive] spawn rejected: {decision.reason}")
            return decision.reason
        child_depth = decision.child_depth
        # Reserve the slot immediately (before the run actually starts) so
        # concurrent tool calls within the same LLM turn (the SDK supports
        # parallel tool calls) can't all pass the cap check before any of
        # them registers — released in the finally blocks below regardless
        # of how the run ends.
        register_alive(root_session_id)

    async def run_and_release():
        try:
            return await run_subtask_impl(
                instruction=instruction,
                agent_context=agent_context,
                fork=fork,
                run_ctx=run_ctx,
                child_depth=child_depth,
                agent_definition=agent_definition,
                display_name=display_name,
                fork_materials=fork_materials,
                launch=launch,
            )
        finally:
            if recursive_enabled:
                release_alive(root_session_id)

    from siada.services.background_task_state import launch_message

    try:
        # Capture the caller's turn before the receipt lets it advance its history.
        fork_materials = None
        if fork and agent_definition is None:
            fork_materials = {"value": await _build_fork_materials(run_ctx)}
        task_id = register_background_subtask(
            agent_context, run_and_release, instruction=instruction, launch=launch,
            on_launch_failure=(lambda: release_alive(root_session_id)) if recursive_enabled else None,
        )
    except BaseException:
        if recursive_enabled:
            release_alive(root_session_id)
        raise
    await wait_for_background_launch(background_session_id(agent_context), task_id)
    return launch_message(task_id, launch.agent_id)


def create_run_subtask_tool(model_name: str | None) -> FunctionTool:
    """Select per-agent wording while preserving SDK invocation and error policies."""
    if is_gpt6_or_newer_model(model_name):
        description = GPT6_RUN_SUBTASK_DOCS
    elif resolve_prompt_profile(model_name).family is PromptFamily.DEEPSEEK:
        description = NEUTRAL_RUN_SUBTASK_DOCS
    else:
        return run_subtask
    adapted = copy.copy(run_subtask)
    adapted.description = description
    return adapted
