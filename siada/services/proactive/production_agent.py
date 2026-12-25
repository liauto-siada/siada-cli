"""Fresh SDK execution context with dedicated production tool registration."""

import asyncio
import json
from time import perf_counter
from typing import TYPE_CHECKING

from siada.services.proactive.production_prompts import production_input, production_instructions
from siada.services.proactive.production_logging import production_event

if TYPE_CHECKING:
    from agents import RunConfig, Tool
    from siada.foundation.code_agent_context import CodeAgentContext
    from siada.services.proactive.application_database import ApplicationDatabase


def get_production_tools(
    model_name: str, database: "ApplicationDatabase",
) -> list["Tool"]:
    """Register native file tools and immediate business database access."""
    from agents import function_tool
    from siada.agent_hub.coder.prompt.selection.model_features import uses_native_patch_file_tools
    from siada.tools.coder.file_operator import edit
    from siada.tools.coder.file_search import regex_search_files
    from siada.tools.coder.native_file_tools import create_native_apply_patch_tool, read_file
    from siada.tools.coder.run_cmd import run_cmd
    from siada.tools.coder.run_powershell import get_run_powershell_tool_if_available
    from siada.tools.todo import todo_write

    @function_tool
    async def application_tags(request_json: str) -> str:
        """Manage shared short tags for topics and goals.

        Pass a serialized JSON object with operation:
        list: {operation:"list"} returns ALL tags with stable IDs and names.
        create: {operation:"create",name} creates a tag.
        update: {operation:"update",id,name,expected_name} renames a tag, retaining its ID and links.
        applications: {operation:"applications",id} returns all linked topics/goals.
        link/unlink: {operation:"link"|"unlink",tag_id,application_type:"topic"|"goal",application_id}.
        Links are many-to-many; repeating a link preserves its identity.
        Tag every new topic or goal: list ALL tags, choose a suitable existing one,
        or create one when none fits, then link it to the saved application.
        For existing topics/goals, read their current tags through application_database
        get and decide whether to keep, add or remove associations after the update.
        Use a short word or phrase in the tag's language, avoiding full sentences.
        """
        return json.dumps(await database.tags(json.loads(request_json)), ensure_ascii=False)

    @function_tool
    async def application_database(request_json: str) -> str:
        r"""Query or immediately update the application database.

        Pass request_json as a JSON object serialized to a string.
        Query: {operation:"query",sql,parameters:[]}. Use read-only SQL SELECT
        with JSON positional or named parameters. Results contain rows and
        truncated, limited to 200 rows; use LIMIT/OFFSET or ID filters for more.

        Cloud query syntax: send one SELECT with a FROM clause per call, without
        comments or a trailing semicolon. Use unquoted logical table and column names from
        Application storage fields, JOIN/INNER JOIN or LEFT [OUTER] JOIN with
        ON, and WHERE, GROUP BY, HAVING or ORDER BY as needed. For pagination,
        use LIMIT n OFFSET m with nonnegative integers. Bind scalar JSON values
        with ? and an array or :name and an object.
        UNION/UNION ALL and other set operations, WITH/CTEs, subqueries
        (including EXISTS, IN (SELECT ...) and derived tables), comma joins,
        other join types, locking clauses and SELECT INTO are unsupported.
        Supported functions are COUNT, MIN, MAX, SUM, AVG, COALESCE, LOWER,
        UPPER, LENGTH, DATE, INSTR, JSON_CONTAINS, JSON_QUOTE and JSON_LENGTH.
        To combine independent lookups, issue separate queries and combine
        their results. For an invalid_query error, revise the SQL before retrying.

        Read a topic or goal with its current tags:
        {operation:"get",table:"topics"|"goals",id}. Returns row with tags:[{id,name}]
        and computed file_paths. Use get before updating an existing topic or goal.
        With cloud storage, topic get returns Markdown in content. Save Markdown with
        {operation:"save_topic_content",table:"topics",id,content,expected_reference}
        using row.content_path from get, or null for a newly inserted topic.
        Write: {operation:"insert"|"update"|"delete",table,id?,values:{},
        expected_row_version?,source_entry_ids?,initial_todo?}. Supply id for update/delete and the row_version
        read as expected_row_version when updating goals or goal_progress.
        Each write commits before returning; read saved state and reuse IDs on retry.
        For a goal insert triggered by a saved note, pass initial_todo with its title
        and optional business fields and source_entry_ids with the supporting trigger
        note IDs. The tool creates the goal, first todo and source links together.
        The response includes the saved initial_todo with its ID.

        Follow Application storage fields in the system prompt for field names,
        SQL versus JSON types, creation/update rules and file targets.
        Delete only removes non-review application_entry_relations.

        Progress status is todo/done. Done requires completed_at; on insert or
        status change the tool fills it when omitted, and reopening clears it
        when omitted. Todo changes recompute their owning goal's completion.
        Only todos may have scheduled_date or estimated_hours.

        Update an existing review by id.
        Returned row contains saved data.

        Example tool arguments (replace IDs and versions with actual queried values):
        Query a goal and its version:
        {"request_json":"{\"operation\":\"query\",\"sql\":\"SELECT id,title,row_version FROM goals WHERE id=?\",\"parameters\":[12]}"}
        Update that goal after the query returns id=12 and row_version=3:
        {"request_json":"{\"operation\":\"update\",\"table\":\"goals\",\"id\":12,\"values\":{\"title\":\"Build a reading habit\"},\"expected_row_version\":3}"}
        """
        request = json.loads(request_json)
        return json.dumps(await database(request), ensure_ascii=False)

    file_tools = (
        [read_file, create_native_apply_patch_tool()]
        if uses_native_patch_file_tools(model_name)
        else [edit]
    )
    tools = [*file_tools, regex_search_files, run_cmd, todo_write]
    pwsh = get_run_powershell_tool_if_available()
    if pwsh is not None:
        tools.append(pwsh)
    tools.append(application_database)
    tools.append(application_tags)
    return tools


