"""Session resume service."""

from copy import copy
from typing import TYPE_CHECKING, Callable, Optional, Tuple
from siada.services.session_management import SessionManager, SessionData
from siada.session.task_message_state import RealApiMessage
from siada.agent_hub.context_filter.utils import compute_message_signature
from siada.foundation.logging import logger

if TYPE_CHECKING:
    from siada.models.model_run_config import ModelRunConfig


class ResumeService:
    """Handles session lookup, loading, and restoration."""

    def __init__(self, project_root: str):
        self.session_manager = SessionManager(project_root)

    @staticmethod
    def _restore_model_config(
        metadata: dict, current: "ModelRunConfig", *, use_startup_model: bool = False,
        use_startup_effort: bool = False,
        load_fallback: Optional[Callable[[], "ModelRunConfig"]] = None,
    ) -> "ModelRunConfig":
        if "reasoning_effort" not in metadata:
            return current
        model_name = metadata.get("model_name")
        effort = metadata["reasoning_effort"]
        user_effort = metadata.get("user_reasoning_effort")
        if not isinstance(model_name, str) or not model_name or any(
            value is not None and not isinstance(value, str) for value in (effort, user_effort)
        ):
            return current

        if use_startup_model and use_startup_effort:
            return current
        if use_startup_model and model_name != current.model_name:
            if user_effort is None:
                return current
            from siada.models.model_base_config import coerce_reasoning_effort, supports_extra_param

            restored = copy(current)
            restored.user_reasoning_effort = user_effort
            if supports_extra_param(restored.supports_extra_params, "reasoning_effort") is not False:
                restored.reasoning_effort = coerce_reasoning_effort(
                    restored.model_name, user_effort, restored.default_reasoning_effort, restored.effort_choices,
                )
            return restored
        restored = copy(current)
        if not use_startup_model:
            from siada.models.model_run_config import ModelRunConfig
            from siada.provider.provider_factory import resolve_provider_by_model

            try:
                candidate = ModelRunConfig(model_name)
            except ValueError:
                candidate = None
            if candidate is None or candidate.model_name != model_name:
                fallback = load_fallback() if load_fallback is not None else current
                logger.warning(f"Saved session model {model_name!r} is unavailable; using {fallback.model_name!r}")
                return fallback
            if model_name != current.model_name:
                restored = candidate
                restored.provider = resolve_provider_by_model(model_name, current.provider)
        restored.reasoning_effort = effort
        restored.user_reasoning_effort = user_effort
        return restored

    def list_sessions(self, scope: str = 'current') -> str:
        """Return a formatted string listing available sessions.

        scope: 'current' lists sessions for the current project only,
               'all' lists sessions across all projects.
        """
        sessions = self.session_manager.list_sessions(scope=scope)

        if not sessions:
            return "No saved sessions found."

        if scope == 'all':
            lines = ["Available sessions (All Projects):"]
        else:
            lines = [f"Available sessions (Current Project: {self.session_manager.project_name}):"]

        for session in sessions:
            from datetime import datetime
            try:
                last_updated = datetime.fromisoformat(session.last_updated)
                time_str = last_updated.strftime("%Y-%m-%d %H:%M")
            except Exception:
                time_str = session.last_updated

            if scope == 'all':
                lines.append(
                    f"  [{session.index}] [{session.project_name}] {session.first_user_message[:50]} "
                    f"({session.message_count} messages, {time_str})"
                )
            else:
                lines.append(
                    f"  [{session.index}] {session.first_user_message[:50]} "
                    f"({session.message_count} messages, {time_str})"
                )

        if scope == 'all':
            lines.append("\nUsage: /resume <latest|index|session_id>")
            lines.append("       /resume  (show current project only)")
        else:
            lines.append("\nUsage: /resume <latest|index|session_id>")
            lines.append("       /resume --all  (show all projects)")

        return "\n".join(lines)

    def get_session_info(self, identifier: str):
        """Return SessionInfo (metadata only, no full data load) for the given identifier.

        Returns SessionInfo on success, or None if not found.
        """
        try:
            return self.session_manager.find_session(identifier, scope='all')
        except Exception as e:
            logger.error(f"Failed to find session info: {e}")
            return None

    def execute(self, identifier: str = 'latest') -> Optional[Tuple[SessionData, str]]:
        """Load a session by identifier ('latest', numeric index, or session_id).

        Returns (SessionData, message) on success, or (None, error_message) on failure.
        """
        try:
            session_info = self.session_manager.find_session(identifier, scope='all')

            if not session_info:
                return None, f"Session not found: {identifier}"

            # session_path allows loading sessions from other projects
            session_data = self.session_manager.load_session(
                session_info.session_id,
                session_path=session_info.session_path
            )
            session_data.project_root = session_info.project_root

            message = (
                f"Loaded session [{session_info.index}]: {session_info.first_user_message}\n"
                f"Project: {session_info.project_name}\n"
                f"Messages: {session_data.metadata.get('message_count', 0)}\n"
                f"Last updated: {session_info.last_updated}"
            )

            return session_data, message

        except Exception as e:
            logger.error(f"Failed to resume session: {e}")
            return None, f"Error: {str(e)}"

    def restore_to_running_session(
        self, session_data: SessionData, running_session, *, migrate_jsonl: bool = False,
        use_startup_model: bool = False, use_startup_effort: bool = False,
        use_current_model_as_fallback: bool = False,
    ) -> None:
        """Restore session_data into a live session, reusing the original session_id and storage path."""
        try:
            from siada.services.session_runtime_state import load_state

            runtime_state = (load_state(session_data.session_path, session_data.session_id)
                             if session_data.session_path else session_data.runtime_state)
            had_runtime_state = runtime_state is not None
            prepared_context = None
            restored_store = None
            old_session = None
            config = running_session.siada_config

            def load_fallback() -> "ModelRunConfig":
                from siada.config.config_loader import load_conf
                from siada.entrypoint.helpers.model_setup import get_config_from_conf

                return get_config_from_conf(config.io, load_conf())

            restored_model_config = self._restore_model_config(
                session_data.metadata, config.llm_config,
                use_startup_model=use_startup_model, use_startup_effort=use_startup_effort,
                load_fallback=None if use_current_model_as_fallback else load_fallback,
            )
            if session_data.session_path:
                old_session = (
                    running_session.state.openai_session_if_loaded if migrate_jsonl
                    else running_session.state.openai_session
                )
            if session_data.session_path and (
                migrate_jsonl
                or old_session is not None
                or session_data.context_snapshot is not None
                or (session_data.session_path / "api_message.json").exists()
                or (session_data.session_path / "api_history.jsonl").exists()
                or (session_data.session_path / "api_message.jsonl").exists()
            ):
                from siada.services.file_session import FileSession

                restored_store = FileSession.from_file(session_data.session_path / "api_history.json")
                if restored_store.session_id != session_data.session_id:
                    from siada.services.session_storage import SessionStorageError

                    raise SessionStorageError("Restored session identity does not match its storage")
                if restored_store.has_prepared_context:
                    prepared_context = restored_store.get_context_snapshot_sync()
                elif session_data.context_snapshot is not None:
                    from siada.services.session_storage import SessionStorageError

                    raise SessionStorageError("Prepared context disappeared before session restore")

            # Construct storage before mutating the live session.
            new_file_session = None
            if migrate_jsonl and restored_store is not None:
                from siada.session.session_manager import RunningSessionManager

                restored_store.on_items_added = (
                    old_session.on_items_added if old_session is not None
                    else RunningSessionManager._create_telemetry_hook(running_session, config)
                )
                restored_store.project_root = session_data.project_root or self.project_root
                restored_store.model_name = restored_model_config.model_name
                new_file_session = restored_store
            elif session_data.session_path and old_session is not None:
                from siada.services.file_session import FileSession

                new_file_session = FileSession(
                    session_id=session_data.session_id,
                    sessions_dir=session_data.session_path.parent,
                    on_items_added=old_session.on_items_added,
                    project_root=session_data.project_root or self.project_root,
                    model_name=restored_model_config.model_name,
                )
            from siada.services.background_task_state import stage_resume
            from siada.services.session_runtime_state import empty_state

            runtime_state, resume_note = stage_resume(
                new_file_session or restored_store,
                runtime_state or empty_state(session_data.session_id),
                migrate_jsonl=migrate_jsonl,
            )
            # Step 1: adopt the restored session's ID
            running_session.session_id = session_data.session_id
            config.llm_config = restored_model_config
            if session_data.project_root:
                running_session.siada_config.workspace = session_data.project_root
            running_session.state.agent_context = None
            running_session.state.session_title = session_data.metadata.get("title")
            running_session.state.pending_runtime_state = runtime_state
            running_session.state.pending_session_resume_note = resume_note

            # Step 2: redirect FileSession to the original session directory
            if new_file_session is not None:
                running_session.state.openai_session = new_file_session

            # Step 3: restore message history, dropping any function_call items with
            # invalid arguments JSON (and all items that follow them)
            import json as _json

            filtered_items = []
            for item in session_data.items:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "function_call"
                    and isinstance(item.get("arguments"), str)
                ):
                    try:
                        _json.loads(item["arguments"])
                    except (_json.JSONDecodeError, ValueError):
                        logger.warning(
                            f"Dropping function_call item and all subsequent items due to invalid arguments JSON, "
                            f"call_id={item.get('call_id')}, name={item.get('name')}"
                        )
                        break
                filtered_items.append(item)
            running_session.state.task_message_state.reset_message_history(
                message_history=[] if prepared_context is not None else filtered_items
            )

            # Recover todo list from the restored message history.
            # Stored as pending_todos on session state; SiadaRunner will transfer it
            # to context.todos once the context is available.
            try:
                from siada.tools.todo.recovery import extract_todos_from_messages
                if had_runtime_state:
                    from siada.tools.todo.models import TodoItem

                    recovered = [TodoItem.model_validate(item) for item in runtime_state["todos"]]
                else:
                    recovered = extract_todos_from_messages(filtered_items)
                    if recovered and all(item.status == "completed" for item in recovered):
                        recovered = []
                running_session.state.pending_todos = recovered or []
                logger.debug(f"[todo] Staged {len(recovered or [])} recovered todos in pending_todos")
            except Exception as e:
                logger.debug(f"[todo] Failed to recover todos on resume: {e}")

            # Recover goal state from goal.json, same stage-then-consume pattern
            # as pending_todos above — SiadaRunner transfers it to context.goal
            # once the context is available. cmd_resume also reads
            # running_session.state.pending_goal right after this call
            # returns to immediately push the recovered goal's state to the
            # frontend (see SlashCommands.cmd_resume) — the GoalStatusBar
            # would otherwise stay blank until the next conversation turn
            # happens to run SiadaRunner._prepare_context_for_run's lazy
            # pending_goal -> context.goal consumption.
            #
            # Explicitly reset to None first (rather than only overwriting
            # on a hit) so a stale pending_goal from a PREVIOUS resume/goal
            # activity on this same long-lived RunningSession object never
            # leaks into a session that has no goal.json (e.g. the user ran
            # ``/goal clear`` before disconnecting, or resumes a different,
            # goal-less session next).
            running_session.state.pending_goal = None
            running_session.state.pending_goal_loaded = True
            try:
                if session_data.session_path:
                    from siada.services.goal import goal_storage
                    recovered_goal = goal_storage.load_goal(session_data.session_path)
                    if recovered_goal is not None:
                        running_session.state.pending_goal = recovered_goal
                        logger.debug(
                            f"[goal] Staged recovered goal ({recovered_goal.status}) in pending_goal"
                        )
            except Exception as e:
                logger.debug(f"[goal] Failed to recover goal on resume: {e}")

            # Recover unfinished sub-agent / sub-sub-agent work (recursive
            # sub-agent mode only — subagent_persistence.index.json is only
            # ever written when sub_agent.allow_recursive_subagents is on).
            # Same stage-then-consume pattern as pending_goal /
            # pending_todos above: SiadaRunner drains this into
            # context.hook_pending_contexts on the first run after resume,
            # so the main agent sees it as a system message before its next
            # real LLM call.
            running_session.state.pending_subagent_resume_note = None
            try:
                if session_data.session_path:
                    from siada.tools.agent import subagent_persistence
                    unfinished = subagent_persistence.scan_unfinished_from_session_path(
                        session_data.session_path
                    )
                    if unfinished:
                        note = ResumeService._build_subagent_resume_note(unfinished)
                        running_session.state.pending_subagent_resume_note = note
                        logger.info(
                            f"[subagent] Staged resume note for {len(unfinished)} "
                            "unfinished sub-agent(s)"
                        )
            except Exception as e:
                logger.debug(f"[subagent] Failed to scan unfinished sub-agents on resume: {e}")


            from siada.services.session_runtime_state import restore_response_usage

            restore_response_usage(running_session, runtime_state, context_snapshot=prepared_context)
            if prepared_context is not None:
                # Never rebuild runtime input or legacy tracking from UI history.
                running_session.state.task_message_state.reset_real_messages()
                logger.info(f"Prepared context restored (reusing session_id): {session_data.session_id}")
                return

            # Step 4: restore RealApiMessage from api_messages.json.
            # (see _align_last_index for how the tracking anchor is derived)
            # FileSession migration owns the persisted boundary. Legacy mirrors
            # may be aligned in memory but must not rewrite its migration source.
            # Filtered-out items are never compacted, so they appear verbatim at the
            # tail of api_messages. Strip them from the tail before restoring.
            if session_data.api_messages and filtered_items:
                api_messages_to_use = list(session_data.api_messages)
                filtered_out_items = session_data.items[len(filtered_items):]
                for item in reversed(filtered_out_items):
                    if api_messages_to_use and str(api_messages_to_use[-1]) == str(item):
                        api_messages_to_use.pop()
                    else:
                        break
                # The tracking anchor must point at the history position of the
                # LAST message that api_messages already covers — NOT at the end
                # of the history. api_messages is the model-visible snapshot taken
                # *before* the last LLM call, so everything produced after that
                # call (assistant reply, tool calls/outputs, the next user turn)
                # is still missing from it. Anchoring at len(history) - 1 makes the
                # next incremental update start its delta after those items and
                # silently drop them from the model's context.
                #
                # The anchor is resolved by aligning api_messages against the
                # history as a subsequence (history may contain extra items that
                # never reach api_messages, e.g. post-filter goal/todo reminders),
                # and it is computed over native items only because
                # FileSession.get_items() hides cross-session ``_injected`` items
                # from the next LLM input.
                native_items = [
                    item for item in filtered_items
                    if not (isinstance(item, dict) and item.get("_injected"))
                ]
                persisted_last_index = self._align_last_index(native_items, api_messages_to_use)
                if persisted_last_index is None:
                    # Unaligned legacy mirrors need a full refresh. FileSession's
                    # persisted boundary remains available to the request bridge,
                    # even when a summary has no counterpart in UI history.
                    logger.info(
                        "Could not align legacy api_messages mirror with history on resume; "
                        "resetting in-memory tracking"
                    )
                    running_session.state.task_message_state.reset_real_messages()
                    if session_data.session_path and restored_store is None:
                        SessionManager.update_api_messages_tracking(
                            session_data.session_path, -1, ""
                        )
                    return
                persisted_last_signature = compute_message_signature(
                    native_items[persisted_last_index]
                )
                # Only non-FileSession legacy callers persist computed tracking.
                if session_data.session_path and restored_store is None:
                    SessionManager.update_api_messages_tracking(
                        session_data.session_path, persisted_last_index, persisted_last_signature
                    )
                running_session.state.task_message_state.set_real_messages(
                    RealApiMessage(
                        real_api_history=api_messages_to_use,
                        last_index=persisted_last_index,
                        last_signature=persisted_last_signature,
                    )
                )
                # Restore the saved token count so _try_incremental_update only
                # accounts for the delta on the next turn.
                if session_data.api_messages_tokens and not had_runtime_state:
                    from agents.usage import Usage
                    running_session.state.usage = Usage(
                        input_tokens=session_data.api_messages_tokens,
                        output_tokens=0,
                        total_tokens=session_data.api_messages_tokens,
                    )
            else:
                running_session.state.task_message_state.reset_real_messages()
                if session_data.session_path and restored_store is None:
                    SessionManager.update_api_messages_tracking(
                        session_data.session_path, -1, ""
                    )

            logger.info(f"Session restored (reusing session_id): {session_data.session_id}")

        except Exception as e:
            logger.error(f"Failed to restore session: {e}")
            raise

    @staticmethod
    def _build_subagent_resume_note(unfinished: list) -> str:
        """Render unfinished sub-agent entries into a system-message note.

        Consumed by SiadaRunner._prepare_context_for_run, which drains
        ``pending_subagent_resume_note`` into ``context.hook_pending_contexts``
        so it surfaces before the main agent's next real LLM call — the same
        injection channel used for background ``run_subtask``
        completion notices.
        """
        lines = [
            "[Sub-agent resume notice] Saved records report the following "
            f"{len(unfinished)} sub-agent task(s) as unfinished. Resume did not "
            "restart them or verify current execution. Review their progress "
            "before deciding what further work is needed; do not automatically "
            "restart or repeat operations:",
        ]
        for entry in unfinished:
            lines.append(
                f"- id={entry.get('id')} depth={entry.get('depth')} "
                f"parent={entry.get('parent_id') or 'main-agent'} "
                f"title=\"{entry.get('title', '')}\"\n"
                f"  instruction: {entry.get('instruction', '')}"
            )
        return "\n".join(lines)

    @staticmethod
    def _align_last_index(items: list, api_messages: list) -> Optional[int]:
        """Locate the history index of the last message covered by api_messages.

        api_messages is a subsequence of the history: the history can contain
        items that never make it into the model-visible snapshot (post-filter
        goal/todo reminders), and api_messages can contain items with no history
        counterpart (compaction summaries). The pair is aligned from the tail so
        that trailing compaction summaries do not break the match, and the index
        of the last matched history item is returned.

        Returns None when no api_message could be matched at all, which means the
        caller must fall back to a full refresh.
        """
        i = len(items) - 1
        j = len(api_messages) - 1
        anchor: Optional[int] = None
        while i >= 0 and j >= 0:
            if compute_message_signature(items[i]) == compute_message_signature(api_messages[j]):
                if anchor is None:
                    anchor = i
                j -= 1
            i -= 1
        return anchor
