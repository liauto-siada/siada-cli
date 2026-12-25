"""Request-local correlation for decision diagnostics."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_DECISION_ID: ContextVar[str | None] = ContextVar("decision_log_id", default=None)


def get_decision_log_id() -> str:
    return _DECISION_ID.get() or "-"


@contextmanager
def decision_log_scope() -> Iterator[str]:
    """Reuse nested correlation and reset only the scope that owns the ID."""
    current = _DECISION_ID.get()
    if current is not None:
        yield current
        return
    decision_id = str(uuid.uuid4())
    token = _DECISION_ID.set(decision_id)
    try:
        yield decision_id
    finally:
        _DECISION_ID.reset(token)