def create_production_context(
    agent_name: str, work_dir: str,
) -> tuple[str, "RunConfig", "CodeAgentContext"]:
    """Create a fresh daemon context using the configured production model route."""
    from agents import RunConfig
    from siada.config.conf_store import get_conf_section
    from siada.foundation.code_agent_context import CodeAgentContext
    from siada.foundation.code_agent_context import RuntimeSource
    from siada.entrypoint.interaction.running_config import RunningConfig
    from siada.models.model_run_config import ModelRunConfig
    from siada.session.session_models import RunningSession
    from siada.provider.provider_factory import get_provider, resolve_provider_by_model
    from siada.services.model_wrapper import ModelProviderWrapper

    defaults = ModelRunConfig.get_default_config()
    config = get_conf_section("llm_config")
    model = config.get("model") or defaults.model_name
    provider = resolve_provider_by_model(model, config.get("provider") or defaults.provider or "default")
    run_config = RunConfig(model=model, model_provider=ModelProviderWrapper(get_provider(provider)),
                           tracing_disabled=True)
    model_config = ModelRunConfig(model)
    model_config.provider = provider
    session = RunningSession(RunningConfig(
        llm_config=model_config, io=None, workspace=work_dir,
        agent_name=agent_name, interactive=False, console_output=False,
        enable_notification=False,
    ))
    context = CodeAgentContext(root_dir=work_dir, interactive_mode=False,
                               runtime_source=RuntimeSource.DAEMON, session=session)
    context.provider = provider
    return model, run_config, context


async def run_production_agent(
    task: dict, snapshot: dict, database: "ApplicationDatabase", *, profile_reader=None,
) -> dict:
    from agents import Agent, Runner
    from siada.foundation.context import agent_name_scope
    from siada.services.proactive.production_references import production_references
    from siada.services.proactive.work_logging import proactive_work_log

    model, run_config, context = create_production_context("ApplicationDataUpdate", task["work_dir"])
    tools = get_production_tools(model, database)
    reference = task.get("reference")
    if reference is None:
        # Direct callers without the engine still receive loaded reference context.
        reference = await production_references(profile_reader)
    if task.get("review_type") == "daily":
        from siada.agent_hub.context_filter.utils import calculate_tokens
        from siada.provider.token_counting import context_token_counting_info
        from siada.services.proactive.review_budget import FIRST_INPUT, SYSTEM, daily_request
        from siada.services.proactive.review_cli import estimate

        route = context_token_counting_info(context)
        window = context.model_run_config.context_window
        limit = min(FIRST_INPUT, window * FIRST_INPUT // 272_000) if window else FIRST_INPUT

        def count(system: str, message: str) -> int:
            items = [{"role": "system", "content": system}, {"role": "user", "content": message}]
            diagnostics = {}
            tokens = calculate_tokens(model, items, tools=tools, counting_info=route, diagnostics=diagnostics)
            if "char_fallback" in diagnostics.get("tokenizer_source", ""):
                return max(tokens, estimate(system) + estimate(message) + SYSTEM)
            return tokens

        def count_material(text: str) -> int:
            return max(estimate(text), calculate_tokens(model, text, counting_info=route))

        instructions, message = await asyncio.to_thread(
            daily_request, task, reference, count, limit, count_material,
        )
    else:
        instructions = production_instructions(task["storage"], reference)
        message = production_input(task)
    agent = Agent(name="ApplicationDataUpdate", instructions=instructions, tools=tools)
    application_type = task.get("application_type")
    with agent_name_scope("ApplicationDataUpdate"):
        async with asyncio.timeout(240):
            started = perf_counter()
            production_event("model_run_started", task=task, input_entry_count=len(snapshot.get("entries", [])))
            async with proactive_work_log(task, model) as hooks:
                hooks.bind_native_patch_logging(tools)
                await Runner.run(agent, message, context=context,
                                 run_config=run_config, max_turns=16, hooks=hooks)
            await database.runtime.read(database.tags.validate, application_type)
            production_event("model_run_completed", task=task, database_updated=any(database.result.values()),
                             duration_seconds=round(perf_counter() - started, 3))
    return database.result