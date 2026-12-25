"""Official ACP SDK adapter for Siada."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, ExitStack
import inspect
import json
import logging
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from siada.foundation.log_context import logged_request, log_fields

from acp import (
    PROTOCOL_VERSION,
    Agent,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    RequestError,
)
from acp.helpers import (
    SessionUpdate,
    start_tool_call,
    update_agent_message_text,
    update_agent_thought_text,
    update_available_commands,
    update_user_message_text,
)
from acp.interfaces import Client
from acp.schema import (
    AgentCapabilities,
    AudioContentBlock,
    AvailableCommand,
    ClientCapabilities,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    Implementation,
    ListSessionsResponse,
    LoadSessionResponse,
    McpCapabilities,
    McpServerStdio,
    PromptCapabilities,
    ResourceContentBlock,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionInfo,
    SessionListCapabilities,
    SessionResumeCapabilities,
    SetSessionConfigOptionResponse,
    TextContentBlock,
)

from siada.acp_server.prompt_content import AcpPrompt, prepare_attachments
from siada.services.background_task_state import ActiveSessionError

logger = logging.getLogger(__name__)

MODEL_CONFIG_OPTION_ID = "model"


def _mcp_servers_to_siada_configs(acp_mcp_servers: list[Any] | None) -> list[Any]:
    """Convert ACP ``mcpServers`` entries (from ``session/new``) into Siada
    ``MCPServerConfig`` objects so the turn runner can connect them.

    ``acp_mcp_servers`` is a list of SDK models (``HttpMcpServer``,
    ``SseMcpServer``, ``McpServerStdio``, ``AcpMcpServer``). ACP-over-ACP
    servers are not supported by Siada and are skipped.
    """
    if not acp_mcp_servers:
        return []
    from siada.config.mcp_config import CHROME_ACP_BROWSER_MCP_NAME, MCPServerConfig

    def _headers_dict(headers: list[Any] | None) -> dict[str, str]:
        result: dict[str, str] = {}
        for header in headers or []:
            name = getattr(header, "name", None)
            value = getattr(header, "value", None)
            if name is not None and value is not None:
                result[str(name)] = str(value)
        return result

    def _env_dict(env: list[Any] | None) -> dict[str, str]:
        result: dict[str, str] = {}
        for variable in env or []:
            name = getattr(variable, "name", None)
            value = getattr(variable, "value", None)
            if name is not None and value is not None:
                result[str(name)] = str(value)
        return result

    configs: list[MCPServerConfig] = []
    for server in acp_mcp_servers:
        server_type = getattr(server, "type", None)
        name = getattr(server, "name", None) or "acp-mcp"
        try:
            if server_type == "http":
                url = getattr(server, "url", None)
                endpoint = urlsplit(url or "") if name == "browser" else None
                is_chrome_browser = (
                    endpoint is not None
                    and endpoint.scheme == "http"
                    and endpoint.hostname == "127.0.0.1"
                    and endpoint.path == "/mcp"
                )
                configs.append(
                    MCPServerConfig(
                        type="http",
                        url=url,
                        headers=_headers_dict(getattr(server, "headers", None)),
                        name=CHROME_ACP_BROWSER_MCP_NAME if is_chrome_browser else None,
                    )
                )
            elif server_type == "sse":
                configs.append(
                    MCPServerConfig(
                        type="sse",
                        url=getattr(server, "url", None),
                        headers=_headers_dict(getattr(server, "headers", None)),
                    )
                )
            elif isinstance(server, McpServerStdio) or server_type == "stdio":
                configs.append(
                    MCPServerConfig(
                        type="stdio",
                        command=getattr(server, "command", None),
                        args=list(getattr(server, "args", None) or []),
                        env=_env_dict(getattr(server, "env", None)),
                        name=name,
                    )
                )
            else:
                logger.warning("[acp] Skipping unsupported ACP MCP server type=%r name=%r", server_type, name)
        except Exception:
            logger.exception("[acp] Failed to convert ACP MCP server %r", server_type)
    return configs

TurnRunner = Callable[
    [str, str | AcpPrompt],
    Iterable[SessionUpdate] | AsyncIterable[SessionUpdate] | Awaitable[Iterable[SessionUpdate] | AsyncIterable[SessionUpdate]],
]

# Slash-command runners also receive the client's request correlation id, which
# `agent/execute` carries in `_meta.siadaLog.requestId`.
CommandRunner = Callable[
    [str, str, str | None],
    Iterable[SessionUpdate] | AsyncIterable[SessionUpdate] | Awaitable[Iterable[SessionUpdate] | AsyncIterable[SessionUpdate]],
]


def _command_request_id(meta: dict[str, Any]) -> str | None:
    """Return the client request id attached to an ACP request, if valid.

    The SDK forwards ``_meta`` either flattened into the handler kwargs or
    nested under ``_meta``/``meta`` depending on the transport, so accept both
    shapes.
    """
    extra = meta.get("_meta") or meta.get("meta") or meta
    log_meta = extra.get("siadaLog") if isinstance(extra, dict) else None
    request_id = log_meta.get("requestId") if isinstance(log_meta, dict) else None
    if request_id is None and isinstance(extra, dict):
        observation = extra.get("historyOperation")
        if isinstance(observation, dict):
            request_id = observation.get("requestId")
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        return None
    return request_id


class SiadaAcpAgent(Agent):
    """Expose a Siada turn runner through the official ACP Python SDK."""

    def __init__(
        self,
        turn_runner: TurnRunner,
        session_creator: Callable[[str, str], None] | None = None,
        model_lister: Callable[[], list[str]] | None = None,
        model_getter: Callable[[str], str] | None = None,
        model_setter: Callable[[str, str], None] | None = None,
        model_refresher: Callable[[], None] | None = None,
        command_matcher: Callable[[str], bool] | None = None,
        command_lister: Callable[[str], list[tuple[str, str]]] | None = None,
        command_runner: CommandRunner | None = None,
        session_lister: Callable[[str | None], list[dict[str, Any]]] | None = None,
        session_restorer: Callable[[str, str, list[Any] | None], Any] | None = None,
        history_lister: Callable[[str], list[dict[str, Any]]] | None = None,
        saved_history_lister: Callable[[str, str], list[dict[str, Any]]] | None = None,
        # Optional browser-skill ACE wiring (all degrade to no-ops when None):
        #   connection_setter — receive the connected ACP client (runtime
        #     pushes suggestions and asks request_permission through it);
        #   tab_registrar — bind a client-declared tabId to a session;
        #   trajectory_handler — route `_trajectory_event` notifications to the
        #     runtime's managed queue (never awaited in the SDK reader loop);
        #   task_setter — register an explicit goal+conditions browser task;
        #   canceller — pass session/cancel through to in-flight skill tasks.
        connection_setter: Callable[[Any], None] | None = None,
        tab_registrar: Callable[[str, int], None] | None = None,
        trajectory_handler: Callable[[str, dict[str, Any]], None] | None = None,
        task_setter: Callable[[str, str, list[dict] | None], None] | None = None,
        canceller: Callable[[str], None] | None = None,
        steerer: Callable[..., None] | None = None,
        agent_controller: Callable[..., Any] | None = None,
        history_store: Callable[[str], Any] | None = None,
        status_getter: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    ):
        self._turn_runner = turn_runner
        self._history_store = history_store
        self._status_getter = status_getter
        self._history_nonces: dict[str, str] = {}
        self._session_creator = session_creator
        self._model_lister = model_lister
        self._model_getter = model_getter
        self._model_setter = model_setter
        self._model_refresher = model_refresher
        # Slash-command support is fully optional: `command_matcher` decides
        # whether prompt text is a command, `command_lister` builds the
        # menu advertised via available_commands_update, and `command_runner`
        # actually executes one. All three default to None so this class
        # keeps working unchanged for callers that don't wire them up.
        self._command_matcher = command_matcher
        self._command_lister = command_lister
        self._command_runner = command_runner
        # Session history support, also optional: `session_lister` returns
        # persisted sessions for session/list (dicts with session_id / cwd /
        # title / updated_at), `session_restorer` loads one back into a live
        # runtime session for session/load and session/resume, and
        # `history_lister` returns display-ready messages for the load
        # replay. All three default to None so capabilities degrade
        # gracefully when not wired up.
        self._session_lister = session_lister
        self._desktop_client = False
        self._session_restorer = session_restorer
        self._history_lister = history_lister
        self._saved_history_lister = saved_history_lister
        self._read_only_sessions: set[str] = set()
        self._connection_setter = connection_setter
        self._tab_registrar = tab_registrar
        self._trajectory_handler = trajectory_handler
        self._task_setter = task_setter
        self._canceller = canceller
        self._steerer = steerer
        self._agent_controller = agent_controller
        self._conn: Client | None = None
        self._sessions: set[str] = set()
        self._session_cwd: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._active_prompts: dict[str, asyncio.Task[PromptResponse]] = {}

    def on_connect(self, conn: Client) -> None:
        self._conn = conn
        if self._connection_setter is not None:
            try:
                self._connection_setter(conn)
            except Exception:
                logger.exception("[acp] connection_setter failed")

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **_: Any,
    ) -> InitializeResponse:
        from siada import __version__

        self._desktop_client = client_info is not None and client_info.name == "siada-desktop"
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                field_meta={"siada": {
                    "steering": self._steerer is not None,
                    "historyOperations": self._history_store is not None,
                    **({"conversationStatus": True} if self._desktop_client and self._status_getter else {}),
                }},
                prompt_capabilities=PromptCapabilities(image=True, embedded_context=True),
                mcp_capabilities=McpCapabilities(http=True, sse=True),
                # Advertise the full session-history surface implemented by
                # this agent: session/list (disk-backed via session_lister),
                # session/load (restore + history replay) and the unstable
                # session/resume (restore without replay). load_session is
                # a top-level boolean on AgentCapabilities; list/resume hang
                # off session_capabilities.
                load_session=True,
                session_capabilities=SessionCapabilities(
                    list=SessionListCapabilities(),
                    resume=SessionResumeCapabilities(),
                ),
            ),
            agent_info=Implementation(name="siada", title="Siada", version=__version__),
        )

    async def new_session(
        self,
        cwd: str,
        mcp_servers: list[Any] | None = None,
        **meta: Any,
    ) -> NewSessionResponse:
        session_id = str(uuid4())
        try:
            mcp_configs = _mcp_servers_to_siada_configs(mcp_servers)
            if mcp_configs:
                logger.info("[acp] new_session forwarding %d MCP server(s)", len(mcp_configs))
            if self._session_creator is not None:
                # session_creator may accept an optional third MCP-configs arg.
                try:
                    result = self._session_creator(session_id, cwd, mcp_configs)
                    if inspect.isawaitable(result):
                        await result
                except TypeError:
                    self._session_creator(session_id, cwd)
            if self._desktop_client and self._history_store is not None:
                from siada.services.file_session import FileSession
                from siada.session.ownership import SessionOwner, SessionOwnershipManager

                store = self._history_store(session_id)
                if isinstance(store, FileSession):
                    await asyncio.to_thread(
                        SessionOwnershipManager.set_session_source,
                        store.session_folder,
                        SessionOwner.DESKTOP,
                    )
            self._sessions.add(session_id)
            self._session_cwd[session_id] = cwd
            # Client-declared browser binding (SDK `_meta` → tabId /
            # browserTask) is applied only after the session is registered.
            self._register_browser_meta(session_id, meta)
            history_meta = await self._record_session_request(session_id, "new", meta)
            await self._advertise_commands(session_id)
            return NewSessionResponse(
                session_id=session_id,
                modes=None,
                config_options=self._build_config_options(session_id),
                field_meta=history_meta,
            )
        except Exception:
            logger.exception("new_session() failed for cwd=%s", cwd)
            raise

    def _register_browser_meta(self, session_id: str, meta: dict[str, Any] | None) -> None:
        """Wire client-declared browser metadata into the runtime bridge.

        The SDK router flattens a request's ``_meta`` (field_meta) into
        top-level kwargs, so ``tabId`` and ``browserTask`` arrive here as
        plain keys. ``browserTask`` is an explicit goal + acceptance
        conditions, NOT a post-hoc success claim. All optional; failures are
        logged, never fatal to session creation/restore.
        """
        meta = meta or {}
        tab_id = meta.get("tabId")
        if tab_id is not None and self._tab_registrar is not None:
            # Pass the raw value through: the runtime's register_tab enforces
            # "real non-negative int, not a bool/string", so a client sending
            # "42" or False can never silently steal a tab.
            try:
                self._tab_registrar(session_id, tab_id)
            except (TypeError, ValueError):
                logger.warning("[acp] invalid tabId in _meta for session %s: %r", session_id, tab_id)
            except Exception:
                logger.exception("[acp] tab_registrar failed for session %s", session_id)
        browser_task = meta.get("browserTask")
        if browser_task and self._task_setter is not None:
            try:
                self._task_setter(
                    session_id,
                    str((browser_task or {}).get("goal") or ""),
                    (browser_task or {}).get("conditions") or [],
                )
            except Exception:
                logger.exception("[acp] task_setter failed for session %s", session_id)

    async def _advertise_commands(self, session_id: str) -> None:
        """Push the slash-command menu as a session/update notification.

        There's no field for this on NewSessionResponse (unlike
        config_options) — ACP only exposes available commands through the
        available_commands_update SessionUpdate, so this has to happen as a
        separate push right after the session is created.
        """
        if self._conn is None or self._command_lister is None:
            return
        commands = self._command_lister(session_id)
        if not commands:
            return
        await self._conn.session_update(
            session_id,
            update_available_commands(
                AvailableCommand(name=name, description=description)
                for name, description in commands
            ),
        )

    def _build_config_options(self, session_id: str) -> list[SessionConfigOptionSelect] | None:
        if self._model_lister is None or self._model_getter is None:
            return None
        models = self._model_lister()
        if not models:
            return None
        return [
            SessionConfigOptionSelect(
                type="select",
                id=MODEL_CONFIG_OPTION_ID,
                name="Model",
                category="model",
                current_value=self._model_getter(session_id),
                options=[SessionConfigSelectOption(value=model, name=model) for model in models],
            )
        ]

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **meta: Any
    ) -> SetSessionConfigOptionResponse | None:
        try:
            if config_id == MODEL_CONFIG_OPTION_ID and self._model_setter is not None:
                self._model_setter(session_id, str(value))
                await asyncio.to_thread(
                    self._record_history_operation, session_id, "ui.config_selected",
                    {"setting": "model", "value": value}, meta.get("historyOperation"),
                )
            return SetSessionConfigOptionResponse(config_options=self._build_config_options(session_id) or [])
        except Exception:
            logger.exception(
                "set_config_option() failed for session_id=%s config_id=%s value=%r",
                session_id,
                config_id,
                value,
            )
            raise

    async def list_sessions(
        self, cwd: str | None = None, cursor: str | None = None, **_: Any
    ) -> ListSessionsResponse:
        # Disk-backed sessions (persisted by FileSession, restorable across
        # agent restarts) via the session_lister callback; in-memory sessions
        # created since this agent started are merged in as a fallback for
        # callers that haven't persisted anything yet.
        sessions: list[SessionInfo] = []
        if self._session_lister is not None:
            listed = self._session_lister(cwd)
            if inspect.isawaitable(listed):
                listed = await listed
            for entry in listed:
                sessions.append(self._to_session_info(entry))
        known = {info.session_id for info in sessions}
        for session_id, session_cwd in self._session_cwd.items():
            if session_id in known:
                continue
            if cwd and session_cwd != cwd:
                continue
            sessions.append(SessionInfo(
                session_id=session_id, cwd=session_cwd,
                field_meta={"siada": {"empty": True}},
            ))
        return ListSessionsResponse(sessions=sessions, next_cursor=None)

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[Any] | None = None,
        additional_directories: list[str] | None = None,
        **meta: Any,
    ) -> LoadSessionResponse | None:
        """Restore a persisted session and replay its history.

        Protocol contract (session/load): restore the session context and
        conversation history, connect to the specified MCP servers, and
        stream the entire history back to the client as user/agent message
        chunk notifications before responding.
        """
        try:
            await self._restore_session_common(session_id, cwd, mcp_servers, meta)
        except ActiveSessionError as error:
            if not self._desktop_client or self._saved_history_lister is None:
                raise
            self._read_only_sessions.add(session_id)
            messages = await asyncio.to_thread(self._saved_history_lister, session_id, cwd)
            await self._replay_history(session_id, messages)
            return LoadSessionResponse(field_meta={"siada": {"readOnlyReason": str(error)}})
        history_meta = await self._record_session_request(session_id, "load", meta)
        await self._replay_history(session_id)
        return LoadSessionResponse(
            modes=None,
            config_options=self._build_config_options(session_id),
            field_meta=history_meta,
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **meta: Any,
    ) -> ResumeSessionResponse:
        """Restore a persisted session without replaying history.

        Protocol contract (session/resume): like session/load, but the
        client explicitly opts out of the history replay.
        """
        await self._restore_session_common(session_id, cwd, mcp_servers, meta)
        history_meta = await self._record_session_request(session_id, "resume", meta)
        return ResumeSessionResponse(
            modes=None,
            config_options=self._build_config_options(session_id),
            field_meta=history_meta,
        )

    def _record_history_operation(
        self, session_id: str, event_type: str, payload: dict,
        meta: dict | None = None, *, binding_required: bool = False,
    ) -> bool:
        from siada.services.file_session import FileSession
        from siada.services.session_jsonl import timestamp

        if self._history_store is None:
            return False
        store = self._history_store(session_id)
        nonce = self._history_nonces.get(session_id)
        if not isinstance(store, FileSession) or nonce is None:
            return False
        operation = meta if isinstance(meta, dict) else {}
        try:
            if binding_required or "binding" in operation:
                identity = {"sessionId": operation.get("sessionId"), "binding": operation.get("binding")}
            else:
                identity = store.frontend_history_binding(nonce)
            if identity is None:
                return False
            return store.record_frontend_operation(
                {
                    **identity, "type": event_type, "payload": payload,
                    "requestId": operation.get("requestId") or uuid4().hex,
                    "timestamp": operation.get("timestamp") if "binding" in operation else None,
                },
                nonce, received_at=timestamp(),
            ) is not None
        except Exception:
            logger.exception("[acp] Failed to record session operation")
            return False

    async def _record_session_request(self, session_id: str, action: str, meta: dict) -> dict | None:
        from siada.services.file_session import FileSession

        if self._history_store is None:
            return None
        operation = meta.get("historyOperation")
        payload = {"action": action, "target_session_id": session_id}
        if isinstance(operation, dict) and isinstance(operation.get("sessionId"), str):
            await asyncio.to_thread(
                self._record_history_operation, operation["sessionId"], "ui.session_requested",
                payload, operation, binding_required=True,
            )
        store = self._history_store(session_id)
        if not isinstance(store, FileSession):
            return None
        nonce = uuid4().hex
        self._history_nonces[session_id] = nonce
        try:
            binding = await asyncio.to_thread(store.frontend_history_binding, nonce)
        except Exception:
            logger.exception("[acp] Failed to load session operation binding")
            return None
        if binding is None:
            return None
        if not isinstance(operation, dict) or not isinstance(operation.get("sessionId"), str):
            await asyncio.to_thread(self._record_history_operation, session_id, "ui.session_requested", payload)
        return {"historyOperationBinding": binding}

    async def _restore_session_common(
        self,
        session_id: str,
        cwd: str,
        mcp_servers: list[Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Shared restore path for session/load and session/resume.

        Routes the ACP mcp_servers entries through the same converter as
        new_session, delegates to the session_restorer callback, and re-
        advertises the slash-command menu so the restored session behaves
        like a freshly created one. Client-declared browser ``_meta``
        (tabId / browserTask) is applied after a successful restore.
        """
        if self._session_restorer is None:
            raise RuntimeError("Session restore is not configured for this agent")
        mcp_configs = _mcp_servers_to_siada_configs(mcp_servers)
        if mcp_configs:
            logger.info("[acp] load/resume forwarding %d MCP server(s)", len(mcp_configs))
        # An explicit empty list revokes the previous session's injected servers.
        result = self._session_restorer(session_id, cwd, mcp_configs if mcp_servers is not None else None)
        if inspect.isawaitable(result):
            await result
        self._read_only_sessions.discard(session_id)
        self._sessions.add(session_id)
        self._session_cwd[session_id] = cwd
        self._register_browser_meta(session_id, meta)
        await self._advertise_commands(session_id)

    async def _replay_history(
        self, session_id: str, messages: list[dict[str, Any]] | None = None,
    ) -> None:
        """Stream the restored session's history as session/update chunks.

        Preserve tool entries as tool_call updates so clients can collapse
        them instead of concatenating their previews into assistant replies.
        """
        if self._conn is None:
            return
        if messages is None:
            if self._history_lister is None:
                return
            messages = self._history_lister(session_id)
            if inspect.isawaitable(messages):
                messages = await messages
        for index, message in enumerate(messages):
            if message.get("role") not in ("user", "assistant"):
                continue
            text = message.get("content") or ""
            if not text:
                continue
            if message.get("subtype") == "tool_use":
                raw_input = message.get("raw_input")
                if isinstance(raw_input, str):
                    try:
                        raw_input = json.loads(raw_input)
                    except (ValueError, TypeError):
                        pass
                update = start_tool_call(
                    tool_call_id=message.get("tool_call_id") or f"history-{session_id}-{index}",
                    title=message.get("title") or "Tool call",
                    status="completed",
                    # Keep the preview as input, not output: Chrome opens
                    # tools with output by default, while history previews
                    # should stay collapsed until the user expands them.
                    raw_input=raw_input if raw_input is not None else text,
                )
                await self._conn.session_update(session_id, update)
                continue
            if message.get("role") == "user":
                update = update_user_message_text(text)
            elif message.get("subtype") == "thinking":
                update = update_agent_thought_text(text)
            else:
                update = update_agent_message_text(text)
            await self._conn.session_update(session_id, update)
        logger.info("[acp] Replayed %d history messages for session %s", len(messages), session_id)

    @staticmethod
    def _to_session_info(entry: dict[str, Any]) -> SessionInfo:
        """Build an ACP SessionInfo from a session_lister dict entry."""
        updated_at = entry.get("updated_at")
        title = entry.get("title")
        return SessionInfo(
            session_id=entry["session_id"],
            cwd=entry.get("cwd") or "",
            title=title if title else None,
            updated_at=updated_at if updated_at else None,
            field_meta=entry.get("meta"),
        )

    @logged_request
    async def prompt(
        self,
        session_id: str,
        prompt: list[TextContentBlock | ImageContentBlock | EmbeddedResourceContentBlock
                     | AudioContentBlock | ResourceContentBlock],
        **_: Any,
    ) -> PromptResponse:
        if session_id in self._read_only_sessions:
            raise RequestError(-32000, "This session is read-only. Reopen it before sending a message.")
        if session_id not in self._sessions:
            self._sessions.add(session_id)
        if self._conn is None:
            raise RuntimeError("ACP connection has not been established")
        if session_id in self._active_prompts:
            raise RequestError(-32000, "Session already has an active prompt")
        self._cancelled.discard(session_id)
        active_task = asyncio.current_task()
        if active_task is not None:
            self._active_prompts[session_id] = active_task
        cleanup: ExitStack | None = None
        try:
            meta = _.get("_meta") or _.get("meta") or _
            text = "".join(block.text for block in prompt if isinstance(block, TextContentBlock))
            attachments = []
            for block in prompt:
                if isinstance(block, (ImageContentBlock, EmbeddedResourceContentBlock)):
                    attachments.append(block)
                elif not isinstance(block, TextContentBlock):
                    raise RequestError(-32602, "Use inline images or embedded resources for ACP attachments")
            # Clients may send the user's actual message as the last of
            # several text blocks (e.g. an IM bridge prepends a
            # "[上下文: ...]" context block). Slash-command matching must run
            # against that block alone, or the prefix defeats the leading-"/"
            # check and "/model" silently becomes a normal agent turn.
            command_text = next(
                (block.text.strip() for block in reversed(prompt)
                 if isinstance(block, TextContentBlock) and block.text.strip()),
                "",
            )
            from siada.services.history_operation import COMMANDS

            command_parts = command_text.split(maxsplit=1) if command_text.startswith("/") else []
            command = command_parts[0][1:] if command_parts else ""
            operation = meta.get("historyOperation")
            if command in COMMANDS:
                payload = {"command": command}
                if len(command_parts) == 2:
                    if command in {"restore", "undo"}:
                        payload["checkpoint_id"] = command_parts[1]
                    elif command in {"resume", "fork"} and command_parts[1] != "latest":
                        payload["target_session_id"] = command_parts[1]
                await asyncio.to_thread(
                    self._record_history_operation, session_id, "ui.command_invoked",
                    payload, operation or {"requestId": _command_request_id(_)},
                )
            elif not command:
                await asyncio.to_thread(
                    self._record_history_operation, session_id, "ui.prompt_submitted",
                    {"input_kind": "text" if all(isinstance(block, TextContentBlock) for block in prompt) else "multimodal"},
                    operation or {"requestId": _command_request_id(_)},
                )
            if (
                self._command_matcher is not None
                and self._command_runner is not None
                and self._command_matcher(command_text)
            ):
                if attachments:
                    raise RequestError(-32602, "Slash commands do not accept ACP attachments")
                updates = self._command_runner(
                    session_id, command_text, _command_request_id(_),
                )
            else:
                if self._desktop_client and self._history_store is not None:
                    from siada.services.file_session import FileSession
                    from siada.session.ownership import SessionOwnershipManager

                    store = self._history_store(session_id)
                    if isinstance(store, FileSession):
                        await asyncio.to_thread(SessionOwnershipManager.record_desktop_prompt, store.session_folder)
                turn_input: str | AcpPrompt = text
                if attachments:
                    parts, cleanup = await prepare_attachments(attachments)
                    turn_input = AcpPrompt(text, parts)
                updates = self._turn_runner(session_id, turn_input)
            if inspect.isawaitable(updates):
                updates = await updates
            if isinstance(updates, AsyncIterable):
                async with AsyncExitStack() as stack:
                    iterator = aiter(updates)
                    if hasattr(iterator, "aclose"):
                        stack.push_async_callback(iterator.aclose)
                    async for update in iterator:
                        if session_id in self._cancelled:
                            return PromptResponse(stop_reason="cancelled")
                        await self._send_attributed_update(session_id, update)
            else:
                for update in updates:
                    if session_id in self._cancelled:
                        return PromptResponse(stop_reason="cancelled")
                    await self._send_attributed_update(session_id, update)
            if command in {"undo", "restore"} and self._history_store is not None:
                store = self._history_store(session_id)
                nonce = self._history_nonces.get(session_id)
                if store is not None and nonce is not None and hasattr(self._conn, "ext_notification"):
                    try:
                        binding = await asyncio.to_thread(store.frontend_history_binding, nonce)
                        if binding is not None:
                            await self._conn.ext_notification("ui/historyOperationBinding", binding)
                    except Exception:
                        logger.exception("[acp] Failed to refresh session operation binding")
            return PromptResponse(stop_reason="end_turn")
        except asyncio.CancelledError:
            if session_id in self._cancelled:
                return PromptResponse(stop_reason="cancelled")
            raise
        except RequestError:
            # Already carries a client-facing message (e.g. a specific turn
            # failure converted below) — pass it through unchanged.
            logger.exception("prompt() rejected for session_id=%s", session_id)
            raise
        except Exception as exc:
            logger.exception("prompt() failed for session_id=%s", session_id)
            # The SDK reports a bare exception back as a JSON-RPC error whose
            # message is always the generic "Internal error" (clients such as
            # the chrome-acp sidepanel only read `message`, never
            # `error.data.details`), so a bad gateway, a missing model or a
            # busy session all looked identical in the UI. Surface the actual
            # cause in the message instead.
            detail = str(exc).strip()
            message = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            raise RequestError(-32603, message) from None
        finally:
            try:
                if cleanup is not None:
                    cleanup.close()
            finally:
                if self._active_prompts.get(session_id) is active_task:
                    self._active_prompts.pop(session_id, None)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "session/status" and self._desktop_client and self._status_getter is not None:
            session_id = params.get("sessionId")
            if not isinstance(session_id, str) or session_id not in self._sessions:
                raise RequestError(-32602, "Unknown session")
            return await self._status_getter(session_id)
        if method == "session/model_options":
            session_id = params.get("sessionId")
            if not isinstance(session_id, str) or session_id not in self._sessions:
                raise RequestError(-32602, "Unknown session")
            if self._model_refresher is not None:
                await asyncio.to_thread(self._model_refresher)
            options = self._build_config_options(session_id) or []
            return {"configOptions": [option.model_dump(by_alias=True, mode="json") for option in options]}
        if method == "agent/control" and self._agent_controller is not None:
            if params.get("rootId") not in self._sessions:
                raise RequestError(-32602, "Unknown root session")
            try:
                agent_id = params.get("agentId")
                if agent_id != params["rootId"]:
                    await asyncio.to_thread(
                        self._record_history_operation, params["rootId"], "ui.subagent_control_requested",
                        {"agent_id": agent_id, "action": params.get("action")}, params.get("historyOperation"),
                    )
                return await self._agent_controller(params)
            except (ValueError, RuntimeError) as error:
                raise RequestError(-32000, str(error)) from None
        if method != "session/steer" or self._steerer is None:
            raise RequestError(-32601, f"Method not supported: {method}")
        session_id = params.get("sessionId")
        blocks = params.get("prompt")
        if not isinstance(session_id, str) or session_id not in self._active_prompts:
            raise RequestError(-32000, "No active prompt to steer")
        if (not isinstance(blocks, list) or not blocks
                or any(not isinstance(block, dict) or block.get("type") != "text"
                       or not isinstance(block.get("text"), str) for block in blocks)):
            raise RequestError(-32602, "Steering supports text content only")
        text = "\n".join(block["text"] for block in blocks).strip()
        if not text or text.startswith("/"):
            raise RequestError(-32602, "Steering requires a non-command text message")
        try:
            request_id = params.get("requestId")
            if request_id is not None:
                if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
                    raise RequestError(-32602, "Invalid steering requestId")
                self._steerer(session_id, text, request_id)
            else:
                self._steerer(session_id, text)
        except RuntimeError as exc:
            raise RequestError(-32000, str(exc)) from None
        await asyncio.to_thread(
            self._record_history_operation, session_id, "ui.steering_submitted", {"input_kind": "text"},
            params.get("historyOperation") or {"requestId": request_id},
        )
        return {"accepted": True}

    async def _send_attributed_update(self, session_id: str, update) -> None:
        if hasattr(update, "model_copy"):
            meta = dict(getattr(update, "field_meta", None) or {})
            meta.setdefault("siadaLog", log_fields())
            update = update.model_copy(update={"field_meta": meta})
        await self._conn.session_update(session_id, update)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        """Route extension notifications (e.g. ``trajectory_event``).

        Only enqueues into the runtime's managed task queue — the SDK reader
        loop never waits on permission prompts here.
        """
        if method == "ui/historyOperation" and isinstance(params, dict):
            if isinstance(params.get("sessionId"), str):
                await asyncio.to_thread(
                    self._record_history_operation, params["sessionId"], params.get("type"),
                    params.get("payload"), params, binding_required=True,
                )
            return
        if self._trajectory_handler is None:
            return
        if method == "trajectory_event" and isinstance(params, dict):
            logger.info(
                "[STEP 9] siada-agenthub received trajectory_event: tabId=%s events=%d",
                params.get("tabId"),
                len(params.get("events") or []),
            )
        try:
            self._trajectory_handler(method, params or {})
        except Exception:
            logger.exception("[acp] trajectory_handler failed for method=%s", method)

    async def cancel(self, session_id: str, **meta: Any) -> None:
        self._cancelled.add(session_id)
        active_task = self._active_prompts.get(session_id)
        if active_task is not None:
            active_task.cancel()
        # Also abort an in-flight browser-skill takeover for this session.
        if self._canceller is not None:
            try:
                self._canceller(session_id)
            except Exception:
                logger.exception("[acp] canceller failed for session=%s", session_id)
        await asyncio.to_thread(
            self._record_history_operation, session_id, "ui.cancel_requested",
            {"target_kind": "turn"}, meta.get("historyOperation"),
        )
