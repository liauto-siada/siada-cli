"""
ControllerUI — ACP presentation sidecar for the interaction Controller.

Extracts the ACP-only UI logic (session titles, banner_info,
frontend notification plumbing and deferred-rendering history sync) out of
Controller so the main interaction loop stays focused on turn/session flow.

Scope rules:
- ACP only. Non-ACP configurations render nothing through this class — the
  interactive Controller requires ACP. No Rich, no prompt_toolkit, no
  terminal clear, no traditional banner.
- Wire payloads (JSON-RPC messages built via ACPMessageBuilder) are kept
  byte-for-byte identical to the previous Controller implementation.
"""

import asyncio
import collections
import json
import threading
import time
from typing import Any, Callable, Optional

from siada.foundation.logging import logger as logging
from siada.session.session_models import RunningSession
from siada.support.slash_commands import SlashCommands, get_argument_hint


class ControllerUI:
    """ACP presentation logic for a Controller.

    Args:
        config: RunningConfig (acp_mode, io with acp_adapter, llm_config, ...).
        slash_commands: SlashCommands instance used to enumerate banner commands.
        get_session: zero-argument callback returning the *current*
            RunningSession. Resolved on every use so that after a /clear swap
            all notifications/history syncs automatically target the new
            session (never a stale one).
    """

    def __init__(
        self,
        config: Any,
        slash_commands: Any,
        get_session: Callable[[], Optional[RunningSession]],
    ):
        self.config = config
        self.slash_commands = slash_commands
        self._get_session = get_session

        # One-shot title generation guard for the current session.
        self._session_title_sent: bool = False

        # Deferred-rendering history state: this process's last confirmed
        # transcript signature and native item count for the current session.
        # Fully owned by ControllerUI (see sync_history_state/reset_history_state).
        self._known_sig: str = ""
        self._known_count: int = 0
        self._known_snapshot: str | None = None
        self._snapshot_lock = threading.Lock()
        self._snapshot_epoch: int = 0
        self._pending_snapshot_transitions: dict[str, str] = {}
        from uuid import uuid4

        self._history_binding_lock = threading.Lock()
        self._history_nonce = uuid4().hex
        self._sent_history_binding: dict | None = None
        self._history_generation: int = 0
        self._cancel_state_lock = threading.Lock()
        self._recent_silent_cancels: dict[tuple[str, str], tuple[float, bool]] = {}
        self._seen_cancel_request_ids: collections.deque[str] = collections.deque(maxlen=128)

        # Set by close(); prevents sends after shutdown.
        self._exiting: bool = False

    # ------------------------------------------------------------------ #
    # Low-level ACP send helper
    def set_processing(self, processing: bool) -> None:
        from siada.io.acp.message_builder import ACPMessageBuilder

        self._send_if_acp(ACPMessageBuilder().build_session_update(
            reason="processing_started" if processing else "input_ready",
            content="",
            metadata={"animation_control": "start" if processing else "stop"},
        ))

    def send_cancelled(self, message: str) -> None:
        from siada.io.acp.message_builder import ACPMessageBuilder

        self._send_if_acp(ACPMessageBuilder().build_cancelled(message))

    def _set_known_snapshot(self, snapshot_id: str | None) -> None:
        with self._snapshot_lock:
            self._known_snapshot = snapshot_id
            self._snapshot_epoch += 1
            self._pending_snapshot_transitions.clear()

    def remember_history_state(self, session: RunningSession | None) -> None:
        """Record our own completed turn without replaying it to the UI."""
        if session and session.openai_session:
            self._known_sig = session.openai_session.last_signature
            self._known_count = session.openai_session.native_item_count
            from siada.services.file_session import FileSession

            if isinstance(session.openai_session, FileSession):
                snapshot_id = session.openai_session.history_snapshot_id()
                self._set_known_snapshot(snapshot_id)
                self.publish_history_binding(session)

    def _advance_known_snapshot(
        self,
        before_snapshot: str | None,
        after_snapshot: str | None,
        *,
        epoch: int,
    ) -> None:
        """Advance _known_snapshot along contiguous local commit transitions only."""
        if before_snapshot is None or after_snapshot is None:
            return
        with self._snapshot_lock:
            if self._known_snapshot is None or epoch != self._snapshot_epoch:
                return
            if (
                len(self._pending_snapshot_transitions) >= 64
                and before_snapshot not in self._pending_snapshot_transitions
            ):
                # Evict the oldest orphaned edge so external-write gaps stay bounded.
                self._pending_snapshot_transitions.pop(next(iter(self._pending_snapshot_transitions)))
            self._pending_snapshot_transitions[before_snapshot] = after_snapshot
            while self._known_snapshot in self._pending_snapshot_transitions:
                self._known_snapshot = self._pending_snapshot_transitions.pop(self._known_snapshot)

    def history_generation(self) -> int:
        with self._history_binding_lock:
            return self._history_generation

    def _history_binding(self, session: RunningSession) -> dict | None:
        from siada.services.file_session import FileSession

        store = getattr(session, "openai_session", None)
        with self._history_binding_lock:
            nonce = self._history_nonce
        return store.frontend_history_binding(nonce) if isinstance(store, FileSession) else None

    def publish_history_binding(self, session: RunningSession) -> None:
        binding = self._history_binding(session)
        with self._history_binding_lock:
            if binding == self._sent_history_binding:
                return
            self._sent_history_binding = binding
        self.send_notification("ui/historyOperationBinding", binding or {})

    def _record_silent_cancel(
        self,
        *,
        session_id: str,
        turn_id: str | None,
        request_id: str | None,
        silent: bool,
    ) -> bool:
        """Record a turn-cancel once per requestId; returns False on duplicate replay."""
        now = time.monotonic()
        with self._cancel_state_lock:
            if request_id is not None:
                if request_id in self._seen_cancel_request_ids:
                    return False
                self._seen_cancel_request_ids.append(request_id)
            if turn_id is not None:
                self._recent_silent_cancels = {
                    key: value
                    for key, value in self._recent_silent_cancels.items()
                    if (now - value[0]) <= 30.0
                }
                self._recent_silent_cancels[(session_id, turn_id)] = (now, silent)
        return True

    def _persist_frontend_operation(
        self,
        store: Any,
        params: dict,
        nonce: str,
        *,
        received_at: str,
        snapshot_epoch: int,
    ) -> tuple[dict | None, bool]:
        try:
            recorded, created, before_snapshot, after_snapshot = store.record_frontend_operation_result(
                params, nonce, received_at=received_at,
            )
        except Exception as error:
            logging.warning(f"[ControllerUI] Failed to record frontend operation: {error}")
            return None, False
        if recorded is None or not created:
            return recorded, False
        self._advance_known_snapshot(before_snapshot, after_snapshot, epoch=snapshot_epoch)
        return recorded, True

    def handle_stdin_history_operation(
        self,
        params: dict,
        *,
        schedule_persist: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        """Handle ui/historyOperation on the stdin reader thread without stalling ETX on cancel."""
        if not isinstance(params, dict):
            return
        if params.get("type") != "ui.cancel_requested":
            self.record_history_operation(params)
            return

        from siada.services import session_jsonl
        from siada.services.file_session import FileSession
        from siada.services.history_operation import operation_payload, valid_identifier

        payload = operation_payload("ui.cancel_requested", params.get("payload"))
        request_id = params.get("requestId")
        if payload is None or not valid_identifier(request_id):
            return
        session = self._get_session()
        store = getattr(session, "openai_session", None)
        with self._history_binding_lock:
            nonce = self._history_nonce
            sent_binding = self._sent_history_binding
        if (
            not isinstance(store, FileSession)
            or not isinstance(sent_binding, dict)
            or params.get("sessionId") != store.session_id
            or sent_binding.get("sessionId") != store.session_id
            or params.get("binding") != sent_binding.get("binding")
        ):
            return

        # Validate in memory and bind the target turn immediately so the stdin
        # reader can proceed to the following ETX byte without waiting on disk.
        target_session_id = store.session_id
        target_turn_id = (
            session_jsonl.active_turn_id(store)
            if payload.get("target_kind") == "turn"
            else None
        )
        accepted = self._record_silent_cancel(
            session_id=target_session_id,
            turn_id=target_turn_id,
            request_id=request_id,
            silent=payload.get("silent") is True,
        )
        if not accepted:
            return

        received_at = session_jsonl.timestamp()
        with self._snapshot_lock:
            snapshot_epoch = self._snapshot_epoch
        persist_op = dict(params)

        def _persist() -> None:
            self._persist_frontend_operation(
                store,
                persist_op,
                nonce,
                received_at=received_at,
                snapshot_epoch=snapshot_epoch,
            )

        if schedule_persist is not None:
            schedule_persist(_persist)
        else:
            threading.Thread(
                target=_persist,
                daemon=True,
                name="cancel-audit-persist",
            ).start()

    def record_history_operation(self, params: dict) -> None:
        from siada.services.file_session import FileSession
        from siada.services import session_jsonl

        received_at = session_jsonl.timestamp()
        with self._history_binding_lock:
            nonce = self._history_nonce
        session = self._get_session()
        store = getattr(session, "openai_session", None)
        if not isinstance(params, dict) or not isinstance(store, FileSession):
            return
        # Bind target session and turn on arrival so slow persistence never leaks into a later turn.
        target_session_id = store.session_id
        target_turn_id = session_jsonl.active_turn_id(store)
        with self._snapshot_lock:
            snapshot_epoch = self._snapshot_epoch
        recorded, created = self._persist_frontend_operation(
            store, params, nonce, received_at=received_at, snapshot_epoch=snapshot_epoch,
        )
        if recorded is None or not created:
            return
        if (
            recorded["type"] == "ui.cancel_requested"
            and recorded["payload"].get("target_kind") == "turn"
            and target_turn_id is not None
        ):
            self._record_silent_cancel(
                session_id=target_session_id,
                turn_id=target_turn_id,
                request_id=recorded.get("request_id"),
                silent=recorded["payload"].get("silent") is True,
            )

    def consume_silent_cancel(
        self,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        max_age_seconds: float = 5.0,
    ) -> bool:
        """Return whether the validated turn-cancel for this session/turn requested silent suppression."""
        if not session_id or not turn_id:
            return False
        now = time.monotonic()
        with self._cancel_state_lock:
            entry = self._recent_silent_cancels.pop((session_id, turn_id), None)
        if entry is None:
            return False
        recorded_at, silent = entry
        return silent and (now - recorded_at) <= max_age_seconds

    def record_transcript_item(
        self,
        kind: str,
        content: str,
        *,
        hook_event: str | None = None,
        hook_status: str | None = None,
        command: str | None = None,
        command_id: str | None = None,
        error: bool | None = None,
        request_id: str | None = None,
    ) -> None:
        from siada.foundation.context import get_context_var
        from siada.foundation.log_context import REQUEST_ID
        from siada.services.file_session import FileSession

        session = self._get_session()
        store = getattr(session, "openai_session", None)
        if not isinstance(store, FileSession):
            return
        resolved_request_id = request_id
        if resolved_request_id is None:
            ctx_req = get_context_var(REQUEST_ID)
            if isinstance(ctx_req, str) and ctx_req:
                resolved_request_id = ctx_req
        with self._snapshot_lock:
            snapshot_epoch = self._snapshot_epoch
        try:
            recorded, before_snapshot, after_snapshot = store.record_transcript_item_result(
                kind,
                content,
                hook_event=hook_event,
                hook_status=hook_status,
                command=command,
                command_id=command_id,
                error=error,
                request_id=resolved_request_id,
            )
            if recorded is not None:
                self._advance_known_snapshot(before_snapshot, after_snapshot, epoch=snapshot_epoch)
        except Exception as exc:
            logging.warning(f"[ControllerUI] Failed to record transcript item: {exc}")

    def register_transcript_observer(self) -> None:
        """Bind main-transcript display persistence on IO for active interactive runs."""
        if not self.config.acp_mode or not self.config.io:
            return
        self.config.io._transcript_observer = self.record_transcript_item
        self.config.io._consume_silent_cancel = self.consume_silent_cancel

    # ------------------------------------------------------------------ #
    def _send_if_acp(self, message: Any) -> Any:
        """Send one built ACP message through the adapter when ACP is active.

        Mirrors the previous Controller call pattern
        ``io.acp_adapter._send_if_acp(lambda m=msg: m)``.
        """
        if self._exiting or not self.config.acp_mode:
            return None
        adapter = getattr(getattr(self.config, "io", None), "acp_adapter", None)
        if adapter is None:
            return None
        try:
            return adapter._send_if_acp(lambda m=message: m)
        except Exception as e:
            logging.warning(f"[ControllerUI] Failed to send ACP message: {e}")
            return None

    # ------------------------------------------------------------------ #
    # Session title
    # ------------------------------------------------------------------ #
    def send_session_title_async(self, user_text: str) -> None:
        """Generate a session title on a background thread and push it via ACP.

        Fire-and-forget: never blocks the main turn. Guarded by
        ``self._session_title_sent`` so it runs at most once per controller
        session; the guard is re-armed on failure or when the session was
        swapped (e.g. /clear) mid-generation, so the next user message can
        produce a title for the new session.

        The session is captured when the worker starts; if a /clear replaces
        it while the fast-LLM call is still running, the stale title is
        dropped instead of being pushed to the new session.
        """
        if self._exiting or not self.config.acp_mode or self._session_title_sent:
            return
        self._session_title_sent = True

        session = self._get_session()
        if session is None:
            self._session_title_sent = False
            return

        def _generate_and_send():
            try:
                from siada.services.session_title import generate_session_title

                title = asyncio.run(generate_session_title(user_text))
                if not title:
                    if self._get_session() is session:
                        self._session_title_sent = False
                    return

                # After /clear the controller holds a fresh session; never
                # attach the old session's title to it.
                if self._get_session() is not session:
                    logging.debug(
                        "[ControllerUI] Session changed during title generation; "
                        "dropping stale title"
                    )
                    return

                # Persist alongside the terminal title so completion
                # notifications can reference the same value.
                session.state.session_title = title

                from siada.io.acp.message_builder import ACPMessageBuilder

                builder = ACPMessageBuilder()
                msg = builder.build_session_update(
                    reason="session_title",
                    content=title,
                )
                self._send_if_acp(msg)
                logging.debug(f"[ControllerUI] Session title sent: {title}")
            except Exception as e:
                logging.debug(f"[ControllerUI] Session title generation failed: {e}")
                if self._get_session() is session:
                    self._session_title_sent = False

        t = threading.Thread(target=_generate_and_send, daemon=True)
        t.start()

    # ------------------------------------------------------------------ #
    # Custom notifications + frontend → backend plumbing
    # ------------------------------------------------------------------ #
    def send_notification(self, method: str, params: dict) -> None:
        """Send a custom JSON-RPC ACP notification to the frontend."""
        try:
            from siada.io.acp.message_builder import ACPMessageBuilder

            notification = ACPMessageBuilder().build_custom_notification(
                method=method,
                params=params,
            )
            self._send_if_acp(notification)
        except Exception as e:
            logging.warning(
                f"[ControllerUI] Failed to send ACP notification {method}: {e}"
            )

    def handle_pull_history(self, params: dict | None = None) -> None:
        """Handle a frontend session/pullHistory notification for the current session."""
        force_snapshot = isinstance(params, dict) and params.get("forceSnapshot") is True
        self.sync_history_state(self._get_session(), force_snapshot=force_snapshot)

    def register_notification_handler(
        self, diff_handler: Callable[[str, dict], None] | None = None,
    ) -> None:
        """Register the IO callback dispatching frontend JSON-RPC notifications.

        The handler always resolves the session through ``_get_session()``, so
        after a /clear the very same callback targets the new session.
        ``diff_handler`` receives diff/commit requests as ``(method, params)``;
        the caller must be thread-safe because this runs in a worker thread.
        """
        if not self.config.acp_mode or not self.config.io:
            return

        def notification_handler(method: str, params: dict):
            if method == "session/pullHistory":
                self.handle_pull_history(params)
            elif method == "ui/historyOperation":
                self.record_history_operation(params)
            elif method in ("ui/requestDiffFile", "_ui/requestDiffFile",
                            "ui/requestCommitFiles", "_ui/requestCommitFiles",
                            "ui/requestDiffRefresh", "_ui/requestDiffRefresh",
                            "ui/requestMentions"):
                if diff_handler is not None:
                    diff_handler(method, params if isinstance(params, dict) else {})
            else:
                logging.debug(f"[ControllerUI] Unhandled notification: {method}")

        self.config.io._notification_handler = notification_handler
        logging.info("[ControllerUI] Registered ACP notification handler on IO")

    # ------------------------------------------------------------------ #
    # Deferred-rendering history sync
    # ------------------------------------------------------------------ #
    def prepare_history_sync(
        self,
        session: Optional[RunningSession],
        *,
        force_snapshot: bool = False,
    ) -> tuple[str, Any, dict]:
        """Read and project disk history off the event loop without mutating ControllerUI state."""
        if not session or not session.openai_session:
            logging.info("[ControllerUI] pullHistory: no session, sending done immediately")
            return ("empty", None, {})

        file_session = session.openai_session
        try:
            from siada.services.file_session import FileSession
            from siada.services.session_jsonl import HISTORY_JSONL
            from siada.support.history_display import format_history_snapshot

            if isinstance(file_session, FileSession) and file_session.history_file.name == HISTORY_JSONL:
                with self._snapshot_lock:
                    known_snapshot = None if force_snapshot else self._known_snapshot
                snapshot = file_session.read_history_events(
                    known_snapshot_id=known_snapshot,
                )
                if snapshot is None:
                    return ("jsonl", None, {})
                payload = format_history_snapshot(*snapshot)
                return ("jsonl", payload["snapshotId"], payload)

            # This process's saved known state (set after each turn / sync).
            known_sig = self._known_sig
            known_count = self._known_count

            # Read current disk state (may have been updated by another process).
            loop = asyncio.new_event_loop()
            try:
                disk_items = loop.run_until_complete(file_session.get_history_items(include_injected=False))
            finally:
                loop.close()

            # Compare disk signature (from signature.json, written by any
            # writer) with this process's known signature.
            disk_sig = file_session.last_signature

            logging.info(
                f"[ControllerUI] pullHistory: known_sig={known_sig[:8] if known_sig else '(empty)'}, "
                f"disk_sig={disk_sig[:8] if disk_sig else '(empty)'}, "
                f"known_count={known_count}, disk_count={len(disk_items)}"
            )

            # First time (empty sig) or no change — sync state, no messages.
            if known_sig == "" or disk_sig == known_sig:
                logging.info(
                    f"[ControllerUI] pullHistory: no divergence "
                    f"(first_time={known_sig == ''}, same_sig={disk_sig == known_sig}), "
                    f"synced to sig={disk_sig[:8] if disk_sig else '(empty)'}, count={len(disk_items)}"
                )
                return ("legacy", (disk_sig, len(disk_items)), {})

            # Session diverged — extract new items via incremental slicing.
            new_items = (
                disk_items[known_count:] if len(disk_items) > known_count else disk_items
            )

            from siada.support.message_classifier import format_native_items_for_display

            messages = format_native_items_for_display(new_items) if new_items else []

            logging.info(
                f"[ControllerUI] pullHistory: DIVERGED, sent {len(messages)} messages "
                f"(new_items={len(new_items)}, known_count={known_count}, "
                f"disk_count={len(disk_items)}, new_sig={disk_sig[:8] if disk_sig else '(empty)'})"
            )
            return ("legacy", (disk_sig, len(disk_items)), {"messages": messages if messages else []})

        except Exception as e:
            logging.warning(f"[ControllerUI] Failed to handle pullHistory: {e}")
            return ("error", None, {})

    def _apply_history_sync_result(self, result: tuple[str, Any, dict]) -> None:
        mode, state_update, payload = result
        if mode == "jsonl" and state_update is not None:
            self._set_known_snapshot(state_update)
        elif mode == "legacy" and state_update is not None:
            self._known_sig, self._known_count = state_update
        self.send_notification("session/pullHistoryDone", payload)

    def complete_history_sync(
        self,
        expected_session: Optional[RunningSession],
        expected_generation: int,
        result: tuple[str, Any, dict],
    ) -> bool:
        """Commit a background pullHistory result only if the active session has not switched."""
        if self._get_session() is not expected_session or self.history_generation() != expected_generation:
            logging.debug("[ControllerUI] Discarding stale pullHistory result after session switch")
            return False
        self._apply_history_sync_result(result)
        return True

    def sync_history_state(self, session: Optional[RunningSession], *, force_snapshot: bool = False) -> None:
        """Handle a frontend session/pullHistory request.

        Compares this process's known transcript state (signature + count)
        against the on-disk FileSession and pushes any diverged messages to
        the frontend in a single atomic pullHistoryDone notification.
        """
        result = self.prepare_history_sync(session, force_snapshot=force_snapshot)
        self._apply_history_sync_result(result)

    def reset_history_state(self) -> None:
        """Forget the known transcript state (called after /clear or resume)."""
        self._known_sig = ""
        self._known_count = 0
        self._set_known_snapshot(None)
        with self._cancel_state_lock:
            self._recent_silent_cancels.clear()
            self._seen_cancel_request_ids.clear()
        from uuid import uuid4

        with self._history_binding_lock:
            self._history_nonce = uuid4().hex
            self._sent_history_binding = None
            self._history_generation += 1
        self._session_title_sent = False

    # ------------------------------------------------------------------ #
    # Banner info
    # ------------------------------------------------------------------ #
    def show_announcements(self, *, startup_pending: bool = False) -> None:
        """Push the banner_info payload over ACP (no-op outside ACP mode).

        """
        if not self.config.acp_mode:
            return

        import os

        from siada import __version__
        from siada.io.acp.message_builder import ACPMessageBuilder

        logging.info(
            f"[ControllerUI] show_announcements called, acp_mode={self.config.acp_mode}"
        )

        # Slash commands with descriptions + argument hints.
        slash_commands = []
        if self.slash_commands:
            try:
                session = self._get_session()
                commands = self.slash_commands.get_commands(session)
                for cmd in commands:
                    cmd_name = cmd[1:]  # strip leading '/'
                    cmd_method_name = f"cmd_{cmd_name}".replace("-", "_")
                    cmd_method = getattr(self.slash_commands, cmd_method_name, None)
                    description = ""
                    if cmd_method and cmd_method.__doc__:
                        description = cmd_method.__doc__.strip()
                    slash_commands.append(
                        {
                            "name": cmd_name,
                            "description": description,
                            "argument_hint": get_argument_hint(
                                cmd_name, self.config.llm_config,
                            ),
                            "execution_mode": SlashCommands.get_execution_mode(cmd_name),
                        }
                    )
            except Exception as e:
                logging.warning(f"[ControllerUI] Failed to get slash commands: {e}")

        # Checkpoint files (most recent 50).
        checkpoints = []
        session = self._get_session()
        try:
            if session and getattr(session, "checkpoint_service", None):
                checkpoint_files = session.checkpoint_service.list_checkpoint_files(
                    session.session_id
                )
                for cp_file in checkpoint_files[:50]:
                    checkpoints.append(
                        {
                            "file_name": cp_file.file_name,
                            "timestamp": cp_file.timestamp_str,
                            "tool": cp_file.tool_placeholder,
                            "modified_files": cp_file.modified_files_placeholder,
                        }
                    )
                logging.info(f"[ControllerUI] Found {len(checkpoints)} checkpoint files")
        except Exception as e:
            logging.warning(f"[ControllerUI] Failed to get checkpoint files: {e}")

        # Session identity + project hash for the frontend.
        session_id = None
        project_hash = None
        if session:
            session_id = getattr(session, "session_id", None)
            workspace = getattr(self.config, "workspace", None)
            if workspace:
                from siada.utils import DirectoryUtils

                project_hash = DirectoryUtils.get_file_path_hash(workspace)

        # Memory master switch, mirrored from conf.yaml at startup.
        _memory_enabled = getattr(self.config, "memory_enabled", True)

        banner_info = {
            "version": __version__,
            "working_dir": os.getcwd(),
            "agent": self.config.agent_name,
            "provider": self.config.llm_config.provider,
            "model": self.config.llm_config.model_name,
            "thinking_tokens": self.config.llm_config.get_thinking_tokens(),
            "reasoning_effort": self.config.llm_config.get_reasoning_effort(),
            "thinking_enabled": self.config.llm_config.enable_thinking,
            "parallel_tool_calls": self.config.llm_config.parallel_tool_calls,
            "slash_commands": slash_commands,
            "checkpoints": checkpoints,
            "session_id": session_id,
            "project_hash": project_hash,
            "memory_enabled": _memory_enabled,
            "theme": self._resolve_ui_theme(),
        }
        session = self._get_session()
        if startup_pending:
            banner_info["startup_pending"] = True
        binding = self._history_binding(session) if session is not None and not startup_pending else None
        if binding is not None:
            banner_info["history_operation_binding"] = binding
        with self._history_binding_lock:
            self._sent_history_binding = binding

        logging.info(
            f"[ControllerUI] Sending banner_info in ACP mode with {len(slash_commands)} commands"
        )

        try:
            builder = ACPMessageBuilder()
            result = self._send_if_acp(
                builder.build_session_update(
                    reason="banner_info",
                    content=json.dumps(banner_info),
                    metadata={"type": "banner"},
                )
            )
            logging.info(f"[ControllerUI] Banner info sent via _send_if_acp, result={result}")
        except Exception as e:
            logging.error(f"[ControllerUI] Failed to send banner_info: {e}", exc_info=True)

    def _resolve_ui_theme(self) -> str:
        """Resolve the configured UI theme to a concrete 'dark'|'light' value.

        Reads ``ui.theme`` from conf.yaml (dark by default). Legacy automatic
        and unknown values use dark without terminal or system detection.
        """
        from siada.config.conf_store import get_conf_value

        from siada.io.system_theme_detector import resolve_theme_for_ui

        return resolve_theme_for_ui(get_conf_value("ui.theme", "dark"))

    # ------------------------------------------------------------------ #
    # Shutdown
    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """Mark the UI as exiting and disconnect notifications (idempotent)."""
        self._exiting = True
        self.config.io._notification_handler = None
        self.config.io._transcript_observer = None
        self.config.io._consume_silent_cancel = None
