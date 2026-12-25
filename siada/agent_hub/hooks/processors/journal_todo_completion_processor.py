"""Request-local evidence collection and non-blocking Journal notification."""

import asyncio
import logging
import uuid
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from agents import Agent, RunContextWrapper, RunHooks, Tool, TResponseInputItem
from siada.config.conf_store import get_conf_value
from siada.foundation.code_agent_context import RuntimeSource

logger = logging.getLogger("siada.journal.todo_completion_hook")
MAX_EXECUTION_EVIDENCE = 16
_pending: set[asyncio.Task] = set()


def _service_url() -> str | None:
    from siada.foundation.ipc_client import DaemonIPCClient

    client = DaemonIPCClient(timeout=2)
    try:
        if not client.connect():
            return None
        status = client.proactive_web_status()
    finally:
        client.disconnect()
    if not status or not status.get("http_ready") or not status.get("business_ready"):
        return None
    url = status.get("url")
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (parsed is None or parsed.scheme != "http"
                or parsed.hostname not in {"127.0.0.1", "localhost"}
                or parsed.port is None or not 1 <= parsed.port <= 65535
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            return None
    except ValueError:
        return None
    return url.rstrip("/")


async def submit_completed_run(payload: dict) -> None:
    import httpx
    from siada.agent_hub.proactive.web.app import MAX_REQUEST_BYTES

    url = await asyncio.to_thread(_service_url)
    if url is None:
        logger.debug("Journal completion check skipped: local service unavailable")
        return
    payload = {**payload, "evidence": list(payload.get("evidence", []))}
    async with httpx.AsyncClient(trust_env=False, timeout=5, follow_redirects=False) as client:
        while True:
            request = client.build_request(
                "POST", url + "/api/todo-completion-runs",
                headers={"Origin": url}, json=payload,
            )
            if len(request.content) <= MAX_REQUEST_BYTES:
                break
            if not payload["evidence"]:
                logger.warning("Journal completion check skipped: request exceeds size limit without evidence")
                return
            payload["evidence"].pop(0)
            payload["truncated"] = True
        response = await client.send(request)
        response.raise_for_status()


def _finished(task: asyncio.Task) -> None:
    _pending.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Could not submit Journal completion check", exc_info=task.exception())


def _request_text(value: str | list[TResponseInputItem]) -> str:
    if isinstance(value, str):
        return value
    texts = []
    for item in value or []:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content", "")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(part["text"] for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return "\n".join(texts)


class JournalTodoCompletionProcessor(RunHooks):
    """One processor per SDK run; no evidence retained on reused agents or contexts."""

    def __init__(self, user_input: str | list[TResponseInputItem], *,
                 submitter: Callable[[dict], Awaitable[None]] | None = None) -> None:
        self.run_id = "main-run-" + uuid.uuid4().hex
        self._user_input = user_input
        self.enabled = False
        self.request = ""
        self.evidence: list[dict] = []
        self.truncated = False
        self.submitted = False
        self.submitter = submitter or submit_completed_run

    @staticmethod
    def _main_context(context: Any, agent: Agent) -> bool:
        return (agent is not None and agent.name == "CodeGenAgent"
                and context is not None and not getattr(context, "is_subagent", False)
                and getattr(context, "runtime_source", None) != RuntimeSource.DAEMON)

    async def on_agent_start(self, context: RunContextWrapper, agent: Agent) -> None:
        if not self._main_context(context.context, agent):
            return
        # Read once per run without blocking the model/UI loop on YAML I/O.
        self.enabled = await asyncio.to_thread(get_conf_value, "client.enabled", False) is True
        if not self.enabled:
            return
        self.request = _request_text(self._user_input)
        self.truncated = len(self.request) > 16000

    async def on_tool_end(self, context: RunContextWrapper, agent: Agent,
                          tool: Tool, result: str) -> None:
        code_context = context.context
        if not self.enabled or not self._main_context(code_context, agent):
            return
        if len(self.evidence) >= MAX_EXECUTION_EVIDENCE:
            self.evidence.pop(0)
            self.truncated = True
        arguments = getattr(context, "tool_arguments", "")
        result = str(result)
        self.evidence.append({
            "id": uuid.uuid4().hex, "tool": tool.name,
            "arguments": arguments[:2000], "result": result[:2000],
            "truncated": len(arguments) > 2000 or len(result) > 2000,
        })

    async def on_agent_end(self, context: RunContextWrapper, agent: Agent, output: Any) -> None:
        code_context = context.context
        if (not self.enabled or self.submitted or not self._main_context(code_context, agent)
                or not self.request.strip() or not isinstance(output, str) or not output.strip()):
            return
        payload = {
            "run_id": self.run_id, "session_id": getattr(code_context, "session_id", None),
            "workspace": getattr(code_context, "root_dir", None),
            "user_request": self.request[:16000], "final_reply": output[:16000],
            "evidence": list(self.evidence),
            "truncated": self.truncated or len(output) > 16000,
        }
        # Later SDK validation or persistence failures do not undo tool effects.
        # The background checker decides completion from these facts.
        self.submitted = True
        task = asyncio.create_task(self.submitter(payload), name="journal-completion-submit")
        _pending.add(task)
        task.add_done_callback(_finished)