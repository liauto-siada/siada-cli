"""Display hook notices separately from model context."""

from siada.services.plugins.types import HookResponse


def display_hook_response(io, response: HookResponse, event: str) -> None:
    """Keep existing additional-context notices visible for older plugins."""
    message = getattr(response, "message", None)
    if message is None:
        message = response.additional_context
    if message and io is not None:
        io.print_hook(message, event)