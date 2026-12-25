"""Load decision providers without importing the chat-model SDK."""

import importlib
import inspect
from pkgutil import iter_modules

from siada.provider import decision
from siada.provider.decision.base import DecisionFailureReason, DecisionProvider, DecisionUnavailable


def _load_provider(name: str) -> DecisionProvider | None:
    """Only import provider modules shipped in this package."""
    module_name = f"{name}_provider"
    available = {item.name for item in iter_modules(decision.__path__)}
    if module_name not in available:
        raise DecisionUnavailable(DecisionFailureReason.UNKNOWN_PROVIDER)
    module = importlib.import_module(f"{decision.__name__}.{module_name}")
    for value in vars(module).values():
        if (inspect.isclass(value) and issubclass(value, DecisionProvider)
                and value is not DecisionProvider and not inspect.isabstract(value)):
            return value()
    return None


def get_decision_provider(name: str | None = None) -> DecisionProvider:
    """Prefer an installed internal default; otherwise select Jev."""
    if name is None:
        internal = _load_provider("li")
        if internal is not None:
            return internal
        name = "jev"
    provider = _load_provider(name)
    if provider is None:
        raise DecisionUnavailable(DecisionFailureReason.PROVIDER_NOT_INSTALLED)
    return provider