"""On-demand UTC lookup for GPT-6.3 and later."""

from datetime import UTC, datetime

from agents import function_tool


@function_tool
async def curr_time() -> str:
    """Return the current time in UTC."""
    return f"It is {datetime.now(UTC):%Y-%m-%d %H:%M:%S} UTC."