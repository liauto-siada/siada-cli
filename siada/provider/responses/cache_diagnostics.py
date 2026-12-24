"""Opt-in, content-free diagnostics for serialized Responses HTTP requests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator
from uuid import uuid4

import httpx
import httpx2
from openai import AsyncOpenAI

from siada.foundation.log_category import LogCategory
from siada.foundation.logging import logger


@dataclass
class _RequestDiagnostics:
    """One model call owns this metadata across sequential HTTP retries."""

    diagnostic_id: str
    transport: str
    attempts: int = 0
    wire_uuid: str | None = None
    upstream_request_id: str | None = None


_active: ContextVar[_RequestDiagnostics | None] = ContextVar(
    "responses_cache_diagnostics", default=None,
)


@contextmanager
def request_diagnostics_scope(transport: str) -> Iterator[_RequestDiagnostics | None]:
    """Keep correlation request-local, including failures and cancellation."""
    enabled = os.environ.get("SIADA_RESPONSES_CACHE_DIAGNOSTICS", "").lower() in {
        "1", "true", "yes",
    }
    diagnostics = _RequestDiagnostics(uuid4().hex, transport) if enabled else None
    token = _active.set(diagnostics)
    try:
        yield diagnostics
    finally:
        _active.reset(token)


def _emit(stage: str, payload: dict[str, Any]) -> None:
    logger.info(
        "[RESPONSES-CACHE][%s] %s", stage,
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
        extra={"log_category": LogCategory.FILE_ONLY},
    )


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _request_summary(content: bytes) -> dict[str, Any]:
    body = json.loads(content)
    if not isinstance(body, dict):
        raise TypeError("Responses body must be an object")
    items = body.get("input")
    prefixes: list[str] = []
    chain = hashlib.sha256(b"siada-responses-input-prefix-v1").digest()
    if isinstance(items, list):
        for item in items:
            encoded = _canonical(item)
            chain = hashlib.sha256(chain + len(encoded).to_bytes(8, "big") + encoded).digest()
            prefixes.append(chain.hex())
    tools = body.get("tools")
    instructions = body.get("instructions")
    return {
        "hash_version": 1,
        "body_sha256": hashlib.sha256(content).hexdigest(),
        "body_bytes": len(content),
        "model": body.get("model"),
        "stream": body.get("stream", False),
        "instructions_chars": len(instructions) if isinstance(instructions, str) else None,
        "instructions_sha256": _digest(instructions),
        "tools_count": len(tools) if isinstance(tools, list) else None,
        "tools_sha256": _digest(tools),
        "input_count": len(items) if isinstance(items, list) else None,
        "input_sha256": _digest(items),
        "input_prefix_sha256": prefixes,
        "params_sha256": _digest({k: v for k, v in body.items() if k not in {"input", "stream"}}),
        "prompt_cache_key_sha256": _digest(body.get("prompt_cache_key")),
        "user_sha256": _digest(body.get("user")),
    }


async def _on_request(request: httpx.Request | httpx2.Request) -> None:
    diagnostics = _active.get()
    if diagnostics is None:
        return
    diagnostics.attempts += 1
    diagnostics.wire_uuid = request.headers.get("uuid") or request.headers.get("siada-trace-id")
    diagnostics.upstream_request_id = None
    try:
        # Hashing large histories is linear and does not block the runtime loop.
        summary = await asyncio.to_thread(_request_summary, request.content)
        summary.update({
            "diagnostic_id": diagnostics.diagnostic_id,
            "transport": diagnostics.transport,
            "attempt": diagnostics.attempts,
            "wire_uuid": diagnostics.wire_uuid,
            "task_id": request.headers.get("x-siada-task-id"),
            "event_type": request.headers.get("x-siada-event-type"),
            "sticky_key_sha256": _digest(request.headers.get("x-sticky-key")),
            "gateway_user_sha256": _digest(request.headers.get("x-siada-user-id")),
        })
        _emit("request", summary)
    except Exception as error:
        _emit("unavailable", {
            "diagnostic_id": diagnostics.diagnostic_id,
            "stage": "request", "error_type": type(error).__name__,
        })


async def _on_response(response: httpx.Response | httpx2.Response) -> None:
    diagnostics = _active.get()
    if diagnostics is None:
        return
    diagnostics.upstream_request_id = response.headers.get("x-request-id")
    _emit("http", {
        "diagnostic_id": diagnostics.diagnostic_id,
        "attempt": diagnostics.attempts,
        "wire_uuid": diagnostics.wire_uuid,
        "http_status": response.status_code,
        "upstream_request_id": diagnostics.upstream_request_id,
    })


def install_http_diagnostics(client: AsyncOpenAI) -> None:
    """Install stable hooks once; clients never retain per-request bodies or state."""
    diagnostics = _active.get()
    if diagnostics is None:
        return
    # OpenAI has no public event-hook setter; use its pinned SDK HTTP client.
    http_client = getattr(client, "_client", None)
    if not isinstance(http_client, (httpx.AsyncClient, httpx2.AsyncClient)):
        _emit("unavailable", {
            "diagnostic_id": diagnostics.diagnostic_id,
            "stage": "installation", "error_type": "UnsupportedHTTPClient",
        })
        return
    for event, hook in (("request", _on_request), ("response", _on_response)):
        hooks = http_client.event_hooks.setdefault(event, [])
        if hook not in hooks:
            hooks.append(hook)


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def log_response_diagnostics(diagnostics: _RequestDiagnostics | None, response: Any) -> None:
    """Log raw usage before Siada subtracts cached input from the provider count."""
    if diagnostics is None:
        return
    usage = getattr(response, "usage", None)
    input_details = getattr(usage, "input_tokens_details", None)
    output_details = getattr(usage, "output_tokens_details", None)
    output = _count(getattr(usage, "output_tokens", None))
    total = _count(getattr(usage, "total_tokens", None))
    cached = _count(getattr(input_details, "cached_tokens", None))
    input_total = (
        total - output
        if total is not None and output is not None and total >= output else None
    )
    uncached = (
        input_total - cached
        if input_total is not None and cached is not None and input_total >= cached else None
    )
    _emit("response", {
        "diagnostic_id": diagnostics.diagnostic_id,
        "transport": diagnostics.transport,
        "attempt": diagnostics.attempts,
        "wire_uuid": diagnostics.wire_uuid,
        "upstream_request_id": diagnostics.upstream_request_id,
        "response_id": getattr(response, "id", None),
        "status": getattr(response, "status", None),
        "reported_input_tokens": _count(getattr(usage, "input_tokens", None)),
        "input_tokens_total": input_total,
        "uncached_input_tokens": uncached,
        "cached_tokens": cached,
        "output_tokens": output,
        "reasoning_tokens": _count(getattr(output_details, "reasoning_tokens", None)),
        "total_tokens": total,
    })