"""Session cache usage, kept separately for each visible agent."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from siada.foundation.logging import logger

if TYPE_CHECKING:
    from siada.session.session_models import RunningSession


def cache_hit_rate(cache_read: int, prompt_total: int) -> float | None:
    return round(100 * cache_read / prompt_total, 2) if prompt_total > 0 else None


@dataclass(frozen=True)
class CacheUsage:
    cache_read: int = 0
    prompt_total: int = 0

    def __add__(self, other: CacheUsage) -> CacheUsage:
        return CacheUsage(self.cache_read + other.cache_read, self.prompt_total + other.prompt_total)

    @classmethod
    def from_tokens(cls, input_tokens: object, cache_read: object) -> CacheUsage:
        if type(input_tokens) is not int or type(cache_read) is not int or min(input_tokens, cache_read) < 0:
            return cls()
        return cls(cache_read, input_tokens + cache_read)

    @classmethod
    def from_payload(cls, data: object) -> CacheUsage:
        if isinstance(data, dict):
            cache_read = data.get("cache_read")
            prompt_total = data.get("prompt_total")
            if type(cache_read) is int and type(prompt_total) is int and 0 <= cache_read <= prompt_total:
                return cls(cache_read, prompt_total)
        return cls()

    def to_payload(self) -> dict[str, int]:
        return {"cache_read": self.cache_read, "prompt_total": self.prompt_total}


def cache_usage_from_records(records: Iterable[object]) -> CacheUsage:
    cache_read = prompt_total = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        details = record.get("input_tokens_details")
        usage = CacheUsage.from_tokens(
            record.get("input_tokens", 0), details.get("cached_tokens", 0) if isinstance(details, dict) else 0,
        )
        cache_read += usage.cache_read
        prompt_total += usage.prompt_total
    return CacheUsage(cache_read, prompt_total)


def publish_cache_usage(
    session_id: str, agent_id: str, usage: CacheUsage, send: Callable[[str, dict], None],
) -> None:
    if usage.prompt_total <= 0:
        return
    try:
        send("context/cacheUsage", {"session_id": session_id, "agent_id": agent_id, **usage.to_payload()})
    except Exception:
        logger.debug("Failed to publish session cache usage", exc_info=True)


def publish_main_cache_usage(session: RunningSession) -> None:
    session_id = getattr(session, "session_id", None)
    io = getattr(session.siada_config, "io", None)
    adapter = getattr(io, "acp_adapter", None)
    if not session_id or not getattr(io, "acp_enabled", False) or adapter is None:
        return
    usage = getattr(session.state, "cache_usage", None)
    if not isinstance(usage, CacheUsage):
        return

    def send(method: str, params: dict) -> None:
        from siada.io.acp.message_builder import ACPMessageBuilder

        adapter._send_if_acp(lambda: ACPMessageBuilder().build_custom_notification(method, params))

    publish_cache_usage(session_id, session_id, usage, send)