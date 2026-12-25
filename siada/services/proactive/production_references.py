"""Read-only memory context and optional application-supplied profile adapters."""

import asyncio
import inspect
import logging

logger = logging.getLogger("siada.daemon.proactive.production")


def memory_references() -> dict:
    from siada.config.conf_store import get_conf_section
    from siada.services.memory.memory_store import MemoryStore

    config = get_conf_section("memory")
    if config.get("enabled", True) is False:
        return {}
    store = MemoryStore(
        memory_facts_enabled=config.get("memory_facts_enabled", True),
        user_profile_enabled=config.get("user_profile_enabled", True),
    )
    # Loading a reference must not create a memory directory or lock file.
    from siada.services.memory.memory_store import _parse_file
    result = {}
    for kind, enabled, filename in (
        ("memory", config.get("memory_facts_enabled", True), "MEMORY.md"),
        ("user", config.get("user_profile_enabled", True), "USER.md"),
    ):
        if enabled:
            result[kind] = _parse_file(store._memory_dir / filename)
    return result


async def production_references(profile_reader=None, *, reference: dict | None = None) -> dict:
    """Publish completed reads into caller-owned state so timeout preserves them."""
    result = reference if reference is not None else {}
    try:
        result["memory"] = await asyncio.to_thread(memory_references)
    except (OSError, UnicodeError):
        logger.warning("Production memory reference unavailable")
    if profile_reader is not None:
        try:
            value = (await profile_reader() if inspect.iscoroutinefunction(profile_reader)
                     else await asyncio.to_thread(profile_reader))
            if isinstance(value, str):
                result["profile"] = value
        except Exception:
            logger.warning("Optional production profile unavailable")
    return result